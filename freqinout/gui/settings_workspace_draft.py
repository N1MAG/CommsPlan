"""Early, asynchronous Settings close barrier and explicit restart recovery."""
from uuid import uuid4
import time
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QLineEdit, QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox, QAbstractItemView, QAbstractSpinBox
from freqinout.gui.operator_configuration_job import OperatorConfigurationJob, live_configuration_jobs
from freqinout.gui.settings_workspace_state import snapshot, changes_from, restore, bindings, control_value


class SettingsWorkspaceDraftController(QObject):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.session_id = uuid4().hex
        self.recovered_from = None
        self.envelope = None
        self.baseline = None
        self.opened = False
        self.capture_error = ''
        self.pending_owned_work = False
        self.checkpoint_pending = False
        self.raw_editor_baselines = {}
        self.input_connections = set()
        self.editor_conflicts = []
        self.job = None
        self.error = ''
        self.load_error = False
        self.callback = None
        self.wait_callback = None
        self.wait_started = 0.0
        self.wait_timer = QTimer(self)
        self.wait_timer.setSingleShot(True)
        self.wait_timer.timeout.connect(self._continue_close_wait)
        self.resume_button = QPushButton('Resume Settings draft', tab)
        self.delete_button = QPushButton('Delete Settings draft…', tab)
        self.resume_button.setToolTip('Resume unfinished Settings. Configuration changes apply only when you choose Save.')
        self.delete_button.setToolTip('Delete retained workspace edits only. Saved configuration and radio/application drafts are unchanged.')
        self.resume_button.clicked.connect(self.resume)
        self.delete_button.clicked.connect(self.discard)
        for button in (self.resume_button, self.delete_button):
            button.hide()
        # The Settings footer is the final layout; insert beside Save, not in a popup.
        tab._settings_footer_layout.insertWidget(1, self.resume_button)
        tab._settings_footer_layout.insertWidget(2, self.delete_button)

    def loaded(self):
        if self.job is not None:
            return
        self.opened = True
        try:
            self.baseline = snapshot(self.tab)
            self.capture_error = ''
        except Exception as exc:
            self.capture_error = str(exc)
            self._notice('Settings draft capture is unavailable: ' + self.capture_error, True)
        self.wire_inputs()
        self.editor_loaded('local_net')
        self.editor_loaded('sweeper')
        self._start('settings_workspace_load', {})

    def security_widgets(self):
        names = {
            'auth': ('js8_msg_auth_group_edit', 'js8_msg_auth_callsign_edit', 'js8_msg_auth_label_edit',
                'js8_msg_auth_key_edit', 'js8_msg_auth_scope_combo', 'js8_msg_auth_key_enabled_chk'),
            'expect_policy': ('js8_expect_policy_name_edit', 'js8_expect_allowed_groups_edit',
                'js8_expect_allowed_callsigns_edit', 'js8_expect_blocked_callsigns_edit',
                'js8_expect_scope_combo', 'js8_expect_policy_enabled_chk'),
            'expect_entry': ('js8_expect_entry_policy_combo', 'js8_expect_entry_allowed_groups_edit',
                'js8_expect_entry_allowed_callsigns_edit', 'js8_expect_entry_blocked_callsigns_edit',
                'js8_expect_entry_max_replies_spin', 'js8_expect_entry_cooldown_spin',
                'js8_expect_entry_enabled_chk', 'js8_expect_entry_auto_reply_chk'),
        }
        return {scope:{getattr(self.tab, name) for name in fields if hasattr(self.tab, name)}
                for scope, fields in names.items()}

    def wire_inputs(self):
        security = {id(widget):scope for scope, widgets in self.security_widgets().items() for widget in widgets}
        navigation = {'settings_radio_context_combo', 'software_radio_combo', 'swr_radio_combo',
            'known_op_group_combo', 'local_net_group_combo', 'mesh_saved_device_combo'}
        for path, widget in bindings(self.tab).items():
            if id(widget) in self.input_connections or path in navigation:
                continue
            self.input_connections.add(id(widget))
            scope = security.get(id(widget))
            callback = lambda *_args, scope=scope, path=path: self.input_edited(scope, path)
            if isinstance(widget, QLineEdit): widget.textEdited.connect(callback)
            elif isinstance(widget, QComboBox): widget.activated.connect(callback)
            elif isinstance(widget, QCheckBox): widget.clicked.connect(callback)
            elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                widget.lineEdit().textEdited.connect(callback)
                widget.valueChanged.connect(callback)
            else:
                widget.textChanged.connect(lambda widget=widget, cb=callback:
                    cb() if widget.document().isModified() and not self.tab._loading_settings else None)

    def input_edited(self, scope, path=None):
        if self.tab._loading_settings:
            return
        if path is not None:
            self.tab._settings_input_paths.add(path)
        if scope:
            if scope not in self.tab._settings_editor_bases:
                from freqinout.core.settings_editor_references import SCOPES
                selected, rows = SCOPES[scope]
                owner = getattr(self.tab, selected, 0)
                row = next((item for item in getattr(self.tab, rows, ()) if item.get('id') == owner), None)
                self.editor_record_loaded(scope, row)
            self.tab._settings_editor_dirty.add(scope)
            self.tab._set_save_button_state('info')
        else:
            self.tab._mark_settings_dirty()

    def editor_record_loaded(self, scope, row=None):
        from freqinout.core.settings_editor_references import fingerprint
        self.tab._settings_editor_dirty.discard(scope)
        widgets = self.security_widgets().get(scope, set())
        self.tab._settings_input_paths.difference_update(path for path,widget in bindings(self.tab).items() if widget in widgets)
        self.tab._settings_editor_bases[scope] = {'id':int((row or {}).get('id') or 0),
            'fingerprint':fingerprint(row) if row else ''}

    def clear_security_editor(self, scope):
        if scope in self.tab._settings_editor_dirty:
            if QMessageBox.question(self.tab, 'Discard unfinished editor?',
                    'Discard the unfinished values in this editor? Saved records are unchanged.',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return False
        self.editor_record_loaded(scope)
        return True

    def has_pending_work(self):
        return bool(self.tab._settings_dirty or self.pending_owned_work or self._children()
            or self.tab._radio_inline_drafts or self.tab._radio_form_drafts
            or self.tab._settings_editor_dirty or self.tab._settings_section_drafts or self.tab._launch_radio_dirty_ids
            or self.tab._software_dirty_families or self.tab._swr_protection_drafts
            or getattr(self.tab, '_op_group_editor_dirty', False) or self._raw_editors_pending()
            or self.tab._varac_bbs_vault_editor_has_pending_changes())

    def security_guard(self, scope):
        if scope not in self.tab._settings_editor_dirty:
            return False
        self._notice('Finish the current editor with Save or New before selecting another record. Its input values are preserved.')
        return True

    def filtered_changes(self, current=None):
        from freqinout.gui.settings_workspace_state import pack
        current = snapshot(self.tab) if current is None else current
        changes = changes_from(self.baseline, current)
        scopes = self.security_widgets()
        by_widget = {id(widget):scope for scope, widgets in scopes.items() for widget in widgets}
        for path, widget in bindings(self.tab).items():
            scope = by_widget.get(id(widget))
            if scope and scope not in self.tab._settings_editor_dirty:
                changes.pop('control:'+path, None)
        # A radio switch projects many saved legacy fields into this shared
        # surface. With no global edits, those projections are not draft input.
        # Scoped radio/software/SWR work remains in its explicit owner cache.
        raw_prefixes = ('control:local_net_', 'control:varac_bbs_sweeper_')
        security_controls = {'control:'+path for path,widget in bindings(self.tab).items()
            if id(widget) in by_widget and by_widget[id(widget)] in self.tab._settings_editor_dirty}
        for key in tuple(changes):
            if key.startswith('control:') and key not in security_controls and key.removeprefix('control:') not in self.tab._settings_input_paths and not key.startswith(raw_prefixes):
                changes.pop(key)
        from freqinout.core.settings_editor_references import SCOPES
        for scope, (name, _rows) in SCOPES.items():
            if scope not in self.tab._settings_editor_dirty:
                changes.pop('owner:'+name, None)
        key = 'owner:_settings_editor_bases'
        if key in changes:
            refs = {scope:ref for scope,ref in self.tab._settings_editor_bases.items()
                    if scope in self.tab._settings_editor_dirty}
            if refs:
                changes[key]['value'] = pack(refs)
            else:
                changes.pop(key)
        if not self.tab._launch_radio_dirty_ids:
            changes.pop('owner:_launch_radio_saved_versions', None)
        if not self.tab._software_dirty_families and not any(path.startswith(('js8_', 'fldigi_', 'flrig_', 'varac_', 'msg_paths_', 'path_edits/')) for path in self.tab._settings_input_paths):
            changes.pop('owner:_legacy_software_bases', None)
        navigation = {'owner:_settings_radio_focus_id', 'owner:_software_radio_current_id',
            'owner:_launch_table_radio_id', 'owner:_launch_visible_names', 'owner:_op_group_rows_by_group',
            'control:settings_radio_context_combo', 'control:software_radio_combo', 'control:swr_radio_combo',
            'control:known_op_group_combo', 'control:local_net_group_combo'}
        # Keep navigation alongside real work, but do not let it alone prolong
        # an acknowledged draft after a scope Save.
        self._last_navigation_keys = navigation
        return changes if self._owned_changes(changes) else {}

    def remaining_owned_changes(self, current=None):
        return self._owned_changes(self.filtered_changes(current))

    def _owned_changes(self, changes):
        result = {key:value for key,value in changes.items() if key not in self._last_navigation_keys
                  and not key.startswith('list:')}
        # Merely visiting another saved record does not leave unfinished work.
        if not any(key.startswith('control:') for key in result):
            result.pop('owner:_settings_input_paths', None)
        if not self.tab._settings_dirty:
            for key in tuple(result):
                if key.startswith('owner:_mesh_'):
                    result.pop(key)
            if not any(family == 'varac' for _,family in self.tab._software_dirty_families) and not self.tab._varac_bbs_vault_editor_has_pending_changes() and not self._raw_editors_pending():
                for key in tuple(result):
                    if key.startswith('owner:_varac_') or key == 'table:varac_bbs_sweeper_rules_table':
                        result.pop(key)
        if not getattr(self.tab, '_op_group_editor_dirty', False):
            for key in ('owner:_op_group_editor_original_key', 'owner:_op_group_editor_baseline', 'owner:_op_group_editor_editing'):
                result.pop(key, None)
        if not self._raw_editors_pending():
            result.pop('owner:_local_net_editor_original_key', None)
        if not self.tab._software_dirty_families:
            result.pop('owner:_software_radio_drafts', None)
        if not self.tab._launch_radio_dirty_ids:
            for key in ('owner:_launch_radio_bundle_drafts', 'owner:_launch_items_cache', 'table:launch_control_table'):
                result.pop(key, None)
        return result

    def project_security_references(self):
        from PySide6.QtCore import QSignalBlocker, QModelIndex
        from freqinout.core.settings_editor_references import SCOPES
        tables = {'auth':'js8_msg_auth_keys_table', 'expect_policy':'js8_expect_policies_table',
                  'expect_entry':'js8_expect_entries_table'}
        for scope in self.tab._settings_editor_dirty:
            reference = self.tab._settings_editor_bases.get(scope)
            if not reference:
                continue
            name, rows_name = SCOPES[scope]
            owner = reference['id']
            setattr(self.tab, name, owner)  # Zero means New, never the currently selected saved row.
            table = getattr(self.tab, tables[scope], None)
            if table is None:
                continue
            blockers = [QSignalBlocker(table), QSignalBlocker(table.selectionModel())]
            try:
                table.clearSelection()
                table.setCurrentIndex(QModelIndex())
                for index, row in enumerate(getattr(self.tab, rows_name, ())):
                    if row.get('id') == owner:
                        table.selectRow(index)
                        break
            finally:
                del blockers
            if scope == 'expect_entry' and owner:
                self.tab.js8_expect_save_entry_btn.setEnabled(True)

    def _raw_editor_values(self, owner):
        names = ('local_net_group_edit', 'local_net_resource_combo', 'local_net_mode_combo',
                 'local_net_target_edit', 'local_net_notes_edit') if owner == 'local_net' else (
                 'varac_bbs_sweeper_rule_name_edit', 'varac_bbs_sweeper_rule_enabled_chk',
                 'varac_bbs_sweeper_source_varac_chk', 'varac_bbs_sweeper_source_flmsg_chk',
                 'varac_bbs_sweeper_source_flamp_chk', 'varac_bbs_sweeper_from_calls_edit',
                 'varac_bbs_sweeper_subject_contains_edit', 'varac_bbs_sweeper_targets_edit',
                 'varac_bbs_sweeper_copy_mode_combo')
        return {name: control_value(getattr(self.tab, name)) for name in names if hasattr(self.tab, name)}

    def editor_loaded(self, owner):
        self.raw_editor_baselines[owner] = self._raw_editor_values(owner)

    def _raw_editors_pending(self):
        return any(self._raw_editor_values(owner) != base
                   for owner, base in self.raw_editor_baselines.items())

    def _start(self, action, payload):
        job = OperatorConfigurationJob(self.tab.multi_radio_store.db_path, payload, action=action)
        self.job = job
        job.result_ready.connect(self._result)
        job.start()

    def _notice(self, text, failed=False):
        self.tab._publish_settings_action_feedback(status='failed' if failed else 'in_progress', summary=text)

    def _result(self, response):
        if getattr(self.tab, "_operator_station_shutdown", False):
            self.job = None
            return
        if self.job is None or response.get('job_token') != self.job.token:
            return
        action = self.job.action
        self.job = None
        self.error = response.get('error', '')
        if action == 'settings_workspace_load':
            self.load_error = bool(self.error)
        if self.error:
            if action == 'settings_workspace_load':
                self.resume_button.setText('Retry draft read')
                self.resume_button.show()
            self._notice('Settings draft was not retained/restored: ' + self.error, True)
        else:
            self.envelope = response['settings_workspace']
            self.editor_conflicts = self.envelope.get('editor_conflicts', [])
            self.resume_button.setText('Resume Settings draft')
            has_draft = self.envelope.get('payload') is not None
            self.resume_button.setVisible(has_draft and self.recovered_from is None)
            self.delete_button.setVisible(has_draft)
            if action == 'settings_workspace_load' and has_draft:
                self._notice('Unfinished Settings available · Settings workspace. Resume to continue; only Save applies configuration.')
            elif action == 'settings_workspace_discard':
                self.recovered_from = None
                self._notice('Retained Settings draft deleted. Current editor values and saved configuration are unchanged.')
        if action == 'settings_workspace_retain' and getattr(self, 'retained_callback', None):
            callback, self.retained_callback = self.retained_callback, None
            callback(not bool(self.error))
        if action == 'settings_workspace_retain' and not self.error and getattr(self, 'retained_notice', None):
            self.recovered_from = self.session_id
            self.resume_button.hide()
            self._notice(self.retained_notice)
            self.retained_notice = None
        if action == 'settings_workspace_retain':
            callback, self.callback = self.callback, None
            if callback:
                self.tab.setEnabled(bool(self.error))
                if not self.error:
                    radio = getattr(self.tab, '_operator_radio_dialog', None)
                    if radio is not None:
                        radio._allow_close = True
                        from freqinout.gui.operator_instance_assistant import OperatorInstanceAssistant
                        for dialog in radio._nested_dialogs:
                            for assistant in dialog.findChildren(OperatorInstanceAssistant):
                                assistant._allow_close = True
                                dialog.removeEventFilter(assistant)
                callback(not bool(self.error))
        if self.checkpoint_pending and not self.error and self.callback is None:
            self.checkpoint()

    def checkpoint(self):
        if not self.envelope or not self.recovered_from:
            return
        if self.job is not None:
            self.checkpoint_pending = True
            return
        self.checkpoint_pending = False
        try:
            changes = self.filtered_changes()
            self._start('settings_workspace_retain', {'revision':self.envelope['revision'],
                'session_id':self.session_id,'recovered_from':self.recovered_from,
                'changes':changes,'children':[], 'form_dirty':bool(self.tab._settings_dirty),
                'pending_owned':bool(self.pending_owned_work)})
        except ValueError as exc:
            self.capture_error = str(exc)
            self._notice('Configuration saved; unfinished-work retention needs attention: '+str(exc), True)

    def resume(self):
        if self.load_error and self.job is None:
            self._start('settings_workspace_load', {})
            return
        if self.job or not self.envelope or not self.envelope.get('payload'):
            return
        try:
            if self.editor_conflicts:
                raise ValueError(' '.join(self.editor_conflicts))
            # Do not replace typing done since Settings was opened.
            if (self.tab._settings_dirty or getattr(self.tab, '_op_group_editor_dirty', False)
                    or getattr(self.tab, '_software_dirty_families', ()) or self._children()
                    or self._raw_editors_pending() or getattr(self.tab, '_swr_protection_drafts', {})
                    or self.pending_owned_work or getattr(self.tab, '_radio_inline_drafts', {})
                    or getattr(self.tab, '_radio_form_drafts', {}) or self.tab._settings_editor_dirty):
                raise ValueError('Current Settings contain edits. Save them or reopen Settings before resuming the retained draft.')
            previous = self.tab._loading_settings
            self.tab._loading_settings = True
            try:
                restore(self.tab, self.envelope['payload']['changes'], self.baseline)
                self.project_security_references()
            finally:
                self.tab._loading_settings = previous
            self.recovered_from = self.envelope['payload']['session_id']
            if not self.tab._settings_input_paths:
                self.tab._settings_input_paths.update(key.removeprefix('control:') for key in self.envelope['payload']['changes'] if key.startswith('control:'))
            self.resume_button.hide()
            payload = self.envelope['payload']
            self.tab._settings_dirty = bool(payload.get('form_dirty', any(key.startswith('control:') for key in payload['changes'])))
            self.pending_owned_work = bool(payload.get('pending_owned', False))
            self.tab._set_save_button_state('info')
            self._notice('Resumed Settings workspace draft. Review the values, then choose Save to apply them.')
        except Exception as exc:
            self._notice(str(exc), True)

    def discard(self):
        if self.job or not self.envelope:
            return
        if QMessageBox.question(self.tab, 'Delete Settings draft?',
                'Delete the retained Settings workspace draft? Saved configuration, radio/application drafts and current edits are unchanged.',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._start('settings_workspace_discard', {'revision': self.envelope['revision']})

    def _children(self):
        from freqinout.gui.operator_instance_assistant import OperatorInstanceAssistant
        children = []
        radio = getattr(self.tab, '_operator_radio_dialog', None)
        nested_dirty = bool(radio and any(
            child.editor.is_dirty() for dialog in radio._nested_dialogs
            for child in dialog.findChildren(OperatorInstanceAssistant)))
        if radio is not None and (radio.is_dirty() or nested_dirty):
            children.append({'kind': 'radio', 'payload': radio.draft_payload(include_open_child=True)})
        workspace = getattr(self.tab, 'software_administration_workspace', None)
        assistant = getattr(workspace, '_instance_assistant', None)
        if assistant is not None and assistant.editor.is_dirty():
            children.append({'kind': 'application', 'payload': assistant._configuration_payload()})
        return children

    def _continue_close_wait(self):
        callback = self.wait_callback
        if callback is None or getattr(self.tab, '_operator_station_shutdown', False):
            self.wait_callback = None
            return
        if self.job is not None or live_configuration_jobs():
            if time.monotonic() - self.wait_started < 15.0:
                self.wait_timer.start(40)
                return
            self.wait_callback = None
            self.tab.setEnabled(True)
            self._notice('CP remains open: Settings is still finishing a read or save. Close again after it finishes.', True)
            callback(False)
            return
        self.wait_callback = None
        self.tab.setEnabled(True)
        self.prepare_close(callback)

    def prepare_close(self, callback):
        if self.capture_error:
            self._notice("CP remains open: " + self.capture_error, True)
            callback(False)
            return
        if self.baseline is None:
            callback(True)  # Deferred Settings was never opened.
            return
        if self.job is not None or live_configuration_jobs():
            if self.wait_callback is not None:
                callback(False)
                return
            self.wait_callback = callback
            self.wait_started = time.monotonic()
            self.tab.setEnabled(False)
            self._notice('Finishing Settings work before retaining drafts…')
            self.wait_timer.start(40)
            return
        if self.load_error or self.envelope is None:
            self._notice('Settings draft could not be read. Keep CP open and retry loading Settings before closing.', True)
            callback(False)
            return
        try:
            # Commit a delegate editor into its UI model, never into a store.
            focused = QApplication.focusWidget()
            if focused is not None and self.tab.isAncestorOf(focused):
                parent = focused.parentWidget()
                while parent is not None and not isinstance(parent, (QAbstractSpinBox, QAbstractItemView)):
                    parent = parent.parentWidget()
                if isinstance(parent, QAbstractItemView):
                    focused.clearFocus()
            radio = getattr(self.tab, '_operator_radio_dialog', None)
            supported = set([radio] if radio else [])
            if radio:
                supported.update(radio._nested_dialogs)
            for dialog in self.tab.findChildren(QDialog):
                if dialog.isVisible() and dialog not in supported:
                    raise ValueError('Finish or cancel the open “' + dialog.windowTitle() + '” editor before closing CP. Its entries are still on screen.')
            changes = self.filtered_changes()
            children = self._children()
            pending = bool(self.tab._settings_dirty or children or self.recovered_from
                or self.pending_owned_work or getattr(self.tab, '_radio_inline_drafts', {})
                or getattr(self.tab, '_radio_form_drafts', {}) or self.tab._settings_editor_dirty
                or self.tab._launch_radio_dirty_ids
                or getattr(self.tab, '_software_dirty_families', ())
                or getattr(self.tab, '_op_group_editor_dirty', False)
                or getattr(self.tab, '_swr_protection_drafts', {})
                or self.tab._varac_bbs_vault_editor_has_pending_changes() or self._raw_editors_pending())
            if not pending:
                self.tab.setEnabled(False)
                callback(True)  # Navigation/status projections are not new work.
                return
            if not changes and not children and self.recovered_from is None:
                self.tab.setEnabled(False)
                callback(True)  # Keep an unresumed previous draft as it is.
                return
            self.callback = callback
            self.tab.setEnabled(False)
            self._notice('Retaining unfinished Settings before closing…')
            self._start('settings_workspace_retain', {
                'revision': self.envelope['revision'], 'session_id': self.session_id,
                'recovered_from': self.recovered_from, 'changes': changes, 'children': children,
                'form_dirty': bool(self.tab._settings_dirty), 'pending_owned':bool(self.pending_owned_work)})
        except Exception as exc:
            self.callback = None
            self.tab.setEnabled(True)
            self._notice('CP remains open: ' + str(exc), True)
            callback(False)

    def saved(self):
        """Acknowledge the global Save's owners, retaining scoped child work."""
        try:
            current = snapshot(self.tab)
        except Exception as exc:
            self.capture_error = str(exc)
            self._notice('Configuration saved, but unfinished-work capture needs attention: ' + str(exc), True)
            return
        if self.baseline is None:
            self._notice('Configuration saved. Retained workspace work was not changed because its baseline is unavailable.', True)
            return
        controls = bindings(self.tab)
        saved_names = {'callsign_edit', 'name_edit', 'state_edit', 'grid6_edit',
            'log_level_combo', 'theme_combo', 'text_size_combo', 'radio_apps_base_folder_edit',
            'freq_enforce_combo', 'freq_prompt_combo', 'fldigi_enforce_combo', 'fldigi_prompt_combo',
            'js8_enforce_combo', 'js8_prompt_combo', 'js8_groups_edits', 'wefax_station_combo',
            'js8spotter_import_db_edit', 'js8_mark_retrieved_chk', 'gpg_verify_enabled_chk',
            'hash_verify_enabled_chk', 'js8_msg_auth_enabled_chk', 'gpg_path_edit', 'gpg_signing_key_combo',
            'varac_bbs_dir_edit', 'varac_bbs_archive_dir_edit', 'varac_bbs_auto_archive_chk',
            'varac_bbs_archive_days_combo', 'varac_bbs_enabled_chk', 'varac_bbs_limit_access_chk',
            'varac_bbs_announce_chk', 'varac_cluster_mode_chk', 'condition_alert_auto_sop_chk',
            'sop_export_preamble_edit', 'sop_export_postamble_edit'}
        for path, widget in controls.items():
            root = path.split('/')[0]
            if root not in saved_names and not root.startswith('mesh_'):
                continue
            # The section metadata already owns global/radio/software scope.
            # Inline row editors have their own Save Changes actions.
            if path.startswith(('local_net_', 'op_group_', 'known_op_group_')):
                continue
            for group, meta in self.tab._section_meta.items():
                if meta.get('scope') == 'global' and group.isAncestorOf(widget):
                    self.baseline['control:' + path] = current['control:' + path]
                    self.tab._settings_input_paths.discard(path)
                    break
        for name in ('operating_groups', 'local_net_profiles', 'condition_alert_rules',
                     '_custom_tool_items_cache', '_gpg_trusted_fingerprints', '_trusted_hash_entries'):
            key = 'owner:' + name
            if key in current:
                self.baseline[key] = current[key]
        for name in ('op_groups_table', 'local_net_table', 'condition_alert_rules_table', 'custom_tools_table'):
            key = 'table:' + name
            if key in current:
                self.baseline[key] = current[key]
        if self.tab.sections_stack.currentWidget() is getattr(self.tab, 'launch_control_section_group', None):
            for key in ('owner:_launch_radio_bundle_drafts', 'owner:_launch_items_cache', 'owner:_launch_radio_dirty_ids', 'table:launch_control_table'):
                if key in current:
                    self.baseline[key] = current[key]
            if 'control:launch_all_with_startup_chk' in current:
                self.baseline['control:launch_all_with_startup_chk'] = current['control:launch_all_with_startup_chk']
        # Refresh the path-owner snapshot after acknowledging committed controls.
        from freqinout.gui.settings_workspace_state import pack
        current['owner:_settings_input_paths'] = pack(self.tab._settings_input_paths)
        self.pending_owned_work = bool(self.remaining_owned_changes(current))
        if (self.envelope and self.envelope.get('payload') and self.recovered_from
                and self.job is None):
            self._start('settings_workspace_retain', {
                'revision': self.envelope['revision'], 'session_id': self.session_id,
                'recovered_from': self.recovered_from,
                'changes': self.filtered_changes(current), 'children': [],
                'form_dirty':bool(self.tab._settings_dirty), 'pending_owned':bool(self.pending_owned_work)})

    def radio_saved(self, radio_id):
        """Acknowledge only this radio's published quick controls."""
        if self.baseline is None:
            return
        current = snapshot(self.tab)
        selected = self.tab._selected_settings_radio_profile() or {}
        if int(selected.get('id') or 0) == radio_id and radio_id not in self.tab._radio_inline_drafts:
            controls = set(self.tab._radio_profile_timer_policy_controls.values()) | set(self.tab._radio_profile_software_flag_checks.values())
            for path, widget in bindings(self.tab).items():
                if widget in controls:
                    self.baseline['control:'+path] = current['control:'+path]
        if self.envelope and self.recovered_from and self.job is None:
            self._start('settings_workspace_retain', {'revision':self.envelope['revision'],
                'session_id':self.session_id, 'recovered_from':self.recovered_from,
                'changes':self.filtered_changes(current), 'children':[],
                'form_dirty':bool(self.tab._settings_dirty), 'pending_owned':bool(self.pending_owned_work)})
