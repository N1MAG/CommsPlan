"""Detached field collectors for explicitly scoped Settings saves.

No collector publishes settings or invokes another section's validation. The
returned control paths and owner/table names identify only the captured inputs;
the caller is responsible for revision-fenced persistence and acknowledgment.
"""
from copy import deepcopy

from freqinout.core.condition_alerts import CONDITION_ALERT_RULES_SETTING_KEY, condition_alert_rules_to_settings
from freqinout.core.condition_sop_policy import AUTO_SOP_INVOCATION_SETTING_KEY
from freqinout.core.gpg_tools import normalize_fingerprint
from freqinout.core.hash_tools import normalize_hash_algorithm, normalize_hash_hex, normalize_trusted_hash_entries
from freqinout.gui.theme import normalize_ui_text_size


SECTION_ATTRIBUTES = {
    'operator': 'operator_information_section_group',
    'preferences': 'preferences_section_group',
    'auth': 'message_auth_section_group',
    'logging': 'logging_section_group',
    'sop': 'sop_export_section_group',
    'conditions': 'condition_alert_section_group',
    'operating_groups': 'op_groups_section_group',
    'local_nets': 'local_net_section_group',
    'custom_tools': 'custom_tools_section_group',
}


def _result(values, *, controls=(), owners=(), tables=()):
    return {'values': deepcopy(values), 'controls': set(controls),
            'owners': set(owners), 'tables': set(tables)}


def _text(tab, name):
    return getattr(tab, name).text().strip()


def _table_snapshot(tab, method, owner):
    # These legacy serializers replace their in-memory owner as a side effect.
    # Restore the exact original reference even if validation raises.
    original = getattr(tab, owner)
    try:
        return deepcopy(getattr(tab, method)())
    finally:
        setattr(tab, owner, original)


def collect_section(tab, section: str) -> dict:
    """Capture one section's values without persisting or applying them."""
    if section == 'operator':
        names = ('callsign_edit', 'name_edit', 'state_edit', 'grid6_edit', 'wefax_station_combo')
        return _result({
            'operator_callsign': _text(tab, 'callsign_edit'),
            'operator_name': _text(tab, 'name_edit'),
            'operator_state': _text(tab, 'state_edit'),
            'operator_grid6': _text(tab, 'grid6_edit').upper(),
            'wefax_station_override': str(tab.wefax_station_combo.currentData() or '').strip().upper(),
        }, controls=names)
    if section == 'preferences':
        values = {
            'ui_theme': tab.theme_combo.currentText().strip().lower(),
            'ui_text_size': normalize_ui_text_size(tab.text_size_combo.currentText()),
            'radio_apps_base_folder': _text(tab, 'radio_apps_base_folder_edit'),
        }
        controls = {'theme_combo', 'text_size_combo', 'radio_apps_base_folder_edit'}
        for label, prefix, mode_name, prompt_name in (
            ('Frequency', 'freq', 'freq_enforce_combo', 'freq_prompt_combo'),
            ('FLDigi', 'fldigi', 'fldigi_enforce_combo', 'fldigi_prompt_combo'),
            ('JS8', 'js8', 'js8_enforce_combo', 'js8_prompt_combo'),
        ):
            mode = getattr(tab, mode_name).currentText().strip()
            prompt = getattr(tab, prompt_name).currentText().strip()
            if mode == 'Prompt' and prompt == 'Select Interval':
                raise ValueError(f'Select a {label} prompt interval before saving Preferences.')
            values[prefix + '_enforcement_mode'] = mode
            values[prefix + '_prompt_interval'] = prompt
            controls.update((mode_name, prompt_name))
        return _result(values, controls=controls)
    if section == 'auth':
        hashes = [{
            'enabled': bool(row.get('enabled', True)),
            'algorithm': normalize_hash_algorithm(str(row.get('algorithm', '') or '')),
            'hash': normalize_hash_hex(str(row.get('hash', '') or '')),
            'label': str(row.get('label', '') or '').strip(),
        } for row in normalize_trusted_hash_entries(tab._trusted_hash_entries)]
        return _result({
            'gpg_verify_flamp_k2s_enabled': bool(tab.gpg_verify_enabled_chk.isChecked()),
            'hash_verify_flamp_k2s_enabled': bool(tab.hash_verify_enabled_chk.isChecked()),
            'js8_msg_auth_enabled': bool(tab.js8_msg_auth_enabled_chk.isChecked()),
            'gpg_executable_path': _text(tab, 'gpg_path_edit'),
            'gpg_trusted_signers': sorted(fp for fp in tab._gpg_trusted_fingerprints if normalize_fingerprint(fp)),
            'gpg_compose_signing_key_fingerprint': normalize_fingerprint(str(tab.gpg_signing_key_combo.currentData() or '')),
            'trusted_file_hashes': hashes,
        }, controls=('gpg_verify_enabled_chk', 'hash_verify_enabled_chk', 'js8_msg_auth_enabled_chk',
                     'gpg_path_edit', 'gpg_signing_key_combo'),
           owners=('_gpg_trusted_fingerprints', '_trusted_hash_entries'),
           tables=('gpg_keys_table', 'trusted_hash_table'))
    if section == 'logging':
        return _result({'log_level': tab.log_level_combo.currentText().strip().upper()}, controls=('log_level_combo',))
    if section == 'sop':
        return _result({'sop_export_preamble': tab.sop_export_preamble_edit.toPlainText(),
                        'sop_export_postamble': tab.sop_export_postamble_edit.toPlainText()},
                       controls=('sop_export_preamble_edit', 'sop_export_postamble_edit'))
    if section == 'conditions':
        table = getattr(tab, 'condition_alert_rules_table', None)
        if table is not None:
            for row in range(table.rowCount()):
                item = table.item(row, 10)
                level = item.text().strip() if item is not None else ''
                if level and level not in {'1', '2', '3', '4', '5'}:
                    raise ValueError(f'Choose a Condition Alert level from 1 to 5 in row {row + 1}.')
                name_item, pattern_item = table.item(row, 1), table.item(row, 9)
                if not ((name_item and name_item.text().strip()) or
                        (pattern_item and pattern_item.text().strip())):
                    raise ValueError(f'Add a name or match pattern to Condition Alert row {row + 1}, or delete the row.')
        rules = _table_snapshot(tab, '_table_to_condition_alert_rules', 'condition_alert_rules')
        return _result({CONDITION_ALERT_RULES_SETTING_KEY: condition_alert_rules_to_settings(rules),
                        AUTO_SOP_INVOCATION_SETTING_KEY: bool(tab.condition_alert_auto_sop_chk.isChecked())},
                       controls=('condition_alert_auto_sop_chk',), owners=('condition_alert_rules',),
                       tables=('condition_alert_rules_table',))
    if section == 'operating_groups':
        if getattr(tab, '_op_group_editor_dirty', False):
            raise ValueError('Save or cancel the open Operating Group editor before saving its groups.')
        return _result({'operating_groups': deepcopy(tab._table_to_operating_groups())},
                       owners=('operating_groups',), tables=('op_groups_table',))
    if section == 'local_nets':
        controller = getattr(tab, '_workspace_drafts', None)
        if controller is not None:
            baseline = controller.raw_editor_baselines.get('local_net')
            if baseline is not None and controller._raw_editor_values('local_net') != baseline:
                raise ValueError('Save or cancel the open Local Comms Group editor before saving its groups.')
        rows = _table_snapshot(tab, '_table_to_local_net_profiles', 'local_net_profiles')
        return _result({'local_net_profiles': rows}, owners=('local_net_profiles',), tables=('local_net_table',))
    if section == 'custom_tools':
        return _result({'custom_tool_items': deepcopy(tab._custom_tool_items_cache)},
                       owners=('_custom_tool_items_cache',), tables=('custom_tools_table',))
    raise ValueError('This Settings section does not have a scoped Save.')
