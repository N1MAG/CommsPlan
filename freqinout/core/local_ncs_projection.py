"""Worker-only, identity-preserving projection of deliberately saved NCS reports."""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace

from freqinout.core.message_projection_store import (
    ExternalMessageRef, MessageProjectionRecord, MessageSourceRecord,
    content_hash, stable_message_id,
)
from freqinout.core.message_projection_writer import ProjectionBundle
from freqinout.core.sqlite_utils import table_exists

SOURCE_ID = "local_ncs:reports"


def _stamp(value):
    try:
        stamp = dt.datetime.fromisoformat(str(value or '').replace('Z', '+00:00'))
        return stamp.replace(tzinfo=stamp.tzinfo or dt.timezone.utc).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _project_local_ncs_reports(conn, limit, force=False, *, external_keys=None,
                              source_ids=None, bundle_sink=None):
    if not table_exists(conn, 'local_operator_reports') or (source_ids and SOURCE_ID not in source_ids):
        return 0
    columns = {r[1] for r in conn.execute('PRAGMA table_info(local_operator_reports)')}
    if not {'id', 'source_app', 'source_kind', 'subject', 'body'} <= columns:
        return 0
    params = []
    where = "source_app='Local NCS' AND LOWER(TRIM(COALESCE(source_kind,'')))!='intelligence_entry'"
    if external_keys is not None:
        keys = [int(k) for k in external_keys if str(k).isdecimal()][:100]
        if not keys:
            return 0
        where += ' AND id IN (' + ','.join('?' for _ in keys) + ')'
        params.extend(keys)
    params.append(max(1, min(int(limit), 100)))
    selected, truncated = [], []
    numeric = {'id', 'lat', 'lon', 'exercise_flag', 'source_radio_id'}
    for name in sorted(columns):
        quoted = '"' + name.replace('"', '""') + '"'
        if name in numeric:
            selected.append(quoted)
            continue
        cap = 1048576 if name == 'body' else 65536 if name in {'topics_json', 'topic_evidence_json'} else 4096
        selected.append(f'substr(CAST({quoted} AS BLOB),1,{cap}) AS {quoted}')
        truncated.append(f'length(CAST({quoted} AS BLOB))>{cap}')
    selected.append('(' + ' OR '.join(truncated) + ') AS _source_truncated')
    cursor = conn.execute(f'SELECT {",".join(selected)} FROM local_operator_reports WHERE {where} ORDER BY id DESC LIMIT ?', params)
    names = [d[0] for d in cursor.description]
    records = [{name: value.decode('utf-8', 'ignore') if isinstance(value, bytes) else value
                for name, value in zip(names, row)} for row in cursor.fetchall()]
    from freqinout.core.message_intelligence_item_store import attach_message_intelligence, apply_segmentation_override
    from freqinout.core.message_intelligence_items import classify_traffic_context
    from freqinout.core.message_source_projectors import native_projector_version
    from dataclasses import asdict
    source = MessageSourceRecord(source_id=SOURCE_ID, source_family='local_report',
        source_label='Local NCS', capabilities={'read': True, 'reply': False, 'delete': False},
        provenance={'source_table': 'local_operator_reports', 'source_app': 'Local NCS'})
    for r in records:
        report_id = int(r['id'])
        ref = f'local_operator_reports:{report_id}'
        message_id = stable_message_id('local_ncs', ref)
        subject, body = str(r.get('subject') or '').strip(), str(r.get('body') or '').strip()
        text = '\n\n'.join(p for p in (subject, body) if p)
        metadata = {k: str(r.get(k) or '').strip() for k in (
            'source_kind', 'reported_condition', 'affected_state', 'affected_area',
            'net_name', 'net_session_id', 'source_channel', 'confirmed_state', 'raw_reference', 'source_app')}
        metadata.update(report_id=report_id, priority=str(r.get('status') or 'INFO').upper(),
            source_truncated=bool(r.get('_source_truncated')),
            reporter_state=str(r.get('state') or ''), reporter_city=str(r.get('city') or ''),
            recorded_by=str(r.get('created_by') or ''),
            recorded_utc=str(r.get('created_utc') or ''), event_utc='')
        metadata['reported_condition'] = metadata['reported_condition'].upper()
        try:
            evidence = json.loads(r.get('topic_evidence_json') or '{}')
            topics = tuple(str(t) for t in json.loads(r.get('topics_json') or '[]')
                           if not isinstance(evidence, dict) or not evidence.get(t) or
                           any(str(v).startswith(('manual:', 'manual_topics:', 'subject:', 'body:')) for v in evidence[t]))
        except (ValueError, TypeError):
            topics = ()
        context = asdict(classify_traffic_context(text, source_context='exercise' if r.get('exercise_flag') else ''))
        message = MessageProjectionRecord(message_id=message_id, canonical_key=ref,
            content_hash=content_hash(text, json.dumps(metadata, sort_keys=True)),
            primary_source_id=SOURCE_ID, source_family='local_report', source_label='Local NCS',
            radio_id=r.get('source_radio_id'), message_type='LOCAL_NCS_REPORT', display_type='Local NCS report',
            status='READ', read_state='read', severity='priority' if metadata['priority'] in {'PRIORITY','EMERGENCY'} or metadata['reported_condition'] in {'RED','YELLOW'} else 'info',
            from_call=str(r.get('callsign') or ''), to_call=str(r.get('source_channel') or r.get('net_session_id') or ''),
            received_ts=_stamp(r.get('created_utc')), received_utc=str(r.get('created_utc') or ''),
            state_code=metadata['affected_state'], subject=subject or 'Local NCS report',
            summary=subject or body[:240], body_preview=text[:1200], topics=topics,
            entities={'local_ncs': metadata, 'inbox_authored_subject': subject},
            intelligence={'local_ncs': metadata, 'traffic_context': context},
            actionable=metadata['priority'] in {'PRIORITY', 'EMERGENCY'} or metadata['reported_condition'] in {'RED','YELLOW'},
            search_text=' '.join((text, str(r.get('callsign') or ''), metadata['source_channel'],
                                  metadata['net_name'], metadata['net_session_id'], metadata['affected_state'], metadata['affected_area'], *topics)),
            retention_class='operational', projection_version=native_projector_version('local_report'))
        if table_exists(conn, 'message_projection'):
            prior = conn.execute('SELECT operator_attention,read_state FROM message_projection WHERE message_id=?', (message_id,)).fetchone()
            if prior:
                message = replace(message, operator_attention=bool(prior[0]), read_state=str(prior[1] or 'read'))
        message = apply_segmentation_override(conn, attach_message_intelligence(message, text, body_complete=not bool(r.get('_source_truncated'))))
        data = dict(message.intelligence['items_v1'])
        data['items'] = tuple({**item, 'state': metadata['affected_state'],
            'topics': tuple(dict.fromkeys((*item['topics'], *topics)))} for item in data['items'])
        message = replace(message, intelligence={**message.intelligence, 'items_v1': data})
        from freqinout.core.observation_projection import observation_from_local_report
        r['topics_json'] = json.dumps(topics)
        observation = observation_from_local_report(r)
        observation = replace(observation, provenance={**observation.provenance,
            'body_complete': not bool(r.get('_source_truncated'))})
        bundle = ProjectionBundle(source, message, (ExternalMessageRef(
            message_id=message_id, source_id=SOURCE_ID, external_kind='local_ncs_report',
            external_key=str(report_id), delete_capability='none', read_capability='mark_read',
            metadata={'source_table':'local_operator_reports','row_id':str(report_id), 'source_ref':ref}),),
            derived_observation=observation)
        if bundle_sink is not None:
            bundle_sink(bundle)
        else:
            from freqinout.core.message_source_projectors import _upsert_bundle
            with conn:
                _upsert_bundle(conn, source, message, bundle.refs[0])
                sync_local_ncs_observation(conn, bundle)
    return len(records)


def sync_local_ncs_observation(conn, bundle):
    """Repair derived NCS identities atomically with their first native projection.

    Original report/check-in rows are immutable here. An exact old alias is
    retired only when its saved provenance proves this report owned it.
    """
    if bundle.source.source_id != SOURCE_ID or not table_exists(conn, 'observation_projection'):
        return
    report_id = bundle.message.entities['local_ncs']['report_id']
    observation = bundle.derived_observation
    if observation is None:
        return
    from freqinout.core.observation_store import upsert_observation_conn
    prior = conn.execute('SELECT provenance_json FROM observation_projection WHERE observation_id=?', (observation.observation_id,)).fetchone()
    if prior:
        try:
            prior_provenance = json.loads(prior[0] or '{}')
        except (ValueError, TypeError):
            prior_provenance = {}
        if isinstance(prior_provenance, dict) and 'legacy_alias_provenance' in prior_provenance:
            observation = replace(observation, provenance={**observation.provenance,
                'legacy_alias_provenance': prior_provenance['legacy_alias_provenance']})
    alias = str(observation.provenance.get('raw_reference') or '')
    old = conn.execute("SELECT observation_id,provenance_json FROM observation_projection WHERE source_family='local_report' AND source_ref=? AND source_app='Local NCS'", (alias,)).fetchone() if alias else None
    if old:
        try:
            provenance = json.loads(old[1] or '{}')
        except (ValueError, TypeError):
            provenance = {}
        linked = conn.execute('SELECT 1 FROM intelligence_observation_links WHERE observation_id=?', (old[0],)).fetchone()
        if isinstance(provenance, dict) and str(provenance.get('report_id') or '') == str(report_id) and not linked:
            observation = replace(observation, provenance={**observation.provenance, 'legacy_alias_provenance': provenance})
            # Preserve exact evidence links rather than reassigning a shared
            # check-in alias to an arbitrary sibling report.
            from freqinout.core.ops_focus import remove_observation_from_ops_focus
            remove_observation_from_ops_focus(conn, old[0])
            for table in ('observation_projection_topics', 'intelligence_observation_sources'):
                conn.execute(f'DELETE FROM {table} WHERE observation_id=?', (old[0],))
            conn.execute('DELETE FROM observation_projection WHERE observation_id=?', (old[0],))
    upsert_observation_conn(conn, observation, ensure_schema=False)
