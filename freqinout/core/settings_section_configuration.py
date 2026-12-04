"""Explicit Settings owner writes. No whole-form collectors or native actions."""
from copy import deepcopy
import json

from freqinout.core.configuration_edit_session import ConfigurationConflict
from freqinout.core.condition_alerts import CONDITION_ALERT_RULES_SETTING_KEY
from freqinout.core.condition_sop_policy import AUTO_SOP_INVOCATION_SETTING_KEY

SECTION_KEYS = {
    'operator': {'operator_callsign','operator_name','operator_state','operator_grid6','wefax_station_override'},
    'preferences': {'ui_theme','ui_text_size','radio_apps_base_folder','freq_enforcement_mode','freq_prompt_interval',
        'fldigi_enforcement_mode','fldigi_prompt_interval','js8_enforcement_mode','js8_prompt_interval'},
    'auth': {'gpg_verify_flamp_k2s_enabled','hash_verify_flamp_k2s_enabled','js8_msg_auth_enabled',
        'gpg_executable_path','gpg_trusted_signers','gpg_compose_signing_key_fingerprint','trusted_file_hashes'},
    'logging': {'log_level'},
    'sop': {'sop_export_preamble','sop_export_postamble'},
    'conditions': {CONDITION_ALERT_RULES_SETTING_KEY, AUTO_SOP_INVOCATION_SETTING_KEY},
    'operating_groups': {'operating_groups'},
    'local_nets': {'local_net_profiles'},
    'custom_tools': {'custom_tool_items'},
    'legacy_js8': {'primary_js8_groups','js8_inbox_mark_retrieved_sync','js8spotter_import_db_path'},
    'legacy_fast_light':set(), 'legacy_varac':set(),
}


def _read(conn, key):
    row = conn.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
    if row is None:
        return {'present':False, 'value':None}
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        value = row[0]
    return {'present':True, 'value':value}


def save_settings_section(store, request):
    section, values, expected = request['section'], deepcopy(request['values']), request['base']
    if section == 'launch':
        from freqinout.core.launch_bundle_store import LaunchBundleStore
        if values or expected or request.get('expected_updated_utc') is None:
            raise ConfigurationConflict('The saved launch identity is unavailable. Reopen this radio before saving.')
        bundle = LaunchBundleStore(store.db_path).save_bundle(request['radio_id'], request['launch_enabled'], request['items'],
            expected_updated_utc=request['expected_updated_utc'])
        return {'section':section,'values':{},'radio_id':request['radio_id'],'updated_utc':bundle['updated_utc']}
    if section == 'mesh':
        from freqinout.core.mesh.settings import MeshConnectionConfig, mesh_connection_active_settings_payload
        allowed = set(mesh_connection_active_settings_payload(MeshConnectionConfig(), 'meshtastic'))
        allowed |= set(mesh_connection_active_settings_payload(MeshConnectionConfig(), 'meshcore'))
        allowed.add('mesh_connection_library')
    else:
        if section not in SECTION_KEYS:
            raise ValueError('This section has no registered Settings owner.')
        allowed = SECTION_KEYS[section]
    if (not values and not section.startswith('legacy_')) or set(values) - allowed or set(expected) != set(values):
        raise ValueError('This Save contains fields owned by a different Settings section.')
    encoded = {key:json.dumps(value, ensure_ascii=False, allow_nan=False) for key,value in values.items()}
    with store.configuration_save_transaction() as transaction:
        with store.connect() as conn:
            changed = [key for key in values if _read(conn,key) != expected[key]]
            if changed:
                raise ConfigurationConflict('Saved '+section+' configuration changed elsewhere. Your edits are preserved; review before retrying.')
            profile = None
            if section == 'mesh' and request.get('mesh_new'):
                from freqinout.core.mesh.settings import load_saved_mesh_connection_configs, mesh_connection_config_key
                current_mesh = {key:_read(conn,key)['value'] for key in allowed if _read(conn,key)['present']}
                if any(mesh_connection_config_key(config) == request.get('mesh_key') for config in load_saved_mesh_connection_configs(current_mesh)):
                    raise ConfigurationConflict('This mesh device is already saved. Select it from Saved devices to edit; your new-device draft is preserved.')
            if section.startswith('legacy_'):
                from freqinout.core.software_administration_persistence import save_software_fields
                profile = save_software_fields(store, request['profile'], request['software_base'], request['proposed'], (request['family'],))
            conn.executemany('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', encoded.items())
            if section == 'preferences':
                from freqinout.core.multi_radio_store import _load_kv_settings, mirror_legacy_settings_into_runtime_active_device
                mirror_legacy_settings_into_runtime_active_device(conn, _load_kv_settings(conn), keys_changed=set(values))
            transaction.complete()
    if section == 'operator':
        _publish_operator_grid(values)
    result = {'section':section, 'values':values,
        'changed_keys':[key for key,value in values.items() if not expected[key]['present'] or expected[key]['value'] != value]}
    if profile is not None:
        result['profile'] = profile
    return result


def _publish_operator_grid(values):
    """Preserve the existing own-station map projection, off the UI thread."""
    import sqlite3
    from datetime import datetime, timezone
    from freqinout.core.config_paths import get_config_dir
    from freqinout.core.checkins_db import ensure_operator_checkins_schema
    callsign = str(values.get('operator_callsign') or '').strip().upper()
    grid = str(values.get('operator_grid6') or '').strip().upper()
    if not callsign or len(grid) < 4:
        return
    try:
        path = get_config_dir() / 'config' / 'freqinout_nets.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path, timeout=5) as conn:
            ensure_operator_checkins_schema(conn)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("""INSERT INTO operator_checkins
                (callsign,name,state,grid,group1,group2,group3,group_role,first_seen_utc,last_seen_utc,last_net,last_role,checkin_count,groups_json,trusted)
                VALUES(?,?,?,?,'','','','',?,?,'','',0,NULL,0)
                ON CONFLICT(callsign) DO UPDATE SET name=excluded.name,state=excluded.state,grid=excluded.grid,last_seen_utc=excluded.last_seen_utc,
                trusted=COALESCE(operator_checkins.trusted,excluded.trusted)""",
                (callsign,str(values.get('operator_name') or '').strip(),str(values.get('operator_state') or '').strip().upper(),grid,now,now))
    except (OSError, sqlite3.Error):
        from freqinout.core.logger import log
        log.debug('Saved operator settings; map projection refresh is unavailable.')
