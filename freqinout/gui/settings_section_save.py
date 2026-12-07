"""One Settings Save owner at a time; immutable worker payloads and scoped ACKs."""
from copy import deepcopy
from PySide6.QtCore import QObject, QEvent, Qt
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from freqinout.gui.operator_configuration_job import OperatorConfigurationJob
from freqinout.gui.settings_section_fields import SECTION_ATTRIBUTES, collect_section
from freqinout.gui.settings_workspace_state import snapshot, bindings, pack, control_value


class _SaveFocusHandoff(QObject):
    """Return focus lost only because this transaction disabled its Save action.

    The input/focus watch is temporary. Any new operator target, interaction,
    section or active-window change cancels restoration.
    """
    _INPUT = frozenset((QEvent.MouseButtonPress, QEvent.MouseButtonDblClick,
                       QEvent.KeyPress, QEvent.ShortcutOverride, QEvent.Wheel,
                       QEvent.TouchBegin, QEvent.TabletPress, QEvent.InputMethod))

    @classmethod
    def capture(cls, controller, section):
        app = QApplication.instance()
        button = controller.tab.save_btn
        if app is None or app.focusWidget() is not button or not button.window().isActiveWindow():
            return None
        return cls(controller, section, app, button)

    def __init__(self, controller, section, app, button):
        super().__init__(controller)
        self.controller = controller
        self.section = section
        self.app = app
        self.button = button
        self.window = button.window()
        self.fallback = None
        self.cancelled = False
        self.watching = False
        self.completing = False

    def arm(self):
        # Disabling Save synchronously chooses a Qt fallback. That one handoff
        # belongs to this save; later focus/input belongs to the operator.
        self.fallback = self.app.focusWidget()
        self.app.focusChanged.connect(self._focus_changed)
        self.app.installEventFilter(self)
        self.watching = True

    def begin_completion(self):
        self.completing = True
        if self.app.focusWidget() is not self.fallback:
            self.cancelled = True

    def _focus_changed(self, old, new):
        # An owned appearance refresh can hide/replace the automatic fallback
        # (for example the Today cue). Follow only that disappearing widget;
        # moving away from a visible enabled target still cancels restoration.
        if (self.completing and old is self.fallback and old is not None
                and (not isValid(old) or not old.isVisible() or not old.isEnabled())):
            self.fallback = new
        else:
            self.cancelled = True

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.WindowDeactivate and watched is self.window:
            self.cancelled = True
        elif kind in self._INPUT and watched.isWidgetType() and watched.window() is self.window:
            # This includes input on the already-focused fallback, where no
            # focusChanged signal would distinguish the operator's intent.
            self.cancelled = True
        return False

    def finish(self):
        if not isValid(self):
            return
        try:
            restore = (not self.cancelled and isValid(self.controller)
                       and isValid(self.controller.tab) and isValid(self.button)
                       and isValid(self.window) and self.window.isActiveWindow()
                       and self.button.isVisible() and self.button.isEnabled()
                       and not getattr(self.controller.tab, '_operator_station_shutdown', False)
                       and self.controller.current_section() == self.section
                       and self.app.focusWidget() is self.fallback)
            if self.watching and isValid(self.app):
                self.app.removeEventFilter(self)
                self.app.focusChanged.disconnect(self._focus_changed)
                self.watching = False
            if restore:
                self.button.setFocus(Qt.OtherFocusReason)
        finally:
            self.deleteLater()


class SettingsSectionSaveController(QObject):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.job = None
        self.requested = None
        self.retaining_sections = set()
        self._focus_handoff = None

    def current_section(self):
        current = self.tab.sections_stack.currentWidget()
        for section, attribute in {**SECTION_ATTRIBUTES, 'mesh':'local_mesh_section_group',
                'launch':'launch_control_section_group', 'legacy_js8':'js8_section_group',
                'legacy_fast_light':'fast_light_section_group', 'legacy_varac':'varac_section_group'}.items():
            if current is getattr(self.tab, attribute, None):
                return section
        return None

    def label(self, section=None):
        key = section or self.current_section()
        return {'operator':'Operator Information', 'preferences':'Preferences', 'auth':'Message Auth preferences',
            'logging':'Logging', 'sop':'SOP Export', 'conditions':'Condition Alerts', 'mesh':'Local Mesh',
            'operating_groups':'Operating Groups', 'local_nets':'Local Comms Groups',
            'custom_tools':'Custom Tools', 'launch':'Launch choices', 'legacy_js8':'JS8Call',
            'legacy_fast_light':'Fast Light', 'legacy_varac':'VarAC application'}.get(key, 'this section')

    def refresh_button(self):
        if not hasattr(self.tab, 'save_btn'):
            return
        section = self.current_section()
        self.tab.save_btn.setVisible(section is not None)
        self.tab.save_btn.setEnabled(self.job is None and section not in self.retaining_sections)
        self.tab.save_btn.setText('Saving…' if self.job is not None else 'Save '+self.label(section))
        self.tab.save_btn.setToolTip('Saves only '+self.label(section)+'. Other unfinished configuration is preserved.')

    def save(self, section=None):
        section = section or self.current_section()
        if section in self.retaining_sections:
            self.notice('Finishing the '+self.label(section)+' draft save. Newer edits are preserved; Save will be available when it finishes.')
            return False
        if self.job is not None:
            self.notice('A section Save is still finishing. Your edits remain on screen.')
            return False
        if section is None:
            self.notice('Use the Save action beside the radio, application or record you are editing.')
            return False
        try:
            fields = self.collect(section)
            raw = self.capture(fields)
            saved = getattr(self.tab.settings, '_data', {})
            values = fields['values']
            payload = {'section':section, 'values':values,
                'base':{key:{'present':key in saved, 'value':deepcopy(saved.get(key))} for key in values}}
            payload.update(fields.get('request', {}))
        except ValueError as exc:
            return self.retain_incomplete(section, str(exc))
        self.requested = {'section':section, 'fields':fields, 'raw':raw}
        self.job = OperatorConfigurationJob(self.tab.multi_radio_store.db_path, payload, action='settings_section_save')
        self.job.result_ready.connect(self._saved)
        self._focus_handoff = _SaveFocusHandoff.capture(self, section)
        self.refresh_button()
        if self._focus_handoff is not None:
            self._focus_handoff.arm()
        self.notice('Saving '+self.label(section)+'…')
        self.job.start()
        return True

    def capture(self, fields):
        return snapshot(self.tab, control_paths=fields['controls'], owner_fields=fields['owners'], tables=fields['tables'], lists=set())

    def collect(self, section):
        if section == 'mesh':
            from freqinout.core.mesh.settings import validate_mesh_connection_config, mesh_connection_config_key
            config = self.tab._mesh_config_from_ui()
            issues = validate_mesh_connection_config(config) if config.enabled else ()
            if issues:
                raise ValueError(' '.join(issue.message for issue in issues))
            controls = {name for name in bindings(self.tab) if name.startswith('mesh_') and name != 'mesh_saved_device_combo'}
            return {'values':self.tab._mesh_settings_payload_from_ui(), 'controls':controls,
                'request':{'mesh_key':mesh_connection_config_key(config), 'mesh_new':bool(self.tab._mesh_adding_new_connection)},
                'owners':{'_mesh_selected_connection_key','_mesh_adding_new_connection','_mesh_connection_name_auto','_mesh_preserve_legacy_serial_baud'},
                'tables':set()}
        if section.startswith('legacy_'):
            return self.collect_legacy(section)
        if section == 'launch':
            self.tab._sync_launch_cache_from_table()
            radio_id = self.tab._selected_launch_radio_id()
            if not radio_id:
                raise ValueError('Select a radio before saving its launch choices.')
            return {'values':{}, 'controls':{'launch_all_with_startup_chk'},
                'owners':set(), 'tables':{'launch_control_table'},
                'request':{'radio_id':radio_id, 'launch_enabled':self.tab.launch_all_with_startup_chk.isChecked(),
                    'items':deepcopy(self.tab._launch_items_cache),
                    'expected_updated_utc':getattr(self.tab, '_launch_radio_saved_versions', {}).get(radio_id)}}
        return collect_section(self.tab, section)

    def collect_legacy(self, section):
        family = {'legacy_js8':'js8call', 'legacy_fast_light':'fast_light', 'legacy_varac':'varac'}[section]
        radio_id = int(self.tab._software_radio_current_id or 0)
        source = self.tab._legacy_software_bases.get(radio_id)
        if not source:
            raise ValueError('Select and load the radio that owns this software configuration.')
        fields = {
            'legacy_js8': {'path_js8call':'js8call_path_edit','js8_profile_path':'js8_profile_edit',
                'js8_host':'js8_host_edit','js8_port':'js8_port_edit','js8_offset_hz':'js8_offset_edit',
                'js8_directed_path':'js8_directed_edit'},
            'legacy_fast_light': {'path_flrig':'path_edits/FLRig','flrig_port':'flrig_port_edit',
                'path_fldigi':'path_edits/FLDigi','fldigi_host':'fldigi_host_edit','fldigi_port':'fldigi_port_edit',
                'fldigi_log_path':'fldigi_log_path_edit','fldigi_checkin_dir':'fldigi_checkin_dir_edit',
                'path_flmsg':'path_edits/FLMsg','path_flamp':'path_edits/FLAmp',
                'message_paths.flmsg':'msg_paths_edits/flmsg','message_paths.flamp':'msg_paths_edits/flamp'},
            'legacy_varac': {'varac_path':'varac_path_edit','varac_ini_path':'varac_ini_path_edit',
                'varac_launch_cmd':'varac_launch_cmd_edit','message_paths.varac':'msg_paths_edits/varac',
                'varac_incoming_path':'msg_paths_edits/varac','varac_outbox_dir':'varac_outbox_dir_edit'},
        }[section]
        proposed = {}; widgets = set()
        for key, path in fields.items():
            parts = path.split('/')
            widget = getattr(self.tab, parts[0])
            for part in parts[1:]: widget = widget[part]
            widgets.add(widget)
            target = proposed
            keys = key.split('.')
            for part in keys[:-1]: target = target.setdefault(part,{})
            target[keys[-1]] = widget.text().strip()
        proposed['_source_profile_id'] = radio_id
        values = {}
        if section == 'legacy_js8':
            values = {'primary_js8_groups':[edit.text().strip().upper() for edit in self.tab.js8_groups_edits if edit.text().strip()],
                'js8_inbox_mark_retrieved_sync':self.tab.js8_mark_retrieved_chk.isChecked(),
                'js8spotter_import_db_path':self.tab.js8spotter_import_db_edit.text().strip()}
            widgets.update(self.tab.js8_groups_edits)
            widgets.update((self.tab.js8_mark_retrieved_chk,self.tab.js8spotter_import_db_edit))
        return {'values':values, 'controls':{path for path,widget in bindings(self.tab).items() if widget in widgets},
            'owners':set(), 'tables':set(), 'request':{'family':family,'radio_id':radio_id,
                'profile':deepcopy(source['profile']),'software_base':deepcopy(source['values']),'proposed':proposed}}

    def notice(self, text, failed=False):
        self.tab._publish_settings_action_feedback(status='failed' if failed else 'in_progress', summary=text)

    def retain_incomplete(self, section, reason, *, signature=None):
        controller = self.tab._workspace_drafts
        if controller.job is not None or controller.envelope is None:
            self.notice(self.label(section)+' · Needs setup: '+reason+' Your values remain unsaved; wait for Settings to finish loading, then Save again.')
            return False
        try:
            changes = controller.filtered_changes()
            key = 'owner:_settings_section_drafts'
            changes[key] = {'base':controller.baseline[key],
                'value':pack({**self.tab._settings_section_drafts, section:reason})}
        except ValueError as exc:
            self.notice('The section remains unfinished; its input is preserved. Draft retention needs attention: '+str(exc), True)
            return False
        # Only this owner is busy. A delayed draft result must not restore a
        # stale readiness warning after the operator has corrected its input.
        from freqinout.gui.settings_section_fields import SECTION_ATTRIBUTES
        attribute = {**SECTION_ATTRIBUTES, 'mesh':'local_mesh_section_group'}.get(section)
        group = getattr(self.tab, attribute, None) if attribute else self.tab.sections_stack.currentWidget()
        if signature is None:
            def signature():
                return {path:control_value(widget) for path,widget in bindings(self.tab).items()
                    if group is not None and group.isAncestorOf(widget)}
        captured = signature()
        self.retaining_sections.add(section)
        self.refresh_button()
        controller.retained_notice = self.label(section)+' · Saved draft / Needs setup: '+reason
        def retained(ok):
            self.retaining_sections.discard(section)
            if ok and signature() == captured:
                self.tab._settings_section_drafts[section] = reason
                self.tab._refresh_section_nav_health()
            elif ok:
                self.tab._settings_section_drafts.pop(section,None)
                controller.retained_notice = 'Saved the earlier '+self.label(section)+' draft. Newer edits remain unsaved.'
            self.refresh_button()
        controller.retained_callback = retained
        controller._start('settings_workspace_retain', {'revision':controller.envelope['revision'],
            'session_id':controller.session_id, 'recovered_from':controller.recovered_from,
            'changes':changes, 'children':controller._children(),
            'form_dirty':bool(self.tab._settings_dirty),'pending_owned':True})
        self.notice('Retaining unfinished '+self.label(section)+' as a draft…')
        return True

    def _saved(self, response):
        if self.job is None or response.get('job_token') != self.job.token:
            return
        self.job = None
        handoff, self._focus_handoff = self._focus_handoff, None
        if handoff is not None:
            handoff.begin_completion()
        try:
            if getattr(self.tab, '_operator_station_shutdown', False):
                return
            section = self.requested['section']
            if response.get('error'):
                if response.get('incomplete'):
                    if self.capture(self.requested['fields']) == self.requested['raw']:
                        self.retain_incomplete(section, response['error'])
                    else:
                        self.notice('Earlier '+self.label(section)+' values were incomplete; newer edits remain unsaved. '+response['error'])
                else:
                    self.notice(self.label(section)+' was not saved. '+response['error'], True)
                self.refresh_button()
                return
            result = response['section_result']
            for key,value in result.get('values', {}).items():
                self.tab.settings.publish_cached_value(key, value)
            if result.get('profile'):
                self.tab._replace_cached_device_profile(result['profile'])
                self.tab._emit_device_profiles_changed()
            if section == 'launch':
                radio_id = result['radio_id']
                self.tab._launch_radio_saved_versions[radio_id] = result['updated_utc']
                if (self.tab._selected_launch_radio_id() == radio_id
                        and self.capture(self.requested['fields']).get('table:launch_control_table') == self.requested['raw'].get('table:launch_control_table')
                        and self.tab.launch_all_with_startup_chk.isChecked() == self.requested['fields']['request']['launch_enabled']):
                    self.tab._launch_radio_dirty_ids.discard(radio_id)
                    self.tab._launch_radio_bundle_drafts.pop(radio_id, None)
            if section == 'mesh' and self.capture(self.requested['fields']) == self.requested['raw']:
                from freqinout.core.mesh.settings import load_saved_mesh_connection_configs
                self.tab._mesh_selected_connection_key = self.requested['fields']['request']['mesh_key']
                self.tab._mesh_adding_new_connection = False
                self.tab._refresh_mesh_saved_device_selector(load_saved_mesh_connection_configs(self.tab.settings.all()),
                    selected_key=self.tab._mesh_selected_connection_key)
                for name in self.requested['fields']['owners']:
                    self.requested['raw']['owner:'+name] = pack(getattr(self.tab,name))
            if section.startswith('legacy_') and result.get('profile'):
                from freqinout.core.software_administration_persistence import _PROFILE_COLUMNS, _read, _write
                source = self.tab._legacy_software_bases[self.requested['fields']['request']['radio_id']]
                saved_view = self.tab._radio_software_state_from_profile(result['profile'])
                from freqinout.core.software_administration_persistence import family_state_keys
                for key in family_state_keys(self.requested['fields']['request']['family']):
                    present, _value = _read(self.requested['fields']['request']['proposed'], key)
                    if not present:
                        continue
                    present, value = _read(saved_view,key)
                    if present:
                        _write(source['values'],key,value)
                    column = _PROFILE_COLUMNS.get(key,key)
                    if column in result['profile']:
                        source['profile'][column] = deepcopy(result['profile'][column])
            self.tab._settings_section_drafts.pop(section, None)
            self.acknowledge(self.requested)
            # Publish the committed values into the MainWindow cache before any
            # downstream refresh. Mesh has its own narrow runtime consumer.
            self.tab.settings_section_saved.emit(result)
            if section == 'operating_groups':
                self.tab._emit_operating_groups_changed()
            if section == 'preferences':
                self.tab._emit_appearance_changed()
            if section == 'logging':
                from freqinout.core.logger import set_log_level
                set_log_level(str(result['values']['log_level']))
            self.notice('Saved '+self.label(section)+'. Other unfinished configuration was preserved.')
            self.tab._cache_configuration_attention()
            self.tab._refresh_section_nav_health()
            self.refresh_button()
        finally:
            if handoff is not None:
                handoff.finish()

    def acknowledge(self, request):
        controller = self.tab._workspace_drafts
        if controller.baseline is None:
            return
        fields, captured = request['fields'], request['raw']
        current = self.capture(fields)
        for kind, names in (('control',fields['controls']),('owner',fields['owners']),('table',fields['tables'])):
            for name in names:
                key = kind+':'+name
                if key in captured:
                    controller.baseline[key] = deepcopy(captured[key])
                if kind == 'control' and current.get(key) == captured.get(key):
                    self.tab._settings_input_paths.discard(name)
        for name in ('_settings_section_drafts',):
            key='owner:'+name
            controller.baseline[key] = pack(self.tab._settings_section_drafts)
        controls = bindings(self.tab)
        self.tab._settings_dirty = any(path in controls and control_value(controls[path]) != controller.baseline.get('control:'+path)
            for path in self.tab._settings_input_paths)
        controller.pending_owned_work = bool(self.tab._settings_dirty or self.tab._settings_section_drafts
            or self.tab._software_dirty_families or self.tab._radio_form_drafts or self.tab._radio_inline_drafts
            or self.tab._settings_editor_dirty or self.tab._launch_radio_dirty_ids or self.tab._swr_protection_drafts
            or getattr(self.tab,'_op_group_editor_dirty',False) or controller._raw_editors_pending())
        self.tab._set_save_button_state('info' if controller.has_pending_work() else 'success')
        controller.checkpoint()
