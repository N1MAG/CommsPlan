"""Append-only analyst incident judgments on the existing serialized writer lane.

These helpers do not commit or create connections. The caller owns one atomic
transaction. Current evidence is always checked against canonical visibility,
item revision and context review revision. Historical judgment text stays audit.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
import time
import uuid

from freqinout.core.intelligence_incidents import (IncidentEvidence, accept_resolution,
    evidence_from_dict, incident_view, new_member, normalize_identity, validate_members)


def ensure_incident_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_acceptance_identity (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), private_key BLOB NOT NULL,
        public_key TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_acceptance_certificates (
        accepted_id TEXT PRIMARY KEY, certificate_json TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_accepted_briefs (
        accepted_id TEXT PRIMARY KEY, scope_key TEXT NOT NULL, snapshot_json TEXT NOT NULL,
        reviewed_text TEXT NOT NULL, reviewed_hash TEXT NOT NULL, actor TEXT NOT NULL,
        reason TEXT NOT NULL, accepted_ts REAL NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_accepted_brief_scope
        ON intelligence_accepted_briefs(scope_key,accepted_ts)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_incident_revisions (
        revision INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL,
        state_json TEXT NOT NULL, action TEXT NOT NULL, actor TEXT NOT NULL,
        reason TEXT NOT NULL, recorded_ts REAL NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_incident_revision
        ON intelligence_incident_revisions(incident_id,revision)''')


def current_state(conn, incident_id):
    row = conn.execute('''SELECT revision,state_json FROM intelligence_incident_revisions
        WHERE incident_id=? ORDER BY revision DESC LIMIT 1''', (incident_id,)).fetchone()
    if not row:
        raise ValueError('Incident was not found; reload the review')
    state = json.loads(row[1])
    state['revision'] = row[0]
    return state


def current_evidence(conn, item_id):
    """Read one exact item; no guessed event time, place or independent origin."""
    if item_id.startswith('analyst:'):
        from freqinout.core.intelligence_analyst import entry_evidence
        return entry_evidence(conn, item_id.partition(':')[2])
    from freqinout.core.message_intelligence_item_store import intelligence_review_version
    row = conn.execute('''SELECT i.parent_id,i.parent_revision,i.data_json,
        p.event_ts,p.received_ts,ip.parent_revision,p.group_name,p.source_family,p.radio_id,p.from_call,
        p.severity,p.intelligence_json,p.entities_json
        FROM message_intelligence_items i
        JOIN message_intelligence_parents ip ON ip.parent_id=i.parent_id
        JOIN message_projection p ON p.message_id=i.parent_id
        WHERE i.item_id=? AND p.deleted=0 AND p.archived=0 AND p.inbox_visible=1''', (item_id,)).fetchone()
    if not row or row[1] != row[5]:
        raise ValueError('Source is unavailable or changed; reload evidence')
    from freqinout.core.intelligence_content_scope import require_text_source
    require_text_source(conn, row[0])
    if row[7] == 'local_report':
        entity = json.loads(row[12] or '{}')
        local = entity.get('local_ncs', {}) if isinstance(entity, dict) else {}
        if local:
            live = conn.execute("SELECT 1 FROM local_operator_reports WHERE id=? AND source_app='Local NCS' AND LOWER(TRIM(COALESCE(source_kind,'')))!='intelligence_entry'", (local.get('report_id'),)).fetchone()
            if not live:
                raise ValueError('Local NCS source is unavailable; reload evidence')
    data = json.loads(row[2])
    metadata = [json.loads(value or '{}') for value in (row[11],row[12])]
    from freqinout.core.traffic_summary import REPORT_MARKER
    if (REPORT_MARKER in data['text'] or 'STATION TRAFFIC SUMMARY' in data['text'].upper()
            or any(m.get('derived_report') or str(m.get('direction','')).lower() in {'outgoing','tx','sent','draft'} for m in metadata)):
        raise ValueError('Derived reports and outgoing drafts cannot become incident source evidence')
    context = dict(data['context'])
    override = conn.execute('''SELECT kind FROM intelligence_item_context_overrides
        WHERE item_id=? ORDER BY revision DESC LIMIT 1''', (item_id,)).fetchone()
    if override:
        context.update(kind=override[0], conflicted=override[0] == 'unknown')
    # Split-item source times are not individually established by parent metadata.
    split = conn.execute('SELECT is_bulletin FROM message_intelligence_parents WHERE parent_id=?', (row[0],)).fetchone()[0]
    ev = IncidentEvidence(item_id, row[0], row[1], intelligence_review_version(conn, row[0]),
        data['text'], tuple(data['topics']), context['kind'], context.get('exercise_id', ''),
        bool(context.get('conflicted')), 0 if split else float(row[3] or 0),
        float(row[4] or 0), False, bool(data['body_complete']), str(row[6] or ''),
        str(row[7] or ''), str(row[8] or ''), str(row[9] or ''), 'unknown' if split else str(row[10] or 'unknown'))
    return evidence_from_dict(asdict(ev))


def available_evidence_keys(conn, state):
    result = set()
    for member in state['members']:
        try:
            ev = current_evidence(conn, member['evidence']['item_id'])
        except ValueError:
            continue
        if ev.key == member['key']:
            result.add(ev.key)
    return result


def _check_live(conn, members):
    for member in members:
        if current_evidence(conn, member['evidence']['item_id']).key != member['key']:
            raise ValueError('Source or context review changed; reload before saving')


def apply_incident_review(conn, *, action, expected, payload, actor, reason, now=None):
    """Create/link/unlink/split/merge/scoped resolution, with optimistic revisions."""
    actor, reason = str(actor).strip(), str(reason).strip()
    if not actor or not reason or len(actor) > 160 or len(reason) > 2000:
        raise ValueError('An actor and bounded review reason are required')
    now = time.time() if now is None else float(now)
    if len(expected) > 2 or len(json.dumps(payload).encode()) > 4194304:
        raise ValueError('Incident review exceeds its bounded scope')
    states = {key: current_state(conn, key) for key in expected}
    if any(states[key]['revision'] != revision for key, revision in expected.items()):
        raise ValueError('Another incident review was saved; reload before saving')
    if any(state.get('superseded_by') for state in states.values()):
        raise ValueError('Incident was merged; select its current incident')
    changes = []
    if action == 'create':
        if states:
            raise ValueError('Creation cannot replace an existing incident')
        members = payload['members']
        _check_live(conn, members)
        partition = validate_members(members)
        state = {'incident_id': str(uuid.uuid4()), 'label': str(payload['label']).strip(),
                 'identity': normalize_identity(payload['identity']), 'partition': partition,
                 'members': members, 'resolutions': [], 'status': 'unknown', 'standing': False,
                 'revision': 0}
        changes.append(state)
    elif action in {'link', 'replace', 'unlink', 'split', 'identity', 'status', 'standing', 'resolve'}:
        if len(states) != 1:
            raise ValueError('Select one current incident')
        state = deepcopy(next(iter(states.values())))
        if action == 'replace':
            removed = set(payload['keys'])
            if not removed or not removed <= {m['key'] for m in state['members']}:
                raise ValueError('Select current links to replace')
            state['members'] = [m for m in state['members'] if m['key'] not in removed] + payload['members']
            _check_live(conn, state['members'])
            if validate_members(state['members']) != state['partition']:
                raise ValueError('Traffic partitions differ; create a separate incident')
            state['resolutions'] = [r for r in state['resolutions'] if r['evidence_key'] not in removed]
        elif action == 'link':
            _check_live(conn, state['members'])
            _check_live(conn, payload['members'])
            state['members'].extend(payload['members'])
            if validate_members(state['members']) != state['partition']:
                raise ValueError('Traffic partitions differ')
            # An old late arrival does not undo an accepted resolution. Newer or
            # undated evidence is flagged by the current view for fresh review;
            # only an explicit status decision reopens accepted scopes.
        elif action in {'unlink', 'split'}:
            selected = set(payload['keys'])
            moved = [m for m in state['members'] if m['key'] in selected]
            if len(moved) != len(selected) or not moved:
                raise ValueError('Select current evidence to move or unlink')
            state['members'] = [m for m in state['members'] if m['key'] not in selected]
            if not state['members']:
                raise ValueError('Keep at least one source in the incident')
            state['resolutions'] = [r for r in state['resolutions'] if r['evidence_key'] not in selected]
            if action == 'split':
                _check_live(conn, moved)
                child = deepcopy(state)
                child.update(incident_id=str(uuid.uuid4()), revision=0, label=str(payload['label']).strip(),
                             identity=normalize_identity(payload['identity']), members=moved,
                             resolutions=[], status='unknown', standing=False)
                changes.append(child)
        elif action == 'identity':
            _check_live(conn,state['members'])
            state['identity']=normalize_identity(payload['identity'])
            state['label']=str(payload['label']).strip()
            state['resolutions']=[]
            state['status']='unknown'
        elif action == 'status':
            if payload['status'] not in {'active', 'quiet', 'unknown'}:
                raise ValueError('Resolution needs affected-scope source evidence')
            state['status'] = payload['status']
            if payload['status'] == 'active':
                # Explicit analyst reopening; historical resolution remains auditable.
                state['resolutions'] = []
        elif action == 'standing':
            if type(payload['standing']) is not bool:
                raise ValueError('Standing selection must be explicit')
            state['standing'] = payload['standing']
        elif action == 'resolve':
            _check_live(conn, state['members'])
            resolution = accept_resolution(state, **payload)
            if resolution['effective_ts'] > now:
                raise ValueError('A future event cannot resolve current impacts')
            state['resolutions'] = [r for r in state['resolutions'] if r['scope'] != resolution['scope']] + [resolution]
        changes.append(state)
    elif action == 'merge':
        if len(states) != 2 or payload.get('target') not in states:
            raise ValueError('Select two incidents and their surviving incident')
        target = deepcopy(states[payload['target']])
        other = deepcopy(next(state for key, state in states.items() if key != payload['target']))
        if target['partition'] != other['partition']:
            raise ValueError('Incidents cannot merge across exercise/test partitions')
        by_item = {m['evidence']['item_id']: m for m in target['members']}
        for member in other['members']:
            old = by_item.get(member['evidence']['item_id'])
            if old and old != member:
                raise ValueError('Conflicting item scope/revision needs review before merge')
            by_item[member['evidence']['item_id']] = member
        target['members'] = list(by_item.values())
        _check_live(conn, target['members'])
        # No automatic resolution survives changing the incident's reviewed scope.
        target['resolutions'] = []
        target['status'] = 'unknown'
        target['standing'] = bool(target['standing'] or other['standing'])
        other['superseded_by'] = target['incident_id']
        changes.extend((target, other))
    else:
        raise ValueError('Unsupported incident review action')
    for state in changes:
        if action in {'replace','unlink','split','merge','identity'}:
            state['correction_version'] = int(state.get('correction_version',0)) + 1
        validate_members(state['members'])
        state['topics'] = sorted({topic for member in state['members'] for topic in member['evidence']['topics']})
        if not state['label'] or len(state['label']) > 240:
            raise ValueError('Name the incident using at most 240 characters')
        encoded = json.dumps(state, ensure_ascii=False, sort_keys=True)
        if len(encoded.encode()) > 4194304:
            raise ValueError('Incident exceeds its evidence-size bound')
        cursor = conn.execute('''INSERT INTO intelligence_incident_revisions
            (incident_id,state_json,action,actor,reason,recorded_ts) VALUES (?,?,?,?,?,?)''',
            (state['incident_id'], encoded, action, actor, reason, now))
        state['revision'] = cursor.lastrowid
    return {'saved': True, 'incidents': changes}


def read_incident_review(db_path, *, incident_id='', item_id='', now=None):
    """Worker read: summaries first; full source/history behind selected incident."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    import sqlite3
    conn = connect_sqlite_readonly(db_path, row_factory=sqlite3.Row, timeout=.5)
    try:
        conn.execute('BEGIN')
        result = {}
        if item_id:
            ev = current_evidence(conn, item_id)
            result['evidence'] = asdict(ev)
            result['evidence_key'] = ev.key
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_incident_revisions'").fetchone()
        if not exists:
            result['rows'] = ()
            return result
        if incident_id:
            state = current_state(conn, incident_id)
            keys = available_evidence_keys(conn, state)
            result['view'] = incident_view(state, available_keys=keys, now=time.time() if now is None else now)
            # Historical source payloads are private to the append-only audit;
            # the current workspace must not resurrect hidden/revised evidence.
            visible_state = deepcopy(state)
            visible_state['members'] = result['view']['members']
            visible_state['resolutions'] = result['view']['resolutions']
            visible_state['unavailable_members'] = result['view']['unavailable_members']
            result['unavailable_links'] = tuple({'key': m['key']} for m in state['members'] if m['key'] not in keys)
            result['state'] = visible_state
            result['history'] = tuple(dict(row) for row in conn.execute('''SELECT revision,action,actor,reason,recorded_ts
                FROM intelligence_incident_revisions WHERE incident_id=? ORDER BY revision DESC LIMIT 200''', (incident_id,)))
        result['rows'] = tuple(dict(row) for row in conn.execute('''SELECT r.incident_id,r.revision,
            json_extract(r.state_json,'$.label') label,json_extract(r.state_json,'$.partition') partition,
            json_extract(r.state_json,'$.topics') topics,
            'Inspect current evidence' status
            FROM intelligence_incident_revisions r WHERE r.revision=(SELECT MAX(n.revision)
            FROM intelligence_incident_revisions n WHERE n.incident_id=r.incident_id)
            AND json_extract(r.state_json,'$.superseded_by') IS NULL ORDER BY r.revision DESC LIMIT 200'''))
        return result
    finally:
        conn.close()
