"""Field ownership and atomic saves for compact Software Administration forms."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping


FAMILY_STATE_KEYS: dict[str, tuple[str, ...]] = {
    "js8call": (
        "path_js8call", "js8_profile_path", "js8_host", "js8_port",
        "js8_offset_hz", "js8_directed_path",
    ),
    "fast_light": (
        "path_flrig", "flrig_port", "path_fldigi", "fldigi_host",
        "fldigi_port", "fldigi_log_path", "fldigi_checkin_dir",
        "path_flmsg", "path_flamp", "message_paths.flmsg",
        "message_paths.flamp",
    ),
    "varac": (
        "varac_path", "varac_ini_path", "varac_launch_cmd",
        "message_paths.varac", "varac_incoming_path", "varac_outbox_dir",
        "varac_bbs_dir", "varac_bbs_archive_dir", "varac_bbs_enabled",
        "varac_bbs_limit_access_enabled", "varac_bbs_allowed_callsigns",
        "varac_bbs_allowed_group_sources", "varac_bbs_announce_enabled",
        "varac_bbs_auto_archive_enabled", "varac_bbs_auto_archive_days",
        "varac_guard_allow_bbs_allowed_callsigns",
        "varac_guard_allow_operator_trusted", "varac_bbs_vault_enabled",
        "varac_guard_access_policy_v1",
        "varac_bbs_vault_managed_root", "varac_bbs_vault_default_location_id",
        "varac_bbs_vault_global_code_policy", "varac_bbs_vault_trigger_mode",
        "varac_bbs_vault_return_mode", "varac_bbs_vault_failed_attempt_limit",
        "varac_bbs_vault_cooldown_seconds", "varac_bbs_vault_idle_timeout_seconds",
        "varac_bbs_vault_flamp_enabled", "varac_bbs_vault_flamp_relay_dir",
        "varac_bbs_vault_flamp_listing_max_age_days",
        "varac_bbs_vault_locations_v1", "varac_bbs_sweeper_rules_v1",
        "varac_bbs_vault_runtime_state_v1", "varac_bbs_vault_last_summary",
    ),
    "commstat": ("path_commstat",),
    "external_spotter": ("path_js8spotter",),
    "fio_spotter": ("js8_forms_path",),
}


def family_state_keys(family_key: str) -> tuple[str, ...]:
    return FAMILY_STATE_KEYS.get(str(family_key or "").strip().lower(), ())


def _read(source: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    current: Any = source
    for part in dotted_key.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _write(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    current = target
    for part in parts[:-1]:
        existing = current.get(part)
        copied = deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
        current[part] = copied
        current = copied
    current[parts[-1]] = deepcopy(value)


def merge_family_state(
    persisted_state: Mapping[str, Any],
    draft_state: Mapping[str, Any],
    family_key: str,
) -> dict[str, Any]:
    """Merge only one family's owned values into a persisted base state."""

    merged = deepcopy(dict(persisted_state or {}))
    for key in family_state_keys(family_key):
        present, value = _read(draft_state, key)
        if present:
            _write(merged, key, value)
    source_id = draft_state.get("_source_profile_id")
    if source_id not in (None, "", 0, "0"):
        merged["_source_profile_id"] = source_id
    return merged


def family_state_changed(
    persisted_state: Mapping[str, Any],
    draft_state: Mapping[str, Any],
    family_key: str,
) -> bool:
    for key in family_state_keys(family_key):
        base_present, base_value = _read(persisted_state, key)
        draft_present, draft_value = _read(draft_state, key)
        if draft_present and (not base_present or draft_value != base_value):
            return True
    return False


__all__ = [
    "FAMILY_STATE_KEYS",
    "family_state_changed",
    "family_state_keys",
    "merge_family_state",
]


# Compact legacy forms own only these columns. Native identity/launch choices
# continue through the operator application adapter, never this projection.
_PROFILE_COLUMNS = {
    'path_js8call': 'js8_install_path', 'js8_profile_path': 'js8_profile_path',
    'js8_host': 'js8_host', 'js8_port': 'js8_port', 'js8_offset_hz': 'js8_offset_hz',
    'js8_directed_path': 'js8_directed_path', 'js8_forms_path': 'js8_forms_path',
    'path_js8spotter': 'spotter_launch_path', 'path_commstat': 'commstat_launch_path',
    'path_flrig': 'flrig_path', 'path_fldigi': 'fldigi_path', 'path_flmsg': 'flmsg_path',
    'path_flamp': 'flamp_path', 'message_paths.flmsg': 'flmsg_message_path',
    'message_paths.flamp': 'flamp_message_path', 'message_paths.varac': 'varac_incoming_path',
    'varac_path': 'varac_install_path', 'varac_launch_cmd': 'launch_cmd',
}
_APP_COLUMNS = {
    'path_js8call': ('js8call', 'install_path'), 'js8_profile_path': ('js8call', 'profile_path'),
    'js8_host': ('js8call', 'host'), 'js8_port': ('js8call', 'port'),
    'js8_offset_hz': ('js8call', 'offset_hz'), 'js8_directed_path': ('js8call', 'directed_path'),
    'js8_forms_path': ('js8call', 'forms_path'), 'path_commstat': ('js8call', 'commstat_launch_path'),
    'path_js8spotter': ('js8call', 'spotter_launch_path'),
    'path_flrig': ('fast_light', 'flrig_path'), 'path_fldigi': ('fast_light', 'fldigi_path'),
    'flrig_port': ('fast_light', 'flrig_port'), 'fldigi_host': ('fast_light', 'fldigi_host'),
    'fldigi_port': ('fast_light', 'fldigi_port'), 'fldigi_log_path': ('fast_light', 'fldigi_log_path'),
    'fldigi_checkin_dir': ('fast_light', 'fldigi_checkin_dir'),
    'varac_path': ('varac', 'install_path'), 'varac_ini_path': ('varac', 'ini_path'),
    'varac_launch_cmd': ('varac', 'launch_cmd'), 'message_paths.varac': ('varac', 'incoming_path'),
    'varac_incoming_path': ('varac', 'incoming_path'),
}

def _save_external_spotter_launch(store, conn, profile, path):
    """Save the external launch identity while retaining radio launch choices."""
    import json
    from dataclasses import replace
    from freqinout.core.multi_radio_store import _utc_now_iso

    radio_id = int(profile['id'])
    conn.execute(
        'UPDATE device_profiles SET use_external_js8spotter=? '
        'WHERE id=? AND use_external_js8spotter IS NULL',
        (int(bool(profile.get('use_external_js8spotter'))), radio_id),
    )
    records = list(store.list_radio_software_identity_records(radio_id))
    record = next((item for item in records if item.family_key == 'external_js8spotter'), None)
    component = None
    if record is not None:
        component = next((item for item in record.components
                          if item.component_id == 'external-js8spotter'), None)
        if component is None:
            raise ValueError('The External Spotter identity needs repair before its application can be saved.')
        argv = (path, *component.argv[1:])
        component_readiness = dict(component.readiness)
        if 'executable' in component_readiness:
            component_readiness['executable'] = path
        component_launch = dict(component.launch)
        if not path:
            component_launch['operator_starts'] = True
            component_launch['at_startup'] = False
        component = replace(component, argv=argv, readiness=component_readiness, launch=component_launch)
        launch = dict(record.launch)
        launch_argv = dict(launch.get('argv') or {})
        launch_argv[component.component_id] = argv
        launch['argv'] = launch_argv
        readiness = dict(record.readiness)
        if component.component_id in readiness:
            readiness[component.component_id] = component_readiness
        updated = replace(record, components=tuple(
            component if item.component_id == component.component_id else item
            for item in record.components
        ), launch=launch, readiness=readiness)
        records = [updated if item.family_key == 'external_js8spotter' else item for item in records]
        record = updated

    rows = conn.execute(
        "SELECT * FROM radio_launch_bundle_items WHERE radio_profile_id=? AND app_name='JS8Spotter' "
        "ORDER BY enabled DESC, display_order, instance_key", (radio_id,),
    ).fetchall()
    exact_key = f'{record.bundle_id}:external-js8spotter' if record else ''
    exact = next((row for row in rows if row['instance_key'] == exact_key), None)
    active = [row for row in rows if row['enabled']]
    if exact is None and len(active) != 1 and len(rows) > 1:
        raise ValueError('Multiple External Spotter launch entries need review in Launch Control.')
    row = exact or (active[0] if len(active) == 1 else rows[0] if rows else None)
    if row is not None:
        try:
            readiness = json.loads(row['readiness_json'] or '{}')
        except (ValueError, TypeError):
            raise ValueError('Review the External Spotter launch settings before saving.')
        if not isinstance(readiness, dict):
            raise ValueError('Review the External Spotter launch settings before saving.')
        if 'executable' in readiness:
            readiness['executable'] = path
        if not path:
            readiness['operator_starts'] = True
        conn.execute(
            'UPDATE radio_launch_bundle_items SET path_override=?, readiness_json=?, updated_utc=? '
            'WHERE radio_profile_id=? AND instance_key=?',
            (path, json.dumps(readiness, sort_keys=True), _utc_now_iso(), radio_id, row['instance_key']),
        )
    elif path:
        conn.execute(
            "INSERT INTO radio_launch_bundles "
            "(radio_profile_id,schema_version,launch_enabled,migrated_from_legacy,updated_utc) "
            "VALUES (?,1,0,0,?) ON CONFLICT(radio_profile_id) DO NOTHING",
            (radio_id, _utc_now_iso()),
        )
        dependencies = []
        readiness = {}
        if component is not None:
            cross = record.launch.get('cross_family_dependencies', {})
            dependencies = [str(item.get('family_key')) for item in cross.get(component.component_id, ())
                            if item.get('family_key')]
            readiness = dict(component.readiness)
        conn.execute(
            "INSERT INTO radio_launch_bundle_items "
            "(radio_profile_id,instance_key,app_name,display_order,enabled,launch_at_startup,"
            "monitor_health,command_override,path_override,dependencies_json,readiness_json,updated_utc) "
            "VALUES (?,?,'JS8Spotter',55,0,0,0,'',?,?,?,?)",
            (radio_id, exact_key or f'external-js8spotter:{radio_id}:external-js8spotter', path,
             json.dumps(dependencies), json.dumps(readiness), _utc_now_iso()),
        )
    if record is not None:
        store.save_radio_software_identity_records(
            radio_id, records, expected_generation=store.radio_software_identity_generation(radio_id)
        )


def save_software_fields(store, expected_profile, baseline, proposed, families):
    """Atomic changed-field save for compact legacy forms; no implicit Use changes.

    A family's saved paths are evidence, not permission to enable that family.
    Read the current rows under the transaction and retain all unedited columns.
    """
    from freqinout.core.configuration_edit_session import ConfigurationConflict
    from freqinout.core.configuration_attention import VARAC_GUARD_FIELDS, varac_guard_configuration_issues
    from freqinout.core.multi_radio_store import _validate_software_application_claims_conn, _utc_now_iso
    families = tuple(families)
    if not families or any(not family_state_keys(family) for family in families):
        raise ValueError('Choose a supported software family before saving.')
    changed = {}
    for family in families:
        for key in family_state_keys(family):
            present, value = _read(proposed, key)
            base_present, base_value = _read(baseline, key)
            if present and (not base_present or value != base_value):
                changed[key] = value
    radio_id = int(expected_profile['id'])
    if proposed.get('_source_profile_id') and int(proposed['_source_profile_id']) != radio_id:
        raise ConfigurationConflict('This software draft belongs to a different radio. Select the radio again.')
    numeric = {'js8_port', 'js8_offset_hz', 'flrig_port', 'fldigi_port', 'varac_bbs_auto_archive_days'}
    for key in numeric & changed.keys():
        changed[key] = int(changed[key])
        if key.endswith('port') and not 1 <= changed[key] <= 65535:
            raise ValueError('Enter a port from 1 to 65535.')
    if any(key in changed for key in VARAC_GUARD_FIELDS):
        policy = {key: _read(proposed, key)[1] for key in VARAC_GUARD_FIELDS}
        issues = varac_guard_configuration_issues(policy)
        if issues:
            raise ValueError(' '.join(issues))
    def equivalent(a, b):
        return str(a if a is not None else '') == str(b if b is not None else '')
    def saved_value(profile, column):
        raw_key = f'saved_{column}'
        if column in {'js8_host', 'js8_port', 'flrig_port'} and raw_key in profile:
            return profile[raw_key]
        return profile.get(column)
    with store.configuration_save_transaction() as transaction:
        with store.connect() as conn:
            current = store.get_device_profile(radio_id)
            if current is None:
                raise ConfigurationConflict('This radio no longer exists.')
            columns = {row[1] for row in conn.execute('PRAGMA table_info(device_profiles)')}
            updates, app_updates = {}, {}
            links = {'js8call': 'js8_instance_id', 'fast_light': 'fast_light_config_id', 'varac': 'varac_node_id'}
            tables = {'js8call': 'js8_instances', 'fast_light': 'fast_light_configs', 'varac': 'varac_nodes'}
            canonical_families = {row[0] for row in conn.execute(
                'SELECT family_key FROM radio_software_identity_records WHERE radio_profile_id=?', (radio_id,)
            )}
            for key, value in changed.items():
                column = _PROFILE_COLUMNS.get(key, key)
                if key in _APP_COLUMNS and key != 'path_js8spotter':
                    owner = 'commstat' if key == 'path_commstat' else _APP_COLUMNS[key][0]
                    if owner in canonical_families:
                        raise ValueError('Use Edit configuration to update this saved application identity.')
                if column not in columns and key not in _APP_COLUMNS:
                    raise ValueError(f'{key} requires the application configuration editor; this form cannot save it.')
                if not equivalent(saved_value(current, column), saved_value(expected_profile, column)):
                    raise ConfigurationConflict(f'{key} changed after this editor opened; review both values.')
                if key == 'path_js8spotter' and (
                    '_external_spotter_launch_token' in expected_profile
                    and current.get('_external_spotter_launch_token')
                    != expected_profile['_external_spotter_launch_token']
                ):
                    raise ConfigurationConflict('External Spotter launch settings changed after this editor opened; review both values.')
                if key == 'path_js8spotter' and (
                    'external_js8spotter' in canonical_families or not current.get('js8_instance_id')
                ):
                    _save_external_spotter_launch(store, conn, current, str(value or '').strip())
                    continue
                if key == 'path_js8spotter':
                    peer_rows = conn.execute(
                        'SELECT id FROM device_profiles WHERE js8_instance_id=? '
                        'AND use_external_js8spotter IS NULL', (current['js8_instance_id'],)
                    ).fetchall()
                    for peer in peer_rows:
                        peer_profile = store.get_device_profile(int(peer[0]))
                        conn.execute(
                            'UPDATE device_profiles SET use_external_js8spotter=? WHERE id=?',
                            (int(bool(peer_profile.get('use_external_js8spotter'))), int(peer[0])),
                        )
                if key in _APP_COLUMNS:
                    family, app_column = _APP_COLUMNS[key]
                    instance_id = int(current.get(links[family]) or 0)
                    if not instance_id:
                        raise ValueError('Assign this application through Manage instances before editing its settings.')
                    if instance_id != int(expected_profile.get(links[family]) or 0):
                        raise ConfigurationConflict('The radio application assignment changed; reopen it to review.')
                    found = conn.execute(f'SELECT * FROM {tables[family]} WHERE id=?', (instance_id,)).fetchone()
                    if found is None:
                        raise ConfigurationConflict('The saved application no longer exists; reopen it to review.')
                    row = dict(found)
                    if not equivalent(row.get(app_column), saved_value(expected_profile, column)):
                        raise ConfigurationConflict(f'{key} application and radio records disagree; review Edit configuration.')
                    app_updates.setdefault(family, (row, {}))[1][app_column] = value
                if column in columns:
                    if isinstance(value, (dict, list)):
                        import json
                        value = json.dumps(value, sort_keys=True, separators=(',', ':'))
                    updates[column] = value
            if 'varac' in families and {'varac_bbs_dir', 'varac_bbs_archive_dir'} & updates.keys():
                if conn.execute('SELECT 1 FROM varac_cluster_members WHERE device_profile_id=? AND enabled=1', (radio_id,)).fetchone():
                    raise ValueError('Open Cluster settings to change shared BBS and archive folders.')
            for family, (row, fields) in app_updates.items():
                app = {**row, **fields}
                if ((family == 'js8call' and {'host', 'port'} & fields.keys())
                        or (family == 'fast_light' and {'flrig_host', 'flrig_port', 'fldigi_host', 'fldigi_port'} & fields.keys())):
                    _validate_software_application_claims_conn(conn, family, app)
                elif family == 'varac':
                    _validate_software_application_claims_conn(conn, family, {'id': app['id'], **{k: v for k, v in fields.items() if k in {'ini_path', 'incoming_path'}}})
                {'js8call': store.save_js8_instance, 'fast_light': store.save_fast_light_config,
                 'varac': store.save_varac_node}[family](app)
            if ('path_js8spotter' in changed and current.get('js8_instance_id')
                    and 'external_js8spotter' not in canonical_families):
                _save_external_spotter_launch(store, conn, current, str(changed['path_js8spotter'] or '').strip())
            if updates:
                updates['updated_utc'] = _utc_now_iso()
                conn.execute('UPDATE device_profiles SET ' + ', '.join(f'{key}=?' for key in updates) + ' WHERE id=?',
                             [*updates.values(), radio_id])
            result = store.get_device_profile(radio_id)
            for key, value in changed.items():
                if key not in _APP_COLUMNS:
                    continue
                column = _PROFILE_COLUMNS.get(key, key)
                if not equivalent(saved_value(result, column), value):
                    raise ValueError(f'Saved {key} did not match the reviewed value. No changes were saved.')
        transaction.complete()
    return result


def only_varac_guard_changes(baseline, proposed):
    from freqinout.core.configuration_attention import VARAC_GUARD_FIELDS
    changed = {key for key in family_state_keys('varac')
               if _read(proposed, key)[0] and _read(proposed, key) != _read(baseline, key)}
    return bool(changed) and changed.issubset(VARAC_GUARD_FIELDS)
