"""Reviewed local claims and analyst judgments, never automatic publication.

Only a non-sensitive pointer enters legacy local-report/search paths. Content is
read from this current revision ledger, with an explicit handling audience. All
mutations are schema-free, connection-scoped operations on the projection writer.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import datetime as dt
import json
import math
import sqlite3
import time
import uuid

from freqinout.core.intelligence_incidents import digest
from freqinout.core.message_intelligence import TOPIC_TAXONOMY
from freqinout.core.message_intelligence_items import classify_traffic_context

ASSESSMENT_FIELDS = ('bluf', 'trend', 'agreement_conflicts', 'gaps', 'guidance')


def ensure_analyst_schema(conn):
    from freqinout.core.local_ops_store import ensure_local_report_schema
    ensure_local_report_schema(conn)
    for table, identity in (('intelligence_entry_revisions', 'entry_id'),
                            ('intelligence_assessment_revisions', 'incident_id')):
        conn.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
            revision INTEGER PRIMARY KEY AUTOINCREMENT, {identity} TEXT NOT NULL,
            state_json TEXT NOT NULL, action TEXT NOT NULL, actor TEXT NOT NULL,
            reason TEXT NOT NULL, recorded_ts REAL NOT NULL)''')
        conn.execute(f'CREATE INDEX IF NOT EXISTS idx_{table} ON {table}({identity},revision)')


def _text(value, limit, *, required=False):
    from freqinout.core.traffic_summary import _clean
    if not isinstance(value, str):
        raise ValueError('Text fields must contain text')
    value = _clean(value).strip()
    if len(value) > limit or (required and not value):
        raise ValueError(f'Enter nonempty text of at most {limit} characters' if required else f'Text exceeds {limit} characters')
    return value


def _reviewer(actor, reason):
    return _text(actor, 160, required=True), _text(reason, 2000, required=True)


def _handling(value, group):
    if value not in {'public', 'group', 'private'}:
        raise ValueError('Choose public, group or private handling')
    group = _text(group, 64).lstrip('@').upper()
    if value == 'group' and not group:
        raise ValueError('Group handling needs a named group')
    return value, group


def permitted(state, *, audience='public', group=''):
    """Private is local review only; group must be selected explicitly and exactly."""
    if audience not in {'public', 'group', 'private'}:
        raise ValueError('Invalid handling audience')
    if state.get('withdrawn'):
        return False
    handling = state['handling']
    return (handling == 'public' or audience == 'private' or
            (handling == audience == 'group' and bool(group) and
             state['group'] == str(group).strip().lstrip('@').upper()))


def _latest(conn, table, key, value):
    row = conn.execute(f'SELECT revision,state_json FROM {table} WHERE {key}=? ORDER BY revision DESC LIMIT 1', (value,)).fetchone()
    if not row:
        raise ValueError('Reviewed record not found; reload')
    result = json.loads(row[1]); result['revision'] = row[0]
    return result


def validate_entry_source_link(conn, link, context=None):
    if not isinstance(link, dict) or set(link) != {'item_id', 'key'} or str(link.get('item_id', '')).startswith('analyst:'):
        raise ValueError('Copied source requires one retained received item and its revision key')
    from freqinout.core.intelligence_incident_store import current_evidence
    ev = current_evidence(conn, str(link['item_id']))
    if ev.key != link['key'] or not ev.body_complete or ev.conflicted or ev.context == 'test':
        raise ValueError('Copied source changed or is unavailable; refresh the received source before review')
    if context is not None:
        if (context.get('conflicted') or context.get('kind') == 'test'
                or (context.get('kind') == 'exercise') != (ev.context == 'exercise')
                or (ev.context == 'exercise' and context.get('exercise_id', '') != ev.exercise_id)):
            raise ValueError('Copied entries must retain their source traffic type and exercise identifier')
    return {'item_id': ev.item_id, 'key': ev.key}


def current_entry(conn, entry_id, *, audience='public', group=''):
    result = _latest(conn, 'intelligence_entry_revisions', 'entry_id', entry_id)
    if not permitted(result, audience=audience, group=group):
        raise ValueError('Entry withdrawn or outside permitted handling')
    if result.get('source_link'):
        validate_entry_source_link(conn, result['source_link'], result['context'])
    return result


def apply_entry_review(conn, *, action, payload, actor, reason, entry_id='', expected_revision=0, now=None):
    actor, reason = _reviewer(actor, reason)
    now = time.time() if now is None else float(now)
    if not math.isfinite(now) or now <= 0:
        raise ValueError('Invalid review time')
    if action == 'create':
        if entry_id or expected_revision:
            raise ValueError('New entries cannot replace an existing revision')
        entry_id = str(uuid.uuid4())
        stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat()
        # Deliberately no sender, status, topic or content in ungoverned indexes.
        local_id = conn.execute('''INSERT INTO local_operator_reports
            (created_utc,updated_utc,source_kind,subject,body,raw_reference,confirmed_state)
            VALUES (?,?,'intelligence_entry','Reviewed intelligence entry', '',?,'UNCONFIRMED')''',
            (stamp, stamp, 'intelligence-entry:'+entry_id)).lastrowid
        state = dict(entry_id=entry_id, local_report_id=local_id, created_ts=now, withdrawn=False)
    else:
        state = _latest(conn, 'intelligence_entry_revisions', 'entry_id', entry_id)
        if state['revision'] != expected_revision:
            raise ValueError('Entry changed; reload before reviewing')
        if state['withdrawn']:
            raise ValueError('Withdrawn entries cannot be restored; create a new attributed entry')
    if action in {'create', 'revise'}:
        handling, group = _handling(payload.get('handling', 'private'), payload.get('group', ''))
        topics = payload.get('topics', [])
        if not isinstance(topics, (list, tuple)) or not topics or any(t not in TOPIC_TAXONOMY for t in topics):
            raise ValueError('Select existing topics; no topic taxonomy changes are allowed')
        origin = payload.get('origin')
        if origin not in {'firsthand', 'relayed', 'manual_official'}:
            raise ValueError('Declare firsthand, relayed or manually attributed official origin')
        existing_link = state.get('source_link')
        link = payload.get('source_link', existing_link)
        if existing_link and link != existing_link:
            raise ValueError('A copied entry cannot discard or replace its source lineage')
        if link:
            if origin != 'relayed':
                raise ValueError('A copied received entry remains a relayed source')
            state['source_link'] = validate_entry_source_link(conn, link)
        event_ts = payload.get('event_ts', 0)
        if type(event_ts) not in (int, float) or not math.isfinite(event_ts) or event_ts < 0:
            raise ValueError('Event time must be a known UTC timestamp or zero for unknown')
        subject = _text(payload.get('subject', ''), 240, required=True)
        body = _text(payload.get('body', ''), 65536, required=True)
        from freqinout.core.traffic_summary import REPORT_MARKER
        source = subject+'\n'+body
        if REPORT_MARKER in source or 'STATION TRAFFIC SUMMARY' in source.upper() or payload.get('derived_report'):
            raise ValueError('Derived summaries cannot become source evidence')
        context = classify_traffic_context(subject+'\n'+body,
            source_context=payload.get('context', 'unknown'), exercise_id=_text(payload.get('exercise_id', ''), 120))
        if link:
            validate_entry_source_link(conn, link, asdict(context))
        state.update(subject=subject, body=body, origin=origin,
            attribution=_text(payload.get('attribution', ''), 1000, required=True),
            place=_text(payload.get('place', ''), 240), event_ts=event_ts,
            handling=handling, group=group, topics=list(dict.fromkeys(topics)),
            context=asdict(context), publish_authorized=False, route_eligible=False)
    elif action == 'withdraw':
        state['withdrawn'] = True
    else:
        raise ValueError('Unsupported entry review action')
    state.update(actor=actor, reviewed_ts=now)
    state.pop('revision', None)
    revision = conn.execute('''INSERT INTO intelligence_entry_revisions
        (entry_id,state_json,action,actor,reason,recorded_ts) VALUES (?,?,?,?,?,?)''',
        (entry_id, json.dumps(state, ensure_ascii=False, sort_keys=True), action, actor, reason, now)).lastrowid
    return dict(state, revision=revision)


def entry_evidence(conn, entry_id):
    """Only public entries may join the unrestricted incident ledger."""
    from freqinout.core.intelligence_incidents import IncidentEvidence
    state = current_entry(conn, entry_id)
    context = state['context']
    text = state['subject']+'\n'+state['body']+'\nAttribution: '+state['attribution']
    if state['origin'] == 'manual_official':
        text += '\nManually attributed official source; analyst-provided context, independently unverified.'
    return IncidentEvidence('analyst:'+entry_id, 'analyst:'+entry_id, digest(state), str(state['revision']),
        text, tuple(state['topics']), context['kind'], context.get('exercise_id', ''), context['conflicted'],
        state['event_ts'], state['created_ts'], False, True, state['group'], 'local_report')


def _evidence_inventory(conn, incident_id):
    from freqinout.core.intelligence_incident_store import current_state, current_evidence
    state = current_state(conn, incident_id)
    if state.get('superseded_by'):
        raise ValueError('Incident was merged; review the surviving incident')
    keys = []
    for member in state['members']:
        ev = current_evidence(conn, member['evidence']['item_id'])
        if ev.key != member['key']:
            raise ValueError('Incident contains changed evidence; correct links first')
        keys.append(ev.key)
    return state, digest({'revision':state['revision'], 'keys':sorted(keys)})


def apply_assessment_review(conn, *, action, incident_id, expected_revision, expected_incident_revision,
                            payload, actor, reason, now=None):
    actor, reason = _reviewer(actor, reason)
    now = time.time() if now is None else float(now)
    if not math.isfinite(now) or now <= 0:
        raise ValueError('Invalid assessment review time')
    if action == 'withdraw':
        from freqinout.core.intelligence_incident_store import current_state
        incident = current_state(conn, incident_id)
        fingerprint = ''
    else:
        incident, fingerprint = _evidence_inventory(conn, incident_id)
    if incident['revision'] != expected_incident_revision:
        raise ValueError('Incident changed; reload evidence before assessing')
    row = conn.execute('SELECT MAX(revision) FROM intelligence_assessment_revisions WHERE incident_id=?', (incident_id,)).fetchone()
    if (row[0] or 0) != expected_revision:
        raise ValueError('Assessment changed; reload before saving')
    if action not in {'propose', 'accept', 'withdraw'}:
        raise ValueError('Choose proposal, acceptance or withdrawal')
    handling, group = _handling(payload.get('handling', 'private'), payload.get('group', ''))
    fields = {key:_text(payload.get(key, ''), 4000, required=key=='bluf' and action!='withdraw') for key in ASSESSMENT_FIELDS}
    state = dict(incident_id=incident_id, incident_revision=incident['revision'], evidence_fingerprint=fingerprint,
        evidence_keys=sorted(m['key'] for m in incident['members']), fields=fields,
        handling=handling, group=group, actor=actor, reviewed_ts=now, action=action,
        partition=incident['partition'], topics=incident['topics'])
    revision = conn.execute('''INSERT INTO intelligence_assessment_revisions
        (incident_id,state_json,action,actor,reason,recorded_ts) VALUES (?,?,?,?,?,?)''',
        (incident_id, json.dumps(state, ensure_ascii=False, sort_keys=True), action, actor, reason, now)).lastrowid
    return dict(state, revision=revision)


def assessment_view(conn, incident_id, *, audience='public', group=''):
    rows = conn.execute('''SELECT revision,state_json FROM intelligence_assessment_revisions
        WHERE incident_id=? ORDER BY revision DESC LIMIT 201''', (incident_id,)).fetchall()
    if len(rows)>200:
        # Accepted state selection must not silently depend on a truncated history.
        accepted = conn.execute('''SELECT revision,state_json FROM intelligence_assessment_revisions
            WHERE incident_id=? AND action IN ('accept','withdraw') ORDER BY revision DESC LIMIT 1''', (incident_id,)).fetchone()
    else:
        accepted = next((r for r in rows if json.loads(r[1])['action'] in {'accept','withdraw'}), None)
    latest_revision = rows[0][0] if rows else 0
    if not accepted:
        return dict(accepted=None, latest_revision=latest_revision, stale=False, unavailable=False)
    state = dict(json.loads(accepted[1]), revision=accepted[0])
    if state['action']=='withdraw' or not permitted(state, audience=audience, group=group):
        return dict(accepted=None, latest_revision=latest_revision, stale=False, unavailable=True)
    try:
        incident, fingerprint = _evidence_inventory(conn, incident_id)
    except ValueError:
        # Old text can quote now-hidden evidence. Do not show that text as current.
        return dict(accepted=None, latest_revision=latest_revision, stale=True, unavailable=True)
    stale = fingerprint != state['evidence_fingerprint']
    current_keys = {m['key'] for m in incident['members']}
    if not set(state['evidence_keys']) <= current_keys:
        return dict(accepted=None, latest_revision=latest_revision, stale=True, unavailable=True)
    return dict(accepted=state, latest_revision=latest_revision, stale=stale, unavailable=False)


def read_analyst_review(db_path, *, entry_id='', incident_id=''):
    """Explicit local Review surface; never called by global search or render."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    conn = connect_sqlite_readonly(db_path, row_factory=sqlite3.Row, timeout=.5)
    try:
        conn.execute('BEGIN')
        result = {'entries':[], 'entry':None, 'assessment':None, 'history':[], 'schema_available':False,
                  'proposal_unavailable':False}
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_entry_revisions'").fetchone():
            return result
        result['schema_available'] = True
        # Limit content materialization to selected entry; list contains no body.
        result['entries'] = [dict(row) for row in conn.execute('''SELECT r.entry_id,r.revision,
            json_extract(state_json,'$.subject') subject,json_extract(state_json,'$.handling') handling,
            json_extract(state_json,'$.withdrawn') withdrawn,json_extract(state_json,'$.source_link') source_link FROM intelligence_entry_revisions r
            WHERE revision=(SELECT MAX(n.revision) FROM intelligence_entry_revisions n WHERE n.entry_id=r.entry_id)
            ORDER BY revision DESC LIMIT 200''')]
        for row in result['entries']:
            link=row.pop('source_link',None)
            if link:
                try:validate_entry_source_link(conn,json.loads(link))
                except ValueError:
                    row.update(subject='Copied source unavailable — inspect retained history',unavailable=True)
        if entry_id:
            result['entry'] = _latest(conn, 'intelligence_entry_revisions', 'entry_id', entry_id)
            selected=result['entry']
            if selected.get('source_link'):
                try:validate_entry_source_link(conn,selected['source_link'],selected['context'])
                except ValueError:
                    result['entry']={k:selected[k] for k in ('entry_id','revision','withdrawn','handling')}
                    result['entry']['unavailable']=True
            result['history'] = [dict(r) for r in conn.execute('''SELECT revision,action,actor,reason,recorded_ts
                FROM intelligence_entry_revisions WHERE entry_id=? ORDER BY revision DESC LIMIT 200''', (entry_id,))]
        if incident_id:
            from freqinout.core.intelligence_incident_store import current_state
            incident = current_state(conn, incident_id)
            result['incident_revision'] = incident['revision']
            result['assessment'] = assessment_view(conn, incident_id, audience='private')
            # Proposals remain separate from acceptance, including in the editor.
            latest = conn.execute('''SELECT revision,state_json FROM intelligence_assessment_revisions
                WHERE incident_id=? ORDER BY revision DESC LIMIT 1''', (incident_id,)).fetchone()
            result['proposal'] = dict(json.loads(latest[1]), revision=latest[0]) if latest and json.loads(latest[1])['action']=='propose' else None
            if result['proposal']:
                try:
                    live, fingerprint = _evidence_inventory(conn, incident_id)
                    if not set(result['proposal']['evidence_keys']) <= {m['key'] for m in live['members']}:
                        result['proposal'] = None
                        result['proposal_unavailable'] = True
                    else:
                        result['proposal']['stale'] = fingerprint != result['proposal']['evidence_fingerprint']
                except ValueError:
                    result['proposal'] = None
                    result['proposal_unavailable'] = True
            result['history'] = [dict(r) for r in conn.execute('''SELECT revision,action,actor,recorded_ts
                FROM intelligence_assessment_revisions WHERE incident_id=? ORDER BY revision DESC LIMIT 200''', (incident_id,))]
        return result
    finally:
        conn.close()


def read_analyst_revision(db_path, *, revision, entry_id='', incident_id=''):
    """Explicit local retained audit, never a current-source or product API."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    if bool(entry_id) == bool(incident_id):
        raise ValueError('Select one audit record')
    table, key, identity = ('intelligence_entry_revisions', 'entry_id', entry_id) if entry_id else (
        'intelligence_assessment_revisions', 'incident_id', incident_id)
    conn=connect_sqlite_readonly(db_path, timeout=.5)
    try:
        row=conn.execute(f'''SELECT state_json,action,actor,reason,recorded_ts FROM {table}
            WHERE {key}=? AND revision=?''', (identity, revision)).fetchone()
        if not row:
            raise ValueError('Audit revision not found')
        return dict(state=json.loads(row[0]), revision=revision, action=row[1], actor=row[2], reason=row[3],
            recorded_ts=row[4], notice='RETAINED LOCAL AUDIT — may contain withdrawn or restricted content; not current evidence or publication authority.')
    finally:
        conn.close()
