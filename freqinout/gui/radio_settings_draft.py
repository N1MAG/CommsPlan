"""Cache-only radio quick edits; explicit Save uses the existing typed adapter."""
from copy import deepcopy
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QMessageBox
from freqinout.core.inline_radio_configuration import METADATA_FIELDS, USE_FIELDS, CONTROL_FIELDS
from freqinout.gui.operator_configuration_job import OperatorConfigurationJob

BASE_FIELDS = METADATA_FIELDS | USE_FIELDS | CONTROL_FIELDS | {
    'id', 'runtime_active', 'runtime_primary', 'js8_instance_id', 'fast_light_config_id', 'varac_node_id',
    'saved_flrig_host', 'saved_flrig_port', 'saved_js8_host', 'saved_js8_port'}


class RadioSettingsDraftController(QObject):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.job = None
        self.requested = None
        self.generation = 0
        self.form_bases = {}
        self.form_connections = set()

    def stage(self, profile, values, *, scope):
        radio_id = int(profile['id'])
        cache = self.tab._radio_inline_drafts
        draft = cache.setdefault(radio_id, {'base': {key: deepcopy(value) for key, value in profile.items() if key in BASE_FIELDS},
                                            'scopes': {}, 'generation': 0})
        allowed = {'metadata': METADATA_FIELDS, 'use': USE_FIELDS}[scope]
        changed = draft['scopes'].setdefault(scope, {})
        for key, value in values.items():
            if key == 'id':
                continue
            if key not in allowed:
                raise ValueError('This radio field belongs to a different editor.')
            in_flight = bool(self.job is not None and self.requested
                and int(self.requested['base']['id']) == radio_id)
            if draft['base'].get(key) == value and not in_flight:
                changed.pop(key, None)
            else:
                changed[key] = deepcopy(value)
        self.generation = max(self.generation, draft['generation']) + 1
        draft['generation'] = self.generation
        if not any(draft['scopes'].values()):
            cache.pop(radio_id, None)
        self.tab._set_save_button_state("info")
        self.tab._publish_settings_action_feedback(status='in_progress',
            summary=f'Unsaved radio changes · {profile.get("name") or radio_id}. Choose Save radio changes to apply.')
        self.refresh_buttons()

    def overlay(self, profile):
        if not isinstance(profile, dict):
            return profile
        draft = self.tab._radio_inline_drafts.get(int(profile.get('id') or 0), {})
        values = {key: value for fields in draft.get('scopes', {}).values() for key, value in fields.items()}
        return {**profile, **deepcopy(values)}

    def refresh_buttons(self):
        profile = self.tab._selected_settings_radio_profile() or {}
        pending = int(profile.get('id') or 0) in self.tab._radio_inline_drafts
        for name in ('save_radio_identity_btn', 'save_radio_control_btn', 'save_radio_advanced_btn'):
            button = getattr(self.tab, name, None)
            if button is not None:
                button.setEnabled(bool(profile) and self.job is None)
        for button in getattr(self.tab, '_radio_inline_discard_buttons', ()):
            button.setEnabled((pending or bool(self.tab._radio_form_drafts)) and self.job is None)
        for button in getattr(self.tab, '_radio_inline_save_buttons', ()):
            button.setEnabled(pending and self.job is None)
            button.setText('Saving radio changes…' if self.job is not None else 'Save radio changes')

    def wire_forms(self):
        from PySide6.QtWidgets import QLineEdit, QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox
        for group in FORM_FIELDS:
            for widget in form_widgets(self.tab, group).values():
                if id(widget) in self.form_connections:
                    continue
                self.form_connections.add(id(widget))
                if isinstance(widget, QLineEdit):
                    signal = widget.textChanged
                elif isinstance(widget, QComboBox):
                    signal = widget.currentIndexChanged
                elif isinstance(widget, QCheckBox):
                    signal = widget.stateChanged
                elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                    signal = widget.lineEdit().textChanged
                else:
                    signal = widget.textChanged
                signal.connect(lambda *_args, group=group: self.form_changed(group))

    def form_values(self, group):
        from freqinout.gui.settings_workspace_state import control_value
        return {name: control_value(widget) for name, widget in form_widgets(self.tab, group).items()}

    def form_loaded(self, group, profile):
        if group not in self.tab._radio_form_drafts or self.tab._loading_settings:
            self.form_bases[group] = {'values': self.form_values(group),
                'profile': {key:deepcopy(value) for key,value in (profile or {}).items() if key in BASE_FIELDS}}

    def keep_form(self, group):
        return group in self.tab._radio_form_drafts

    def form_changed(self, group):
        if self.tab._loading_settings or getattr(self.tab, '_refreshing_radio_profile_inline_controls', False):
            return
        baseline = self.form_bases.get(group)
        if not baseline or not baseline['profile'].get('id'):
            return
        values = self.form_values(group)
        existing = self.tab._radio_form_drafts.get(group)
        if values == baseline['values'] and not existing:
            return
        if values == baseline['values'] and existing:
            profile = self.tab._device_profile_by_id(existing['radio_id']) or {}
            if all(profile.get(key) == existing['base'].get(key) for key in FORM_FIELDS[group]):
                self.tab._radio_form_drafts.pop(group, None)
                self.refresh_buttons()
                return
        self.tab._radio_form_drafts[group] = {'radio_id':(existing or {}).get('radio_id', baseline['profile']['id']),
            'base':deepcopy((existing or {}).get('base', baseline['profile'])), 'values':values}
        self.tab._publish_settings_action_feedback(status='in_progress',
            summary='Unsaved radio '+group+' form. Use its Save action to apply; closing retains the draft.')
        self.refresh_buttons()

    def form_source(self, group, profile):
        draft = self.tab._radio_form_drafts.get(group)
        if draft and draft['radio_id'] != profile['id']:
            self.tab._publish_settings_action_feedback(status='blocked',
                summary='The radio owner changed. Current form values were preserved; review this radio before saving.')
            return None
        return deepcopy(draft['base']) if draft else profile

    def ack_form(self, group, profile):
        self.tab._radio_form_drafts.pop(group, None)
        if not isinstance(profile, dict):
            return
        published = FORM_FIELDS[group] | {'runtime_active', 'runtime_primary'}
        for draft in self.tab._radio_form_drafts.values():
            if draft['radio_id'] == profile['id']:
                for key in published:
                    if key in profile:
                        draft['base'][key] = deepcopy(profile[key])
        self._render_form(group, profile)
        self.tab._workspace_drafts.radio_saved(int(profile['id']))
        self.refresh_buttons()

    def _render_form(self, group, profile):
        getattr(self.tab, '_refresh_radio_profile_'+group+'_inline_controls')(profile)

    def project(self):
        from PySide6.QtCore import Qt, QSignalBlocker
        from freqinout.gui.settings_workspace_state import unpack
        profile = self.tab._selected_settings_radio_profile()
        self.tab._refresh_radio_profile_timer_policy_controls(profile)
        # This projection deliberately avoids the manifest-reading software renderer.
        view = self.overlay(profile) or {}
        checks = self.tab._radio_profile_software_flag_checks
        blockers = [QSignalBlocker(widget) for widget in checks.values()]
        try:
            for key, widget in checks.items():
                widget.setChecked(bool(view.get(self.tab._radio_profile_software_flag_field(key), False)))
        finally:
            del blockers
        for group in FORM_FIELDS:
            self._render_form(group, profile)
            draft = self.tab._radio_form_drafts.get(group)
            if not draft:
                continue
            controls = form_widgets(self.tab, group)
            blockers = [QSignalBlocker(widget) for widget in controls.values()]
            try:
                for name, value in draft['values'].items():
                    widget = controls[name]
                    kind = value['kind']
                    if kind == 'text': widget.setText(value['value'])
                    elif kind == 'plain': widget.setPlainText(value['value'])
                    elif kind == 'spin': widget.lineEdit().setText(value['value'])
                    elif kind == 'check': widget.setCheckState(Qt.CheckState(value['value']))
                    else:
                        for text, data in value.get('options', []):
                            data = unpack(data)
                            if widget.findData(data) < 0 and widget.findText(text) < 0:
                                widget.addItem(text, data)
                        data = unpack(value['data'])
                        index = widget.findData(data) if data is not None else widget.findText(value['text'])
                        if index >= 0: widget.setCurrentIndex(index)
                        if widget.isEditable(): widget.setEditText(value['text'])
            finally:
                del blockers
        self.refresh_buttons()

    def discard(self):
        if self.job is not None:
            return
        profile = self.tab._selected_settings_radio_profile() or {}
        radio_id = int(profile.get('id') or 0)
        if radio_id not in self.tab._radio_inline_drafts and not self.tab._radio_form_drafts:
            return
        if QMessageBox.question(self.tab, 'Discard radio changes?',
                f'Discard unsaved changes for {profile.get("name") or radio_id}? Saved configuration and other Settings edits are unchanged.',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.tab._radio_inline_drafts.pop(radio_id, None)
        self.tab._radio_form_drafts.clear()
        self.project()
        self.tab._refresh_radio_profile_timer_policy_controls(profile)
        self.tab._refresh_radio_profile_software_flag_controls(profile)
        self.tab._workspace_drafts.radio_saved(radio_id)
        self.tab._publish_settings_action_feedback(status='in_progress', summary='Unsaved changes for this radio discarded.')
        self.refresh_buttons()

    def save(self):
        if self.job is not None:
            return
        profile = self.tab._selected_settings_radio_profile() or {}
        radio_id = int(profile.get('id') or 0)
        draft = self.tab._radio_inline_drafts.get(radio_id)
        if not draft:
            return
        self.requested = deepcopy(draft)
        job = OperatorConfigurationJob(self.tab.multi_radio_store.db_path,
            {'radio_id':radio_id, **self.requested}, action='inline_radio_save')
        self.job = job
        if set(self.requested['scopes'].get('metadata', {})).intersection(
                {'fldigi_rx_clear_hours', 'fldigi_rx_clear_before_net', 'fldigi_rx_clear_lead_minutes'}):
            self.tab.rx_clear_policy_saving.emit(radio_id, True)
        job.result_ready.connect(self._saved)
        self.refresh_buttons()
        job.start()

    def _saved(self, response):
        if self.job is None or response.get('job_token') != self.job.token:
            return
        self.job = None
        if getattr(self.tab, '_operator_station_shutdown', False):
            return
        rx_keys = ('fldigi_rx_clear_hours', 'fldigi_rx_clear_before_net', 'fldigi_rx_clear_lead_minutes')
        rx_changed = bool(set(self.requested['scopes'].get('metadata', {})).intersection(rx_keys))
        radio_id = int(self.requested['base']['id'])
        if response.get('error'):
            if rx_changed:
                self.tab.rx_clear_policy_saving.emit(radio_id, False)
                self.tab.set_fldigi_rx_clear_status(radio_id, 'RX changes remain unsaved: '+response['error'])
            self.tab._publish_settings_action_feedback(status='failed', summary='Radio changes were not saved. '+response['error'])
            self.refresh_buttons()
            return
        profile = response['profile']
        radio_id = int(profile['id'])
        current = self.tab._radio_inline_drafts.get(radio_id)
        if current and current['generation'] == self.requested['generation']:
            self.tab._radio_inline_drafts.pop(radio_id, None)
        elif current:
            # A later keystroke/selection remains a draft over the newly saved base.
            current['base'] = {key: deepcopy(value) for key, value in profile.items() if key in BASE_FIELDS}
            for fields in current['scopes'].values():
                for key in tuple(fields):
                    if fields[key] == profile.get(key):
                        fields.pop(key)
            if not any(current['scopes'].values()):
                self.tab._radio_inline_drafts.pop(radio_id, None)
        self.tab._replace_cached_device_profile(profile)
        selected = self.tab._selected_settings_radio_profile() or {}
        if int(selected.get('id') or 0) == radio_id:
            self.tab._refresh_radio_profile_timer_policy_controls(profile)
            self.tab._refresh_radio_profile_software_flag_controls(profile)
        non_rx = set(self.requested['scopes'].get('metadata', {})) - set(rx_keys)
        if non_rx or self.requested['scopes'].get('use'):
            self.tab._emit_device_profiles_changed()
        if rx_changed:
            self.tab.rx_clear_policy_applied.emit(radio_id, {key: profile[key] for key in rx_keys})
            self.tab.rx_clear_policy_saving.emit(radio_id, False)
        published = {key for fields in self.requested['scopes'].values() for key in fields}
        for draft in self.tab._radio_form_drafts.values():
            if draft['radio_id'] == radio_id:
                for key in published:
                    if key in profile:
                        draft['base'][key] = deepcopy(profile[key])
        self.tab._workspace_drafts.radio_saved(radio_id)
        remaining = radio_id in self.tab._radio_inline_drafts
        summary = f'Saved radio changes · {profile.get("name") or radio_id}.'
        if remaining:
            summary += ' Newer edits remain unsaved.'
        self.tab._publish_settings_action_feedback(status='in_progress' if remaining else 'success', summary=summary)
        self.refresh_buttons()


def validate_radio_inline_drafts(values, tab=None):
    if not isinstance(values, dict):
        raise ValueError('Invalid retained radio changes.')
    for radio_id, draft in values.items():
        if (type(radio_id) is not int or radio_id <= 0 or not isinstance(draft, dict)
                or type(draft.get('generation')) is not int or draft['generation'] < 0
                or not isinstance(draft.get('base'), dict) or draft['base'].get('id') != radio_id
                or not isinstance(draft.get('scopes'), dict)
                or set(draft['scopes']) - {'metadata', 'use'}):
            raise ValueError('Invalid retained radio owner or revision.')
        if tab is not None:
            from freqinout.core.inline_radio_configuration import _equivalent, _field, APPLICATION_LINK_FIELDS
            profile = next((row for row in tab.device_profiles if row.get('id') == radio_id), None)
            if profile is None:
                raise ValueError('The retained radio quick-change owner was removed. Its draft is preserved.')
            watch = {key for fields in draft['scopes'].values() for key in fields}
            watch |= {'device_class', 'runtime_active', 'runtime_primary'}
            if draft['scopes'].get('use'):
                watch.add('control_backend')
                for link, fields in APPLICATION_LINK_FIELDS.items():
                    if fields.intersection(draft['scopes']['use']):
                        watch.add(link)
            changed = [key for key in watch if not _equivalent(_field(profile, key), _field(draft['base'], key))]
            if changed:
                raise ValueError('Saved radio quick-change fields require review: '+', '.join(sorted(changed)))
        for scope, fields in draft['scopes'].items():
            allowed = {'metadata': METADATA_FIELDS, 'use': USE_FIELDS}[scope]
            if not isinstance(fields, dict) or set(fields) - allowed:
                raise ValueError('Retained radio fields belong to a different editor.')


FORM_FIELDS = {
    'identity': {'name', 'radio_manufacturer', 'radio_model', 'radio_catalog_id', 'device_class', 'deployment_mode', 'enabled'},
    'control': set(CONTROL_FIELDS),
    'advanced': {'ptt_group', 'antenna_group', 'antenna_supported_bands', 'antenna_band_guard_mode',
        'band_overlap_guard_group', 'band_overlap_guard_mode', 'advanced_frequency_guard_group',
        'advanced_frequency_guard_mode', 'advanced_frequency_guard_window_hz', 'frontend_group',
        'amplifier_group', 'notes'},
}


def form_widgets(tab, group):
    from PySide6.QtWidgets import QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox
    types = (QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox)
    found = {}
    for name, value in vars(tab).items():
        if not name.startswith('radio_profile_'+group+'_'):
            continue
        if isinstance(value, types):
            found[name] = value
        elif isinstance(value, dict):
            for key, widget in value.items():
                if isinstance(widget, types):
                    found[name+'/'+str(key)] = widget
    return found


def validate_form_drafts(tab, drafts):
    from freqinout.gui.settings_workspace_state import control_value, unpack
    from freqinout.core.inline_radio_configuration import _equivalent
    if not isinstance(drafts, dict) or set(drafts) - set(FORM_FIELDS):
        raise ValueError('Unsupported retained radio form.')
    owners = {draft.get('radio_id') for draft in drafts.values() if isinstance(draft, dict)}
    if len(owners) > 1:
        raise ValueError('Retained radio forms disagree about their owner. No form was restored.')
    for group, draft in drafts.items():
        if not isinstance(draft, dict) or not isinstance(draft.get('base'), dict) or not isinstance(draft.get('values'), dict):
            raise ValueError('Invalid retained radio form.')
        owner_id = draft.get('radio_id')
        profile = next((row for row in tab.device_profiles if row.get('id') == owner_id), None)
        if type(owner_id) is not int or owner_id <= 0 or draft['base'].get('id') != owner_id or profile is None:
            raise ValueError('The retained radio form owner is unavailable. Its draft is preserved.')
        watch = FORM_FIELDS[group] | {'device_class', 'runtime_active', 'runtime_primary'}
        if group == 'control':
            watch |= {'js8_instance_id', 'fast_light_config_id', 'varac_node_id'}
        changed = [key for key in watch if not _equivalent(profile.get(key), draft['base'].get(key))]
        if changed:
            raise ValueError('Saved radio fields changed; retained '+group+' form requires review: '+', '.join(sorted(changed)))
        widgets = form_widgets(tab, group)
        if set(draft['values']) - set(widgets):
            raise ValueError('The retained radio form has unavailable fields.')
        for name, value in draft['values'].items():
            if not isinstance(value, dict) or value.get('kind') != control_value(widgets[name])['kind']:
                raise ValueError('Invalid retained radio input: '+name)
            kind = value['kind']
            if kind == 'combo':
                if not isinstance(value.get('text'), str):
                    raise ValueError('Invalid retained radio choice.')
                selected = unpack(value['data'])
                widget = widgets[name]
                found = widget.findData(selected) if selected is not None else widget.findText(value['text'])
                if found < 0 and not any((unpack(v) == selected if selected is not None else t == value['text']) for t, v in value.get('options', [])):
                    raise ValueError('Retained radio choice is unavailable.')
                for text, data in value.get('options', []):
                    if not isinstance(text, str):
                        raise ValueError('Invalid retained radio choice label.')
                    unpack(data)
            elif kind == 'check':
                if type(value.get('value')) is not int or value['value'] not in (0, 1, 2):
                    raise ValueError('Invalid retained radio checkbox.')
            elif not isinstance(value.get('value'), str):
                raise ValueError('Invalid retained radio text.')
