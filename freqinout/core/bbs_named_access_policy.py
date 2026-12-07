"""Reviewed reusable BBS membership policies; no native or filesystem side effects.

Legacy authorization remains materialized per location. A separate binding detects
missing/corrupt projections; policy changes and all bindings commit atomically.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import uuid

from freqinout.core.bbs_access_policy import normalize_access_policy, effective_callsigns, validate_location_access
from freqinout.core.sqlite_utils import connect_sqlite

POLICY_ID = 'bbs_access_policy_id'
POLICY_REV = 'bbs_access_policy_revision'
POLICY_REFS = 'bbs_access_policy_refs'
MAX_LOCATION_POLICIES = 32


def _reference_identity(refs):
    if len(refs) == 1:
        return refs[0]['id'], refs[0]['revision']
    return _json([r['id'] for r in refs]), _hash(refs)


def policy_refs(metadata):
    """Decode the exact pinned selection; never drop malformed references."""
    metadata = metadata or {}
    ident, revision = metadata.get(POLICY_ID, ''), metadata.get(POLICY_REV, '')
    if POLICY_REFS not in metadata:
        if not ident and not revision:
            return []
        if not isinstance(ident, str) or not ident or ident.startswith('[') or not isinstance(revision, str) or not revision:
            raise ValueError('Named policy references are unavailable or damaged. Review the assignment.')
        return [dict(id=ident, revision=revision)]
    refs = metadata[POLICY_REFS]
    if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_LOCATION_POLICIES:
        raise ValueError('Select 1–32 valid policies, or explicitly use location-specific access.')
    if any(not isinstance(r, dict) or set(r) != {'id', 'revision'} or
           any(not isinstance(r[k], str) or not r[k] or len(r[k]) > 128 for k in ('id', 'revision')) for r in refs):
        raise ValueError('Named policy references are damaged. Review the assignment.')
    refs = sorted((dict(r) for r in refs), key=lambda r: r['id'])
    if len({r['id'] for r in refs}) != len(refs) or _reference_identity(refs) != (ident, revision):
        raise ValueError('Named policy selection is inconsistent. Review the complete assignment.')
    return refs


def _binding_ids(binding):
    ident = binding[0]
    if ident.startswith('['):
        values = json.loads(ident)
        if (not isinstance(values, list) or not 2 <= len(values) <= MAX_LOCATION_POLICIES
                or any(not isinstance(v, str) or not v for v in values)
                or values != sorted(set(values))):
            raise ValueError('The saved policy combination is damaged.')
        return values
    return [ident]


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS bbs_access_policies(id TEXT PRIMARY KEY,name TEXT NOT NULL COLLATE NOCASE UNIQUE,payload TEXT NOT NULL,revision TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS bbs_location_access_policies(location_id TEXT PRIMARY KEY,policy_id TEXT NOT NULL,policy_revision TEXT NOT NULL,projection_hash TEXT NOT NULL)')


def _record(policy_id, name, access_rule, inherit, policy):
    name = ' '.join(str(name).split())
    if not name or len(name) > 120 or any(ord(c) < 32 for c in name):
        raise ValueError('Use a policy name of 1–120 characters.')
    if access_rule not in ('Public', 'Allowed callsigns only'):
        raise ValueError('Choose Public or Allowed callsigns for this policy.')
    if access_rule == 'Public':
        p = normalize_access_policy(None)
        inherit = False
    else:
        p = normalize_access_policy(policy)
    record = dict(id=str(policy_id), name=name, access_rule=access_rule, inherit=bool(inherit), policy=p)
    validate_location_access(access_rule, dict(inherit_global_allowed_callsigns=record['inherit'], allowed_callsigns=effective_callsigns(p)))
    record['revision'] = _hash(record)
    return record


def _policies(conn):
    if not _exists(conn, 'bbs_access_policies'):
        return {}
    rows = conn.execute('SELECT id,name,payload,revision FROM bbs_access_policies ORDER BY name COLLATE NOCASE LIMIT 201').fetchall()
    if len(rows) > 200:
        raise ValueError('The policy review limit is 200. Review the policy catalog before continuing.')
    result = {}
    for ident, name, raw, revision in rows:
        value = json.loads(raw)
        record = _record(ident, name, value['access_rule'], value['inherit'], value['policy'])
        if record['revision'] != revision:
            raise ValueError('A saved BBS access policy is damaged. No access changes were applied.')
        result[ident] = record
    return result


def _bindings(conn):
    if not _exists(conn, 'bbs_location_access_policies'):
        return {}
    rows = conn.execute('SELECT location_id,policy_id,policy_revision,projection_hash FROM bbs_location_access_policies LIMIT 1001').fetchall()
    if len(rows) > 1000:
        raise ValueError('The location policy review limit is 1000.')
    return {r[0]: r[1:] for r in rows}


def _locations(conn):
    from freqinout.core.varac_bbs_library_store import list_bbs_locations
    if conn.execute('SELECT COUNT(*) FROM bbs_locations').fetchone()[0] > 1000:
        raise ValueError('The location review limit is 1000.')
    return list_bbs_locations(conn, include_disabled=True)


def list_named_policies(conn):
    result = _policies(conn)
    bindings = _bindings(conn)
    names = dict(conn.execute('SELECT location_id,name FROM bbs_locations LIMIT 1001'))
    assigned = {}
    for ident, binding in bindings.items():
        for policy_id in _binding_ids(binding):
            assigned.setdefault(policy_id, []).append(dict(id=ident, name=names.get(ident, ident)))
    return [dict(r, locations=assigned.get(r['id'], [])) for r in result.values()]


def _projection(rule, metadata):
    return dict(access_rule=rule, inherit=bool(metadata.get('inherit_global_allowed_callsigns', True)),
                policy=normalize_access_policy(metadata.get('access_policy_v1'), metadata.get('allowed_callsigns', [])),
                allowed_callsigns=effective_callsigns(dict(version=1, manual_callsigns=metadata.get('allowed_callsigns', []))))


def project_policy(record, metadata):
    """Who changes here; code, listing, folders and retention stay local."""
    return project_policies([record], metadata)


def combine_policies(records):
    """Canonical OR of valid pinned policies, independent of selection order."""
    if not 1 <= len(records) <= MAX_LOCATION_POLICIES:
        raise ValueError('Select between 1 and 32 named policies.')
    records = sorted(records, key=lambda r: r['id'])
    if len({r['id'] for r in records}) != len(records):
        raise ValueError('A policy may be selected only once.')
    for r in records:
        canonical = _record(r['id'], r['name'], r['access_rule'], r['inherit'], r['policy'])
        if canonical['revision'] != r['revision']:
            raise ValueError('A selected policy is damaged. Refresh and review it.')
    refs = [dict(id=r['id'], revision=r['revision']) for r in records]
    ident, revision = _reference_identity(refs)
    public = any(r['access_rule'] == 'Public' for r in records)
    groups = {}
    for r in records:
        for source in r['policy']['group_sources']:
            groups.setdefault(source['family'], set()).update(source['groups'])
    role_sources = sorted({role for r in records for role in r['policy'].get('role_sources', ())})
    role_values = (dict(role_sources=role_sources,
                       resolved_role_callsigns=[c for r in records for c in r['policy'].get('resolved_role_callsigns', ())])
                   if role_sources else {})
    policy = normalize_access_policy(dict(version=2 if role_sources else 1,
        manual_callsigns=[c for r in records for c in r['policy']['manual_callsigns']],
        resolved_group_callsigns=[c for r in records for c in r['policy']['resolved_group_callsigns']],
        group_sources=[dict(family=f, groups=sorted(g)) for f,g in sorted(groups.items())], **role_values))
    return dict(id=ident, revision=revision, refs=refs,
                name=' + '.join(r['name'] for r in sorted(records, key=lambda r:r['name'].casefold())),
                access_rule='Public' if public else 'Allowed callsigns only',
                inherit=False if public else any(r['inherit'] for r in records),
                policy=normalize_access_policy(None) if public else policy)


def project_policies(records, metadata):
    record = combine_policies(records)
    metadata = dict(metadata or {})
    code = 'access code' in str(metadata.get('open_rule', '')).lower()
    restricted = record['access_rule'] != 'Public'
    rule = ('Allowed callsigns + access code' if code else 'Allowed callsigns only') if restricted else ('Access code required' if code else 'Public')
    metadata.update(open_rule=rule, inherit_global_allowed_callsigns=record['inherit'],
                    access_policy_v1=record['policy'], allowed_callsigns=effective_callsigns(record['policy']),
                    **{POLICY_ID: record['id'], POLICY_REV: record['revision'], POLICY_REFS: record['refs']})
    return rule, metadata


def _resolve_assignment(conn, metadata, records=None):
    refs = policy_refs(metadata)
    if not refs:
        raise ValueError('Named policy assignment is missing. Review the selection.')
    records = _policies(conn) if records is None else records
    selected = []
    for ref in refs:
        record = records.get(ref['id'])
        if record is None or record['revision'] != ref['revision']:
            raise ValueError('A selected policy changed or is unavailable. Refresh and review the complete selection.')
        selected.append(record)
    return selected


def _default_id(conn):
    row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_default_location_id'").fetchone()
    return str(row[0]) if row else 'default'


def _check_default(conn, location_id, record, access_rule='Public'):
    if location_id == _default_id(conn) and record['access_rule'] != 'Public':
        raise ValueError('The default landing location uses station connection access. Assign a Public policy here; use another location for a restricted policy.')
    if location_id == _default_id(conn) and 'access code' in access_rule.lower():
        raise ValueError('The default landing location uses the station access-code policy. Use another location for a location-specific code.')


def validate_named_write(conn, location_id, access_rule, metadata, *, records=None, bindings=None):
    """Other writers may change local properties, never overwrite a binding."""
    binding = (_bindings(conn) if bindings is None else bindings).get(location_id)
    ident = str((metadata or {}).get(POLICY_ID) or '')
    if not binding and not ident and POLICY_REFS not in (metadata or {}):
        return
    selected = _resolve_assignment(conn, metadata, records)
    record = combine_policies(selected)
    if not binding or binding[:2] != (record['id'], record['revision']):
        raise ValueError('The named access policy changed or is unavailable. Refresh and review the assignment.')
    expected_rule, expected_meta = project_policies(selected, metadata)
    projection = _projection(access_rule, metadata)
    if (metadata.get(POLICY_REV) != record['revision'] or access_rule != expected_rule
            or projection != _projection(expected_rule, expected_meta) or binding[2] != _hash(projection)):
        raise ValueError('Named policy access must be changed through its policy manager. Refresh and review before saving.')
    _check_default(conn, location_id, record, access_rule)


def check_location_assignment(conn, values):
    metadata = values.get('metadata') or {}
    refs = policy_refs(metadata)
    if not refs:
        return
    selected = _resolve_assignment(conn, metadata)
    record = combine_policies(selected)
    _check_default(conn, str(values['location_id']), record, values['access_rule'])
    rule, projected = project_policies(selected, metadata)
    if _projection(values['access_rule'], metadata) != _projection(rule, projected):
        raise ValueError('The policy assignment preview is stale. Reselect the policy and review it.')


def apply_location_assignment(conn, values):
    """Called only within an explicit, revision-checked location Save transaction."""
    check_location_assignment(conn, values)
    metadata = values.get('metadata') or {}
    ident = str(metadata.get(POLICY_ID) or '')
    location_id = str(values['location_id'])
    if not ident:
        if _exists(conn, 'bbs_location_access_policies'):
            conn.execute('DELETE FROM bbs_location_access_policies WHERE location_id=?', (location_id,))
        return
    selected = _resolve_assignment(conn, metadata)
    record = combine_policies(selected)
    _check_default(conn, location_id, record)
    expected_rule, expected_meta = project_policies(selected, metadata)
    if _projection(values['access_rule'], metadata) != _projection(expected_rule, expected_meta):
        raise ValueError('The policy assignment preview is stale. Reselect the policy and review it.')
    ensure_schema(conn)
    conn.execute('INSERT OR REPLACE INTO bbs_location_access_policies VALUES(?,?,?,?)',
                 (location_id, ident, record['revision'], _hash(_projection(expected_rule, expected_meta))))


def _station_snapshot(conn):
    return dict(conn.execute("SELECT key,value FROM bbs_library_meta WHERE key IN ('station_allowed_callsigns','station_limit_access_enabled','station_access_policy_v1')"))


def _effective_members(state, station):
    global_calls = effective_callsigns(dict(version=1, manual_callsigns=station.get('station_allowed_callsigns', '')))
    global_set = set(global_calls) if station.get('station_limit_access_enabled') == '1' and global_calls else None
    if state['access_rule'] == 'Public' or state['inherit'] or not state['allowed_callsigns']:
        return global_set
    local = set(state['allowed_callsigns'])
    return local & global_set if global_set is not None else local


def preview_named_policy(db_path, *, policy_id='', name, access_rule, inherit, policy, expected_revision=''):
    record = _record(policy_id or uuid.uuid4().hex, name, access_rule, inherit, policy)
    with connect_sqlite(db_path) as conn:
        conn.execute('BEGIN')
        records = _policies(conn)
        old = records.get(record['id'])
        if old is None and len(records) >= 200:
            raise ValueError('The policy review limit is 200.')
        if (old or {}).get('revision', '') != expected_revision:
            raise ValueError('The policy changed elsewhere. Reload it and review again.')
        if any(r['id'] != record['id'] and r['name'].casefold() == record['name'].casefold() for r in records.values()):
            raise ValueError('That policy name is already used. Choose a distinct name.')
        bindings = _bindings(conn)
        affected = []
        station = _station_snapshot(conn)
        for location in _locations(conn):
            binding = bindings.get(location.location_id)
            if not binding or record['id'] not in _binding_ids(binding):
                continue
            metadata = dict(location.metadata or {}, open_rule=location.access_rule)
            validate_named_write(conn, location.location_id, location.access_rule, metadata, records=records, bindings=bindings)
            selected = _resolve_assignment(conn, metadata, records)
            after_selected = [record if r['id'] == record['id'] else r for r in selected]
            _check_default(conn, location.location_id, combine_policies(after_selected))
            rule, after_meta = project_policies(after_selected, metadata)
            before, after = _projection(location.access_rule, metadata), _projection(rule, after_meta)
            a,b = _effective_members(before, station), _effective_members(after, station)
            scope_note = ('Access broadens to all stations admitted by the BBS.' if a is not None and b is None else
                          'Access narrows from all admitted stations to the listed members.' if a is None and b is not None else '')
            added, removed = (sorted(b-a), sorted(a-b)) if a is not None and b is not None else ([], [])
            affected.append(dict(id=location.location_id, name=location.name, revision=_hash(asdict(location)),
                                 before=before, after=after, added=added, removed=removed, scope_note=scope_note,
                                 policy_refs=policy_refs(metadata), policies=[r['name'] for r in after_selected]))
        return dict(record=record, old_revision=expected_revision, affected=affected, station_snapshot=station)


def save_named_policy(db_path, review):
    from freqinout.core.varac_bbs_library_store import ensure_bbs_library_schema, upsert_bbs_location
    r = review['record']
    record = _record(r['id'], r['name'], r['access_rule'], r['inherit'], r['policy'])
    if record != r:
        raise ValueError('Policy review is invalid. Review again.')
    with connect_sqlite(db_path) as conn:
        ensure_bbs_library_schema(conn)
        ensure_schema(conn)
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        try:
            if _station_snapshot(conn) != review.get('station_snapshot', {}):
                raise ValueError('BBS access changed after review. Review the policy impact again.')
            records = _policies(conn)
            old = records.get(record['id'])
            if (old or {}).get('revision', '') != review['old_revision']:
                raise ValueError('The policy changed after review. Reload and review again.')
            if old is None and len(records) >= 200:
                raise ValueError('The policy review limit is 200.')
            if any(p['id'] != record['id'] and p['name'].casefold() == record['name'].casefold() for p in _policies(conn).values()):
                raise ValueError('That policy name is already used. Review and choose another name.')
            bindings = _bindings(conn)
            assigned = {k for k,b in bindings.items() if record['id'] in _binding_ids(b)}
            expected = {row['id']: row for row in review['affected']}
            if assigned != set(expected):
                raise ValueError('Policy assignments changed after review. Review every affected location again.')
            locations = {loc.location_id: loc for loc in _locations(conn)}
            for ident in assigned:
                loc = locations.get(ident)
                if loc is None or _hash(asdict(loc)) != expected[ident]['revision']:
                    raise ValueError('An affected location changed after review. Review again; no changes were saved.')
                validate_named_write(conn, ident, loc.access_rule, dict(loc.metadata or {}), records=records, bindings=bindings)
                selected = _resolve_assignment(conn, loc.metadata, records)
                if policy_refs(loc.metadata) != expected[ident]['policy_refs']:
                    raise ValueError('An affected policy combination changed after review. Review again.')
                _check_default(conn, ident, combine_policies([record if r['id'] == record['id'] else r for r in selected]))
            payload = {k:record[k] for k in ('access_rule','inherit','policy')}
            conn.execute('INSERT INTO bbs_access_policies VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,payload=excluded.payload,revision=excluded.revision',
                         (record['id'],record['name'],_json(payload),record['revision']))
            for ident in assigned:
                loc = locations[ident]
                selected = _resolve_assignment(conn, loc.metadata, records)
                selected = [record if r['id'] == record['id'] else r for r in selected]
                rule, metadata = project_policies(selected, dict(loc.metadata or {}, open_rule=loc.access_rule))
                values = asdict(loc)
                values.update(access_rule=rule, metadata=metadata)
                apply_location_assignment(conn, values)
                upsert_bbs_location(conn, **values)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return record


def sanitize_named_locations(conn, locations):
    """Fail closed on unresolved/corrupt bindings, preserving legacy-only rows."""
    try:
        bindings, records = _bindings(conn), _policies(conn)
    except Exception:
        bindings = {row[0]: ('unavailable','','') for row in conn.execute('SELECT location_id FROM bbs_location_access_policies')} if _exists(conn,'bbs_location_access_policies') else {}
        records = {}
    result = []
    for row in locations:
        row = dict(row)
        ident = str(row.get(POLICY_ID) or '')
        binding = bindings.get(row['id'])
        if ident or binding or POLICY_REFS in row:
            try:
                validate_named_write(conn, row['id'], row.get('open_rule','Public'), row, records=records, bindings=bindings)
            except Exception:
                row.update(enabled=False, **{POLICY_ID: ident or (binding[0] if binding else 'unavailable'), 'bbs_access_policy_error': 'Named policy is unavailable or inconsistent; access disabled.'})
        result.append(row)
    return result
