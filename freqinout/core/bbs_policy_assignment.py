"""Atomic reviewed policy definition + explicit location assignment workflow."""
from dataclasses import asdict
from freqinout.core import bbs_named_access_policy as named
from freqinout.core.sqlite_utils import connect_sqlite


def _location_version(location, binding):
    return named._hash(dict(location=asdict(location), binding=binding))


def load_policy_manager(db_path):
    with connect_sqlite(db_path) as conn:
        conn.execute('BEGIN')
        records = named._policies(conn)
        bindings = named._bindings(conn)
        locations = named._locations(conn)
        policies = named.list_named_policies(conn)
        for record in policies:
            assigned = record.get('locations', ())
            names = ', '.join(row['name'] for row in assigned[:5])
            if len(assigned) > 5:
                names += f" and {len(assigned)-5} more"
            record['assignment_label'] = f"Saved assignments: {len(assigned)}" + (f" — {names}" if names else '')
        rows, versions = [], {}
        for location in locations:
            ident = location.location_id
            versions[ident] = _location_version(location, bindings.get(ident))
            try:
                refs = named.policy_refs(location.metadata)
                names = tuple(records[r['id']]['name'] for r in refs)
                warning = ''
                if ident in bindings or refs:
                    named.validate_named_write(conn, ident, location.access_rule, location.metadata,
                                               records=records, bindings=bindings)
            except (KeyError, ValueError):
                names, warning = (), 'Assignment needs repair before changes'
            if ident == named._default_id(conn):
                warning = 'Default landing location: combined policies must remain Public' + (' · ' + warning if warning else '')
            rows.append(dict(id=ident, name=location.name, enabled=location.enabled,
                             assigned=False, other_policies=names, policy_label=', '.join(names),
                             access_label=location.access_rule, warning=warning))
        return dict(policies=policies, locations=tuple(rows), location_versions=versions)


def _ids(values):
    if not isinstance(values, (list, tuple)) or len(values) > 1000 or any(not isinstance(i, str) or not i for i in values):
        raise ValueError('Choose valid locations from the manager before reviewing.')
    if len(set(values)) != len(values):
        raise ValueError('A location may be selected only once.')
    return tuple(sorted(values))


def _build_review(conn, *, policy_id, name, access_rule, inherit, policy, expected_revision,
                  location_ids, expected_assignment_ids, location_versions):
    record = named._record(policy_id, name, access_rule, inherit, policy)
    selected_ids = _ids(location_ids)
    expected_ids = _ids(expected_assignment_ids)
    records, bindings = named._policies(conn), named._bindings(conn)
    old = records.get(record['id'])
    if (old or {}).get('revision', '') != expected_revision:
        raise ValueError('The policy changed elsewhere. Reload policies and review again.')
    if old is None and len(records) >= 200:
        raise ValueError('The policy review limit is 200.')
    if any(r['id'] != record['id'] and r['name'].casefold() == record['name'].casefold() for r in records.values()):
        raise ValueError('That policy name is already used. Choose a distinct name.')
    assigned = {ident for ident, binding in bindings.items() if record['id'] in named._binding_ids(binding)}
    if assigned != set(expected_ids):
        raise ValueError('Policy assignments changed elsewhere. Reload locations and review again.')
    locations = {loc.location_id: loc for loc in named._locations(conn)}
    if set(selected_ids) - locations.keys():
        raise ValueError('A selected location is unavailable. Reload locations before saving.')
    station = named._station_snapshot(conn)
    affected, writes = [], []
    for ident in sorted(assigned | set(selected_ids)):
        loc = locations.get(ident)
        if loc is None or location_versions.get(ident) != _location_version(loc, bindings.get(ident)):
            raise ValueError('An affected location changed. Reload locations, retain your policy draft, and review again.')
        metadata = dict(loc.metadata or {}, open_rule=loc.access_rule)
        named.validate_named_write(conn, ident, loc.access_rule, metadata, records=records, bindings=bindings)
        refs = named.policy_refs(metadata)
        peers = [records[r['id']] for r in refs if r['id'] != record['id']]
        chosen = peers + ([record] if ident in selected_ids else [])
        before = named._projection(loc.access_rule, metadata)
        if chosen:
            named._check_default(conn, ident, named.combine_policies(chosen), loc.access_rule)
            rule, projected = named.project_policies(chosen, metadata)
        else:
            # Detach without broadening access: keep the old reviewed snapshot.
            projected, rule = dict(metadata), loc.access_rule
            for key in (named.POLICY_ID, named.POLICY_REV, named.POLICY_REFS):
                projected.pop(key, None)
        after = named._projection(rule, projected)
        a, b = named._effective_members(before, station), named._effective_members(after, station)
        scope = ('Access broadens to all stations admitted by the BBS.' if a is not None and b is None else
                 'Access narrows from all admitted stations to the listed members.' if a is None and b is not None else '')
        action = ('Keep assigned' if ident in assigned else 'Assign policy') if ident in selected_ids else (
            'Remove this policy; keep other assigned policies' if chosen else
            'Remove last named policy; keep current access as location-specific settings')
        added, removed = (sorted(b-a), sorted(a-b)) if a is not None and b is not None else ([], [])
        affected.append(dict(id=ident, name=loc.name, revision=location_versions[ident], before=before, after=after,
                             added=added, removed=removed, scope_note=scope, assignment_action=action,
                             policy_refs=refs, policies=[r['name'] for r in chosen]))
        values = asdict(loc)
        values.update(access_rule=rule, metadata=projected)
        writes.append(values)
    return dict(record=record, old_revision=expected_revision, affected=affected, station_snapshot=station,
                location_ids=list(selected_ids), expected_assignment_ids=list(expected_ids),
                location_versions={i:location_versions[i] for i in sorted(assigned | set(selected_ids))}, _writes=writes)


def preview_policy_assignments(db_path, *, policy_id='', name, access_rule, inherit, policy,
                               expected_revision='', location_ids=(), expected_assignment_ids=(), location_versions=None):
    import uuid
    with connect_sqlite(db_path) as conn:
        conn.execute('BEGIN')
        return _build_review(conn, policy_id=policy_id or uuid.uuid4().hex, name=name, access_rule=access_rule,
                             inherit=inherit, policy=policy, expected_revision=expected_revision,
                             location_ids=location_ids, expected_assignment_ids=expected_assignment_ids,
                             location_versions=location_versions or {})


def save_policy_assignments(db_path, review):
    from freqinout.core.varac_bbs_library_store import ensure_bbs_library_schema, upsert_bbs_location
    r = review['record']
    with connect_sqlite(db_path) as conn:
        ensure_bbs_library_schema(conn); named.ensure_schema(conn); conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        try:
            actual = _build_review(conn, policy_id=r['id'], name=r['name'], access_rule=r['access_rule'],
                inherit=r['inherit'], policy=r['policy'], expected_revision=review['old_revision'],
                location_ids=review['location_ids'], expected_assignment_ids=review['expected_assignment_ids'],
                location_versions=review['location_versions'])
            if actual != review:
                raise ValueError('Policy impact changed after review. Review again; nothing was saved.')
            payload = {key:r[key] for key in ('access_rule', 'inherit', 'policy')}
            conn.execute('INSERT INTO bbs_access_policies VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,payload=excluded.payload,revision=excluded.revision',
                         (r['id'], r['name'], named._json(payload), r['revision']))
            for values in actual['_writes']:
                named.apply_location_assignment(conn, values)
                upsert_bbs_location(conn, **values)
            conn.commit()
        except Exception:
            conn.rollback(); raise
    return dict(r, locations=[dict(id=row['id'], name=row['name']) for row in actual['affected'] if row['id'] in actual['location_ids']])
