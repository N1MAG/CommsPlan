"""Raw Settings bindings plus explicit non-widget owners. No I/O or callbacks.

Attribute paths are stable bindings, never QObject addresses or child order.
Only changed bindings are retained. Hidden fields stay raw; model/cache owners
are captured separately so widget serialization is not the authority for them.
"""
from dataclasses import asdict, is_dataclass
from copy import deepcopy
from PySide6.QtCore import Qt, QSignalBlocker, QItemSelectionModel
from PySide6.QtWidgets import (QLineEdit, QPlainTextEdit, QTextEdit, QComboBox,
    QCheckBox, QSpinBox, QDoubleSpinBox, QTableWidget, QTableWidgetItem, QWidget, QHBoxLayout, QPushButton, QListWidget, QListWidgetItem)

OWNER_FIELDS = (
    '_legacy_software_bases', '_software_task_bases', '_radio_inline_drafts', '_radio_form_drafts', '_settings_section_drafts', '_settings_input_paths', '_settings_editor_dirty', '_settings_editor_bases',
    '_js8_msg_auth_selected_id', '_js8_expect_policy_selected_id', '_js8_expect_entry_selected_id', 'operating_groups', 'local_net_profiles', 'condition_alert_rules',
    '_settings_radio_focus_id', '_software_radio_drafts', '_software_dirty_families', '_software_radio_current_id',
    '_launch_radio_bundle_drafts', '_launch_radio_saved_versions', '_launch_radio_dirty_ids', '_launch_items_cache', '_custom_tool_items_cache',
    '_launch_table_radio_id', '_launch_visible_names', '_op_group_rows_by_group',
    '_local_net_editor_original_key',
    '_swr_protection_drafts', '_varac_bbs_vault_locations_cache',
    '_varac_bbs_sweeper_rules_cache', '_varac_bbs_vault_selected_location_id',
    '_varac_bbs_sweeper_selected_rule_id', '_varac_bbs_vault_auto_description',
    '_varac_bbs_vault_auto_source_dir', '_varac_bbs_vault_auto_flamp_relay_dir', '_op_group_editor_original_key',
    '_op_group_editor_baseline', '_op_group_editor_dirty', '_op_group_editor_editing',
    '_mesh_selected_connection_key', '_mesh_adding_new_connection',
    '_mesh_connection_name_auto', '_mesh_preserve_legacy_serial_baud', '_gpg_trusted_fingerprints',
    '_trusted_hash_entries',
)
TABLES = {'op_groups_table', 'local_net_table', 'condition_alert_rules_table',
          'launch_control_table', 'custom_tools_table', 'trusted_hash_table', 'gpg_keys_table',
          'varac_bbs_sweeper_rules_table'}
LISTS = {'op_group_list', 'local_net_group_list', 'varac_bbs_callsigns_list',
         'varac_bbs_vault_locations_list'}


def pack(value):
    if value is None or type(value) in (bool, int, float, str):
        return value
    if isinstance(value, dict):
        return {'map': [[pack(k), pack(v)] for k, v in value.items()]}
    if isinstance(value, (list, tuple, set)):
        items = [pack(x) for x in value]
        if isinstance(value, set):
            items.sort(key=repr)
        return {type(value).__name__: items}
    if is_dataclass(value) and type(value).__name__ == 'ConditionAlertRule':
        return {'condition_rule': pack(asdict(value))}
    raise ValueError(f'Cannot retain Settings value of type {type(value).__name__}; keep this editor open.')


def unpack(value):
    if not isinstance(value, dict):
        return value
    if len(value) != 1:
        raise ValueError('Invalid Settings draft value.')
    kind, items = next(iter(value.items()))
    if kind == 'map':
        return {unpack(k): unpack(v) for k, v in items}
    if kind in ('list', 'tuple', 'set'):
        return {'list': list, 'tuple': tuple, 'set': set}[kind](unpack(x) for x in items)
    if kind == 'condition_rule':
        from freqinout.core.condition_alerts import ConditionAlertRule
        return ConditionAlertRule(**unpack(items))
    raise ValueError('Unsupported Settings draft value.')


def bindings(tab):
    found = {}
    # These owners have their own per-radio raw/typed working copies. A generic
    # widget snapshot would duplicate state and confuse profile navigation with edits.
    excluded = set()
    for name in ('_radio_profile_timer_policy_controls', '_radio_profile_software_flag_checks'):
        excluded.update(id(widget) for widget in getattr(tab, name, {}).values())
    if hasattr(tab, '_radio_settings_drafts'):
        from freqinout.gui.radio_settings_draft import form_widgets, FORM_FIELDS
        for group in FORM_FIELDS:
            excluded.update(id(widget) for widget in form_widgets(tab, group).values())
    seen = set(excluded)
    def visit(path, value, depth=0):
        if depth > 3:
            return
        if isinstance(value, (QLineEdit, QPlainTextEdit, QTextEdit, QComboBox,
                              QCheckBox, QSpinBox, QDoubleSpinBox)):
            if id(value) in seen:
                return
            if isinstance(value, (QLineEdit, QPlainTextEdit, QTextEdit)) and value.isReadOnly():
                return
            seen.add(id(value))
            found[path] = value
        elif isinstance(value, dict):
            for key, child in value.items():
                if isinstance(key, (str, int)):
                    visit(path + '/' + str(key), child, depth + 1)
        elif isinstance(value, (tuple, list)):
            for idx, child in enumerate(value):
                visit(path + '/' + str(idx), child, depth + 1)
    for name, value in sorted(vars(tab).items()):
        if name == 'mesh_ble_results_combo':
            continue  # Discovery suggestions are not unfinished configuration.
        visit(name, value)
    access = getattr(tab, 'varac_guard_access_editor', None)
    if access is not None:
        visit('varac_guard_access_editor/manual_edit', access.manual_edit)
    return found


def control_value(widget):
    if isinstance(widget, QLineEdit):
        return {'kind': 'text', 'value': widget.text()}
    if isinstance(widget, (QTextEdit, QPlainTextEdit)):
        return {'kind': 'plain', 'value': widget.toPlainText()}
    if isinstance(widget, QComboBox):
        return {'kind': 'combo', 'text': widget.currentText(), 'data': pack(widget.currentData()),
                'options': [[widget.itemText(i), pack(widget.itemData(i))] for i in range(widget.count())]}
    if isinstance(widget, QCheckBox):
        return {'kind': 'check', 'value': widget.checkState().value}
    return {'kind': 'spin', 'value': widget.lineEdit().text()}


def snapshot(tab, *, control_paths=None, owner_fields=None, tables=None, lists=None):
    result = {'control:' + name: control_value(widget) for name, widget in bindings(tab).items() if control_paths is None or name in control_paths}
    access = getattr(tab, 'varac_guard_access_editor', None)
    if access is not None and control_paths is None:
        result['access:policy'] = pack(access._policy)
    for name in OWNER_FIELDS if owner_fields is None else owner_fields:
        if hasattr(tab, name):
            result['owner:' + name] = pack(getattr(tab, name))
    for name in LISTS if lists is None else lists:
        view = getattr(tab, name, None)
        if isinstance(view, QListWidget):
            result['list:' + name] = [{
                'text': view.item(i).text(), 'data': pack(view.item(i).data(Qt.UserRole)),
                'check': view.item(i).checkState().value, 'flags': view.item(i).flags().value,
                'selected': view.item(i).isSelected(), 'current': view.currentRow() == i} for i in range(view.count())]
    for name in TABLES if tables is None else tables:
        table = getattr(tab, name, None)
        if not isinstance(table, QTableWidget):
            continue
        rows = []
        for row in range(table.rowCount()):
            cells = []
            for col in range(table.columnCount()):
                item = table.item(row, col)
                host = table.cellWidget(row, col)
                checks = host.findChildren(QCheckBox) if host is not None else []
                check = host if isinstance(host, QCheckBox) else (checks[0] if checks else None)
                # Launch status is an operational projection, never draft input.
                cells.append({
                    'item': None if item is None or (name == 'launch_control_table' and col == 4) else {
                        'text': item.text(), 'data': pack(item.data(Qt.UserRole)),
                        'extra': pack(item.data(Qt.UserRole + 1)),
                        'check': item.checkState().value, 'flags': item.flags().value},
                    'widget_check': None if check is None else check.checkState().value})
            rows.append(cells)
        result['table:' + name] = rows
    return result


def _comparable(value):
    if isinstance(value, dict) and value.get('kind') == 'combo':
        return {key: value[key] for key in ('kind', 'text', 'data')}
    return value


def changes_from(base, current):
    return {key: {'base': deepcopy(base.get(key)), 'value': deepcopy(value)}
            for key, value in current.items() if _comparable(base.get(key)) != _comparable(value)}


def restore(tab, changes, baseline):
    """Validate every binding/base first; changed saved values require review.

    Blocking all bound signals, including model signals, prevents connect,
    discovery, native writes or implicit apply handlers during hydration.
    """
    controls = bindings(tab)
    operations, conflicts = [], []
    for key, change in changes.items():
        if not isinstance(change, dict) or set(change) != {'base', 'value'}:
            raise ValueError('Invalid Settings draft binding.')
        if key not in baseline or _comparable(baseline[key]) not in (_comparable(change['base']), _comparable(change['value'])):
            conflicts.append(key)
            continue
        kind, name = key.split(':', 1)
        value = change['value']
        if kind == 'access' and name == 'policy' and hasattr(tab, 'varac_guard_access_editor'):
            operations.append(('access', tab.varac_guard_access_editor, unpack(value)))
        elif kind == 'owner' and name in OWNER_FIELDS:
            decoded = unpack(value)
            expected = unpack(baseline[key])
            if expected is not None and type(decoded) is not type(expected):
                raise ValueError('Incompatible retained Settings owner: ' + name)
            if name == '_radio_form_drafts':
                from freqinout.gui.radio_settings_draft import validate_form_drafts
                validate_form_drafts(tab, decoded)
                if decoded:
                    owner = next(iter(decoded.values()))['radio_id']
                    explicit = changes.get('owner:_settings_radio_focus_id')
                    if explicit is not None and unpack(explicit['value']) != owner:
                        raise ValueError('Retained radio selector and form owner disagree.')
                    selected_control = changes.get('control:settings_radio_context_combo')
                    if selected_control is not None and unpack(selected_control['value'].get('data')) != owner:
                        raise ValueError('Retained radio selector and form owner disagree.')
                    selector = getattr(tab, 'settings_radio_context_combo', None)
                    if selector is None or selector.findData(owner) < 0:
                        raise ValueError('The retained radio is unavailable in the selector.')
                    operations.append(('owner', '_settings_radio_focus_id', owner))
                    operations.append(('control', selector, {'kind':'combo', 'data':pack(owner),
                        'text':selector.itemText(selector.findData(owner)), 'options':[]}))
            if name == '_radio_inline_drafts':
                from freqinout.gui.radio_settings_draft import validate_radio_inline_drafts
                validate_radio_inline_drafts(decoded, tab)
            operations.append(('owner', name, decoded))
        elif kind == 'control' and name in controls:
            widget = controls[name]
            expected_kind = control_value(widget)['kind']
            if not isinstance(value, dict) or value.get('kind') != expected_kind:
                raise ValueError('Incompatible Settings draft control: ' + name)
            if expected_kind in ('text', 'plain', 'spin') and not isinstance(value.get('value'), str):
                raise ValueError('Invalid Settings text: ' + name)
            if expected_kind == 'check' and (type(value.get('value')) is not int or value['value'] not in (0, 1, 2)):
                raise ValueError('Invalid Settings check state: ' + name)
            if expected_kind == 'combo':
                if not isinstance(value.get('text'), str):
                    raise ValueError('Invalid Settings choice: ' + name)
                unpack(value['data'])
            if expected_kind == 'combo':
                options = value.get('options', [])
                if not isinstance(options, list) or len(options) > 20000:
                    raise ValueError('Invalid Settings choices.')
                for label, data in options:
                    if not isinstance(label, str):
                        raise ValueError('Invalid Settings choice label.')
                    unpack(data)
            if value['kind'] == 'combo' and not widget.isEditable():
                data = unpack(value['data'])
                index = widget.findData(data) if data is not None else widget.findText(value['text'])
                if index < 0 and not any((unpack(v) == data if data is not None else t == value['text']) for t, v in value.get('options', [])):
                    conflicts.append(key)
                    continue
            operations.append(('control', widget, value))
        elif kind == 'list' and name in LISTS:
            view = getattr(tab, name)
            if not isinstance(value, list) or len(value) > 20000:
                raise ValueError('Invalid Settings list.')
            for item in value:
                if (not isinstance(item.get('text'), str) or type(item.get('flags')) is not int
                        or not 0 <= item['flags'] <= 511 or item.get('check') not in (0, 1, 2)
                        or type(item.get('selected')) is not bool
                        or type(item.get('current', False)) is not bool):
                    raise ValueError('Invalid Settings list item.')
                unpack(item['data'])
            operations.append(('list', view, value))
        elif kind == 'table' and name in TABLES:
            table = getattr(tab, name)
            if not isinstance(value, list) or len(value) > 20000:
                raise ValueError('Invalid Settings table.')
            for row in value:
                if not isinstance(row, list) or len(row) != table.columnCount():
                    raise ValueError('Settings table columns changed. The draft is preserved.')
                for cell in row:
                    if not isinstance(cell, dict) or set(cell) != {'item', 'widget_check'}:
                        raise ValueError('Invalid Settings table cell.')
                    state = cell['widget_check']
                    if state is not None and (type(state) is not int or state not in (0, 1, 2)):
                        raise ValueError('Invalid Settings table checkbox.')
                    item = cell['item']
                    if item is not None:
                        if (not isinstance(item, dict) or not isinstance(item.get('text'), str)
                                or type(item.get('check')) is not int or item['check'] not in (0, 1, 2)
                                or type(item.get('flags')) is not int or not 0 <= item['flags'] <= 511):
                            raise ValueError('Invalid Settings table item.')
                        unpack(item['data']); unpack(item['extra'])
            operations.append(('table', table, value))
        else:
            conflicts.append(key)
    if conflicts:
        raise ValueError('Saved Settings changed or fields are unavailable: ' + ', '.join(conflicts[:8])
                         + '. The retained draft is preserved; no values were restored.')
    objects = list(controls.values())
    for name in TABLES:
        table = getattr(tab, name, None)
        if isinstance(table, QTableWidget):
            objects.extend((table, table.model()))
    for name in LISTS:
        view = getattr(tab, name, None)
        if isinstance(view, QListWidget):
            objects.extend((view, view.model(), view.selectionModel()))
    blockers = [QSignalBlocker(obj) for obj in objects]
    try:
        for kind, target, value in operations:
            if kind == 'access':
                target._policy = value
            elif kind == 'owner':
                setattr(tab, target, value)
            elif kind == 'list':
                target.clear()
                current_item = None
                for spec in value:
                    item = QListWidgetItem(spec['text'])
                    item.setData(Qt.UserRole, unpack(spec['data']))
                    item.setFlags(Qt.ItemFlags(spec['flags']))
                    item.setCheckState(Qt.CheckState(spec['check']))
                    target.addItem(item)
                    item.setSelected(spec['selected'])
                    if spec.get('current') or (current_item is None and spec['selected']):
                        current_item = item
                if current_item is not None:
                    target.setCurrentItem(current_item, QItemSelectionModel.NoUpdate)
            elif kind == 'table':
                name = next(name for name in TABLES if getattr(tab, name, None) is target)
                sorting = target.isSortingEnabled()
                target.setSortingEnabled(False)
                target.clearContents()
                target.setRowCount(len(value))
                for row, cells in enumerate(value):
                    for col, cell in enumerate(cells):
                        spec = cell['item']
                        item = None
                        if spec is not None:
                            item = QTableWidgetItem(spec['text'])
                            item.setData(Qt.UserRole, unpack(spec['data']))
                            item.setData(Qt.UserRole + 1, unpack(spec['extra']))
                            item.setFlags(Qt.ItemFlags(spec['flags']))
                            item.setCheckState(Qt.CheckState(spec['check']))
                            target.setItem(row, col, item)
                        if cell['widget_check'] is not None:
                            from freqinout.gui.theme import ThemedCheckBox
                            check = ThemedCheckBox()
                            check.setCheckState(Qt.CheckState(cell['widget_check']))
                            host = QWidget(target)
                            layout = QHBoxLayout(host)
                            layout.setContentsMargins(4, 0, 4, 0)
                            layout.setAlignment(Qt.AlignCenter)
                            layout.addWidget(check)
                            target.setCellWidget(row, col, host)
                            if name == 'op_groups_table' and col == 9:
                                check.stateChanged.connect(lambda state, r=row: tab._on_operating_group_condition_toggled(r, state))
                            elif name == 'op_groups_table' and col == 0:
                                check.stateChanged.connect(tab._update_op_group_action_buttons)
                            elif name == 'local_net_table' and col == 0:
                                check.stateChanged.connect(tab._update_local_net_action_buttons)
                            elif item is not None:
                                check.toggled.connect(lambda checked, item=item: item.setCheckState(Qt.Checked if checked else Qt.Unchecked))
                    if name == 'launch_control_table':
                        launch_name = target.item(row, 0).text() if target.item(row, 0) else ''
                        button = QPushButton('Start', target)
                        button.clicked.connect(lambda _checked=False, app_name=launch_name: tab._start_launch_control_item(app_name))
                        target.setCellWidget(row, 3, button)
                target.setSortingEnabled(sorting)
            elif value['kind'] == 'combo':
                data = unpack(value['data'])
                for text, packed in value.get('options', []):
                    option = unpack(packed)
                    found = target.findData(option) if option is not None else target.findText(text)
                    if found < 0:
                        target.addItem(text, option)
                index = target.findData(data) if data is not None else target.findText(value['text'])
                if index >= 0:
                    target.setCurrentIndex(index)
                if target.isEditable():
                    target.setEditText(value['text'])
            elif value['kind'] == 'check':
                target.setCheckState(Qt.CheckState(value['value']))
            elif value['kind'] == 'text':
                target.setText(value['value'])
            elif value['kind'] == 'plain':
                target.setPlainText(value['value'])
            else:
                target.lineEdit().setText(value['value'])
        # Reconcile dependent controls using cache-only presentation helpers.
        # Suppress the ordinary default/coercion behavior during raw recovery.
        if hasattr(tab, '_refresh_mesh_connection_visibility'):
            tab._refresh_mesh_connection_visibility(preserve_raw=True)
        if hasattr(tab, '_update_enforcement_visibility'):
            tab._update_enforcement_visibility(preserve_raw=True)
        for method in ('_refresh_varac_bbs_vault_actions', '_refresh_varac_bbs_sweeper_rule_editor_actions'):
            if hasattr(tab, method):
                getattr(tab, method)()
        if hasattr(tab, 'swr_threshold_spin'):
            tab.swr_threshold_spin.setEnabled(bool(tab.swr_enabled_chk.isChecked()))
        if hasattr(tab, '_radio_settings_drafts'):
            tab._radio_settings_drafts.project()
        if hasattr(tab, '_set_operating_group_editing'):
            tab._set_operating_group_editing(bool(getattr(tab, '_op_group_editor_editing', False)))
    finally:
        del blockers
