"""Bounded reviewed traffic collections; navigation never persists judgment."""
from __future__ import annotations

from dataclasses import asdict, fields
import datetime as dt
import sqlite3
import time
import uuid

from freqinout.core.intelligence_incidents import IncidentEvidence, evidence_from_dict, new_member, validate_members

MAX_COLLECTION = 200
MAX_REPORT_SOURCES = 2000
MAX_COLLECTION_BYTES = 4 * 1024 * 1024
_EVIDENCE_FIELDS = {field.name for field in fields(IncidentEvidence)}


def source_evidence(source):
    return evidence_from_dict({key: value for key, value in source.items() if key in _EVIDENCE_FIELDS})


def _collection_source(conn, row, parent_texts):
    from freqinout.core.intelligence_incident_store import current_evidence
    from freqinout.core.intelligence_report_geography import reported_states
    from freqinout.core.intelligence_receipts import contains_rrsr
    ev = current_evidence(conn, str(row.get('item_id', '')))
    if row.get('parent_revision') and row['parent_revision'] != ev.parent_revision:
        raise ValueError('Selected source changed; refresh the traffic collection')
    if row.get('context_kind') and row['context_kind'] != ev.context:
        raise ValueError('Selected traffic type changed; refresh the collection')
    parent_text = parent_texts.get(ev.parent_id)
    if parent_text is None:
        original = conn.execute('SELECT source_text FROM message_intelligence_parents WHERE parent_id=?', (ev.parent_id,)).fetchone()
        parent_text = original[0] if original else ''
    if len(parent_text.encode('utf-8')) > 1048576:
        raise ValueError('Original source exceeds the review limit; open the original message')
    reasons = []
    if contains_rrsr(ev.text, parent_text, row.get('subject')):
        reasons.append('Protocol receipts are not report source content')
    if not ev.body_complete or ev.conflicted or ev.context == 'test':
        reasons.append('Incomplete, conflicting or test traffic requires source review before report building')
    return {**asdict(ev), 'key': ev.key, 'reported_states': reported_states(ev.text),
            'parent_text': parent_text if parent_text != ev.text else '',
            'report_partition': ev.partition, 'report_blockers': tuple(reasons),
            'reporting_facets': {key: value for key, value in (row.get('reporting_facets') or {}).items()
                                 if key in {'status', 'reported_status', 'condition_evidence', 'declared_priority'}},
            'subject': str(row.get('subject') or (ev.text.splitlines() or ['Report'])[0])[:200]}, parent_text


def _unavailable_candidate(row, error):
    from freqinout.core.intelligence_incidents import digest
    item_id = str(row.get('item_id', ''))
    message = 'Source unavailable: ' + str(error)
    key = 'unavailable:' + digest([item_id, row.get('parent_revision', ''), message])
    return {'item_id': item_id, 'parent_id': str(row.get('parent_id', '')),
            'parent_revision': str(row.get('parent_revision', '')), 'review_version': '',
            'text': '', 'topics': (), 'context': row.get('context_kind') or 'unknown',
            'body_complete': False, 'key': key, 'report_partition': 'excluded:' + item_id,
            'load_error': message, 'report_blockers': (message,),
            'from_call': str(row.get('from_call') or ''),
            'source_family': str(row.get('source_family') or ''),
            'subject': str(row.get('subject') or row.get('from_call') or 'Report')}


def read_collection_sources(db_path, rows, *, require_reportable=True, _assessment=False, _report_scope=False, cancelled=None):
    """Read exact evidence in one transaction; strict reporting is the default.

    The assessment wrapper returns unavailable rows rather than allowing one
    discarded or oversized candidate to hide other readable sources. Placeholder
    keys never authorize a report; live strict reads remain mandatory.
    """
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    if _assessment and require_reportable:
        raise ValueError('Assessment disclosure cannot authorize reporting')
    from freqinout.core.traffic_summary import _cancel
    _cancel(cancelled)
    limit = MAX_REPORT_SOURCES if _report_scope else MAX_COLLECTION
    rows = tuple(rows)
    if not rows or len(rows) > limit:
        raise ValueError(f'Choose between 1 and {limit:,} received items')
    ids = [str(row.get('item_id', '')) for row in rows]
    if not all(ids) or len(ids) != len(set(ids)) or any(key.startswith('analyst:') for key in ids):
        raise ValueError('Choose distinct retained received items')
    if _assessment:
        rows = tuple(sorted(rows, key=lambda row: not row.get('assessment_included', True)))
    conn = connect_sqlite_readonly(db_path, row_factory=sqlite3.Row, timeout=.5)
    try:
        if cancelled:
            conn.set_progress_handler(lambda: int(bool(cancelled())), 2000)
        conn.execute('BEGIN')
        sources = []; size = 0; parent_texts = {}; disclosed_parents = set()
        for row in rows:
            _cancel(cancelled)
            try:
                source, original = _collection_source(conn, row, parent_texts)
                if require_reportable and source['report_blockers']:
                    raise ValueError(source['report_blockers'][0])
                extra_parent = source['parent_text'] and source['parent_id'] not in disclosed_parents
                extra = len(source['text'].encode('utf-8')) + (len(original.encode('utf-8')) if extra_parent else 0)
                if size + extra > MAX_COLLECTION_BYTES:
                    raise ValueError('Collection exceeds 4 MiB; include fewer reports and refresh')
                size += extra
                parent_texts[source['parent_id']] = original
                if extra_parent:
                    disclosed_parents.add(source['parent_id'])
            except (ValueError, TypeError, KeyError) as exc:
                if not _assessment:
                    raise
                source = _unavailable_candidate(row, exc)
            sources.append(source)
        collection = {'sources': tuple(sources), 'expected_keys': {s['item_id']: s['key'] for s in sources}}
        from freqinout.core.traffic_summary_incidents_v1 import _entry
        from freqinout.core.intelligence_status_summary import freeze_status_sources
        status = freeze_status_sources(conn, tuple(_entry({'evidence': asdict(source_evidence(s))})
            for s in sources if not s.get('load_error')))
        if status['records']:
            collection['station_status_v1'] = status
        result = assessment_subset(collection, ids)
        if require_reportable and result['report_blockers']:
            raise ValueError(result['report_blockers'][0])
        return result
    except sqlite3.OperationalError:
        _cancel(cancelled)
        raise
    finally:
        conn.close()


def read_assessment_sources(db_path, rows):
    return read_collection_sources(db_path, rows, require_reportable=False, _assessment=True)


def read_report_sources(db_path, rows, *, assessment=True, cancelled=None):
    """Bounded report assembly, independent of the legacy 200-item review page.

    Disclosure may retain unavailable candidates; final report generation re-reads
    exact evidence and still applies its separate eligibility/byte guards.
    """
    return read_collection_sources(db_path, rows, require_reportable=False,
        _assessment=assessment, _report_scope=True, cancelled=cancelled)


def assessment_subset(collection, included_ids):
    """Select cached sources for display; never grants reporting authority.

    Removing a source must recompute context blockers, rather than inheriting a
    discarded Test/exercise source's collection-wide restriction. Persistence
    and generation still call the strict live reader independently.
    """
    if isinstance(included_ids, (str, bytes)):
        raise ValueError('Choose distinct kept source identities')
    ids = set(included_ids)
    all_sources = tuple(collection.get('sources', ()))
    known = {str(s.get('item_id', '')) for s in all_sources}
    if not ids <= known:
        raise ValueError('Kept source is unavailable; refresh the collection')
    sources = tuple(s for s in all_sources if s.get('item_id') in ids)
    expected = collection.get('expected_keys', {})
    if any(not expected.get(s['item_id']) or expected[s['item_id']] != s.get('key') for s in sources):
        raise ValueError('Kept source identity changed; refresh the collection')
    blockers, modes = [], set()
    for source in sources:
        reasons = list(source.get('report_blockers', ()))
        context = source.get('context_kind') or source.get('context') or 'unknown'
        if not source.get('body_complete', True) or source.get('conflicted') or context == 'test':
            reasons.append('Incomplete, conflicting or test traffic requires source review before report building')
        for reason in reasons:
            if reason not in blockers:
                blockers.append(reason)
        partition = source.get('report_partition')
        if not partition:
            if source.get('conflicted') or context == 'test':
                partition = 'excluded:' + source['item_id']
            elif context == 'exercise':
                partition = 'exercise:' + (source.get('exercise_id') or 'unidentified:' + str(source.get('parent_id', '')))
            else:
                partition = 'normal' if context in ('real', 'unknown') else 'excluded:' + source['item_id']
        modes.add(partition)
    if not sources:
        blockers.append('No reports kept. Return to Assess to keep a report.')
    elif len(modes) > 1 and all(mode.startswith('exercise:') for mode in modes):
        blockers.append('Keep sources from one exercise at a time; separate exercises cannot share a report.')
    elif len(modes) != 1 or not all(mode == 'normal' or mode.startswith('exercise:') for mode in modes):
        blockers.append('Choose Normal or Exercise traffic separately before building a report or incident.')
    mode = ('normal' if modes == {'normal'} else 'exercise') if len(modes) == 1 and not blockers else 'mixed'
    result = {'sources': sources, 'expected_keys': {s['item_id']: expected[s['item_id']] for s in sources},
            'traffic_mode': mode, 'report_blockers': tuple(blockers)}
    if collection.get('station_status_v1'):
        status = collection['station_status_v1']
        result['station_status_v1'] = {**status, 'records': [r for r in status['records'] if r['entry_id'] in {'item:'+i for i in ids}]}
    return result


def _refresh_collection(db_path, collection):
    sources = tuple(collection.get('sources', ()))
    current = read_collection_sources(db_path, sources)
    if current['expected_keys'] != dict(collection.get('expected_keys', {})):
        raise ValueError('Source or traffic-context review changed; refresh and review the collection')
    return current


def review_collection_incident(db_path, collection, *, action, incident_id='', expected_revision=0,
                               label='', hazard='', place='', scope='', actor='', reason=''):
    """Explicit UI commit only; existing writer rechecks every evidence key."""
    from freqinout.core.message_projection_writer import get_projection_writer
    if action not in {'create', 'link'}:
        raise ValueError('Choose create or link')
    if not str(scope).strip() or not str(actor).strip() or not str(reason).strip():
        raise ValueError('Scope, reviewer and reason are required')
    current = _refresh_collection(db_path, collection)
    members = [new_member(source_evidence(source), str(scope).strip()) for source in current['sources']]
    payload = {'members': members}; expected = {}
    if action == 'create':
        if not str(label).strip():
            raise ValueError('Describe the incident name')
        payload.update(label=str(label).strip(), identity={'hazard': hazard, 'place': place})
    else:
        if not incident_id or int(expected_revision) <= 0:
            raise ValueError('Select one current reviewed incident')
        expected = {str(incident_id): int(expected_revision)}
    return get_projection_writer(db_path).submit_incident_review(
        action=action, expected=expected, payload=payload, actor=actor, reason=reason).result()


def analyst_source_draft(source):
    """An attributed, private, relayed draft; never a firsthand assertion."""
    ev = source_evidence(source)
    return {'subject': ev.text.splitlines()[0][:200], 'body': ev.text,
            'origin': 'relayed', 'attribution': f'Retained {ev.source_family} report from {ev.from_call or "unreported sender"}; item {ev.item_id}; source key {ev.key}',
            'place': '', 'event_ts': ev.event_ts, 'handling': 'private', 'topics': list(ev.topics),
            'context': {'kind': ev.context, 'conflicted': ev.conflicted, 'reason': 'Copied retained source; reviewer must verify', 'exercise_id': ev.exercise_id},
            'group': ev.group_name, 'source_link': {'item_id': ev.item_id, 'key': ev.key}}


def generate_collection_summary(db_path, collection, *, station_callsign='', topic='', cancelled=None):
    """Schema7 product using exactly reviewed sources, with existing live guards."""
    from freqinout.core.traffic_summary import SummaryScope, SummarySnapshot, freeze_reporting_snapshot, _cancel
    from freqinout.core.traffic_summary_incidents_v1 import _entry
    from freqinout.core.traffic_summary_products_v1 import _source_revision
    from freqinout.core.message_intelligence import TOPIC_TAXONOMY
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    if topic and topic not in TOPIC_TAXONOMY:
        raise ValueError('Choose an existing topic')
    _cancel(cancelled)
    current = _refresh_collection(db_path, collection)
    sources = [s for s in current['sources'] if not topic or topic in s['topics']]
    if not sources:
        raise ValueError('No reviewed sources match this topic')
    stamps = [s['received_ts'] for s in sources]
    if any(not stamp for stamp in stamps):
        raise ValueError('A selected source lacks stored time; review its metadata before reporting')
    scope = SummaryScope(min(stamps), max(stamps)+1, max_records=MAX_COLLECTION, traffic_mode=current['traffic_mode'])
    entries = tuple(_entry({'evidence': asdict(source_evidence(s))}) for s in sources)
    ctx = {'policy_version': 1, 'product': 'topic' if topic else 'research', 'topic': topic, 'incident_id': '',
           'audience': 'public', 'as_of': time.time(), 'entry_revisions': [], 'assessments': [], 'source_revisions': [], 'quality': [],
           'limitations': ['Explicitly selected received-source collection; other traffic is not represented.',
                          'Stored times do not prove RF acquisition; source assertions remain unverified.',
                          'Working commentary is operator notes, not an accepted incident assessment.']}
    conn = connect_sqlite_readonly(db_path, row_factory=sqlite3.Row, timeout=.5)
    try:
        conn.execute('BEGIN')
        ctx['source_revisions'] = [_source_revision(conn, entry) for entry in entries]
        if any(record['hash'] != current['expected_keys'].get(entry.item_id)
               for record, entry in zip(ctx['source_revisions'], entries)):
            raise ValueError('Source review changed during generation; review the traffic again')
        from freqinout.core.traffic_summary_status_v1 import freeze_status_diagnostics
        diagnostics = freeze_status_diagnostics(conn, entries)
    finally:
        conn.close()
    parents = {e.parent_message_id for e in entries}
    snapshot = SummarySnapshot(str(uuid.uuid4()), dt.datetime.now(dt.timezone.utc).isoformat(), scope, entries, (), len(parents),
        source_coverage=tuple(sorted({e.source_family for e in entries})), schema_version=7,
        station_callsign=str(station_callsign or '').strip().upper(), analyst_context=ctx,
        item_diagnostics={**diagnostics, 'indexed_parents': len(parents), 'legacy_parents': 0, 'total_items': len(entries), 'excluded_items': 0})
    return freeze_reporting_snapshot(snapshot, cancelled=cancelled)
