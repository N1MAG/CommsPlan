"""Review and save reusable BBS access policies without touching native VarAC."""
from __future__ import annotations

import sqlite3
import re
import weakref
from pathlib import Path

from PySide6.QtCore import QEvent, QSignalBlocker, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from freqinout.gui.bbs_access_lookup import BbsAccessLookupEditor
from freqinout.gui.callsign_list import CallsignList
from freqinout.gui.bbs_policy_locations import PolicyLocationSelector
from freqinout.gui.responsive_geometry import CompactActionRow
from freqinout.gui.theme import ThemedCheckBox, active_app_theme, button_style, label_style, multiline_height_for_font


_POLICY_JOBS: set[QThread] = set()


def _prepare_saved_bbs_access(path):
    """Read and prepare the saved flat BBS list on the policy worker."""
    try:
        with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as conn:
            rows = dict(conn.execute("SELECT key,value FROM bbs_library_meta WHERE key IN "
                                     "('station_allowed_callsigns','station_limit_access_enabled')"))
        flag, raw = rows.get('station_limit_access_enabled'), rows.get('station_allowed_callsigns')
        if flag not in ('0', '1') or not isinstance(raw, str):
            raise ValueError('Saved BBS access is missing or invalid.')
        tokens = [part for part in re.split(r'[,;\s]+', raw.strip()) if part]
        if any(not re.fullmatch(r'[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*', token) for token in tokens):
            raise ValueError('Saved BBS callsigns are invalid.')
        calls = tuple(sorted({token.upper() for token in tokens}))
        state = 'limited' if flag == '1' and calls else 'legacy_open' if flag == '1' else 'open'
        return dict(state=state, callsigns=calls, text=', '.join(calls), preview=', '.join(calls[:80]))
    except (sqlite3.Error, OSError, ValueError):
        return dict(state='unavailable', callsigns=(), text='', preview='')


class _PolicyJob(QThread):
    result = Signal(int, str, object)
    error = Signal(int, str)

    def __init__(self, generation, action, path, value, manager):
        super().__init__()
        self.generation, self.action, self.path, self.value = generation, action, Path(path), value
        self._manager = weakref.ref(manager)
        self.result.connect(self.dispatch_result)
        self.error.connect(self.dispatch_error)

    def run(self):
        try:
            from freqinout.core.bbs_named_access_policy import (
                list_named_policies, preview_named_policy, save_named_policy,
            )
            if self.action == 'access_load':
                result = _prepare_saved_bbs_access(self.path)
            elif self.action.startswith('central_'):
                from freqinout.core.bbs_policy_assignment import load_policy_manager, preview_policy_assignments, save_policy_assignments
                result = (load_policy_manager(self.path) if self.action == 'central_load' else
                          preview_policy_assignments(self.path, **self.value) if self.action == 'central_review' else
                          save_policy_assignments(self.path, self.value))
                if self.action == 'central_load':
                    result['saved_bbs_access'] = _prepare_saved_bbs_access(self.path)
            elif self.action == "load":
                with sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
                    result = list_named_policies(conn)
            elif self.action == "review":
                result = preview_named_policy(self.path, **self.value)
            elif self.action == "save":
                result = save_named_policy(self.path, self.value)
            else:
                raise ValueError("Unknown policy action")
            if self.action == 'central_review':
                # Preparing large membership/assignment evidence belongs to the
                # same worker as the transactional read, never a GUI callback.
                result = (result, BbsNamedPolicyManager._review_text(result))
            self.result.emit(self.generation, self.action, result)
        except Exception as exc:
            self.error.emit(self.generation, str(exc))

    @Slot(int, str, object)
    def dispatch_result(self, generation, action, value):
        manager = self._manager()
        if manager is not None and isValid(manager):
            manager._result(generation, action, value)

    @Slot(int, str)
    def dispatch_error(self, generation, error):
        manager = self._manager()
        if manager is not None and isValid(manager):
            manager._error(generation, error)

    @Slot()
    def release(self):
        _POLICY_JOBS.discard(self)
        self.deleteLater()


class BbsNamedPolicyManager(QDialog):
    """Edit reusable policies with explicit reviewed location assignments."""

    saved = Signal(object)
    mutation_changed = Signal(bool)
    reveal_requested = Signal(object)
    manage_bbs_access_requested = Signal()

    def __init__(self, parent=None, *, db_path, selected_policy_id="", seed=None, embedded=False, central=False, mutation_guard=None):
        super().__init__(parent)
        self._central = bool(central)
        self._mutation_guard = mutation_guard
        embedded = embedded or central
        self._embedded = embedded
        self._location_rows = ()
        self._location_versions = {}
        self._pending_review = None
        self._review_payload = None
        if embedded:
            self.setWindowFlags(Qt.Widget)
        self.db_path = Path(db_path)
        self._selected_policy_id = str(selected_policy_id or "")
        self._seed = (dict(name='', access_rule='Allowed callsigns only', inherit=False, policy=None)
                      if central else dict(seed or {}))
        self._records = []
        self._generation = 0
        self._busy = False
        self._mutation_active = False
        self._loaded = False
        self._catalog_pending = False
        self._catalog_notice = ""
        self._selection_missing = False
        # Drafts exist only for this dialog session and never write Settings drafts.
        self._drafts = {}
        self._active_key = None
        self._loading_form = False
        self.setWindowTitle("Manage Location Policies")
        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignTop)
        form = QWidget()
        layout = QVBoxLayout(form)
        layout.setAlignment(Qt.AlignTop)
        if embedded:
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            outer.addWidget(form)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(form)
            outer.addWidget(scroll)
        self._form = form
        self._review_page = QWidget(self)
        self._review_page.hide()
        self._impact = QPlainTextEdit(self._review_page)
        self._impact.setReadOnly(True)
        self._impact.setTabChangesFocus(True)
        self._impact.installEventFilter(self)
        self._impact.setAccessibleName('Shared policy impact review')
        if embedded:
            review_layout = QVBoxLayout(self._review_page)
            review_layout.setAlignment(Qt.AlignTop)
            self._review_heading = QLabel('Review shared-policy changes')
            review_layout.addWidget(self._review_heading)
            review_layout.addWidget(self._impact)
            outer.addWidget(self._review_page)
            self._review_page.hide()
            self._impact.setMinimumHeight(multiline_height_for_font(self._impact, visible_lines=12))
        self.heading = QLabel('Reusable Location Policy') if central else QLabel('Shared policy editor') if embedded else None
        if self.heading is not None:
            self.heading.setStyleSheet(label_style('text', active_app_theme(), weight=700))
            layout.addWidget(self.heading)
        intro = QLabel("Create membership once and reuse it at any location. Choose locations explicitly below; opening this manager assigns nothing. BBS service access and location access codes still apply." if central else
                       "A policy controls who may access assigned locations. Access codes remain specific to each location.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(QLabel("Policy"))
        self.policy_picker = QComboBox()
        self.policy_picker.setAccessibleName("Access policy")
        self.policy_picker.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.policy_picker.setMinimumContentsLength(18)
        self.new_policy_button = QPushButton('New policy')
        self.reload_button = QPushButton('Reload saved policies')
        self.new_policy_button.clicked.connect(lambda: self.policy_picker.setCurrentIndex(0))
        self.reload_button.clicked.connect(self.reload_catalog)
        layout.addWidget(CompactActionRow(self.policy_picker, self.new_policy_button, self.reload_button) if central else self.policy_picker)
        self.assignments = QLabel()
        self.assignments.setTextFormat(Qt.PlainText)
        self.assignments.setWordWrap(True)
        layout.addWidget(self.assignments)
        self.name_edit = QLineEdit()
        self.name_edit.setAccessibleName("Policy name")
        self.rule_combo = QComboBox(self)
        self.rule_combo.addItem("All stations admitted to the BBS", "Public")
        self.rule_combo.addItem("Only allowed stations", "Allowed callsigns only")
        self.rule_combo.setAccessibleName("Access rule")
        if central:
            self.rule_combo.hide()
            self.access_mode_combo = QComboBox()
            self.access_mode_combo.setAccessibleName("Who may access")
            self.access_mode_combo.addItem("Selected operators, groups and roles", "custom")
            self.access_mode_combo.addItem("Use saved BBS access list", "inherit")
            self.access_mode_combo.addItem("All stations admitted to the BBS", "public")
            self._policy_fields = QBoxLayout(QBoxLayout.TopToBottom)
            for label, control in (("Policy name", self.name_edit), ("Who may access?", self.access_mode_combo)):
                field = QWidget()
                field_layout = QVBoxLayout(field)
                field_layout.setContentsMargins(0, 0, 0, 0)
                field_layout.addWidget(QLabel(label))
                field_layout.addWidget(control)
                self._policy_fields.addWidget(field, 1)
            layout.addLayout(self._policy_fields)
        else:
            layout.addWidget(QLabel("Policy name"))
            layout.addWidget(self.name_edit)
            layout.addWidget(QLabel("Who may access?"))
            layout.addWidget(self.rule_combo)
        if central:
            self._sections = QBoxLayout(QBoxLayout.TopToBottom)
            self._who = QWidget(); self._who_layout = QVBoxLayout(self._who)
            self._who_layout.setContentsMargins(0,0,0,0)
            self._who_layout.setAlignment(Qt.AlignTop)
            self._who.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            self._where = QWidget(); where = QVBoxLayout(self._where)
            where.setContentsMargins(0,0,0,0); where.setAlignment(Qt.AlignTop)
            self._where.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            self._sections.addWidget(self._who, 3); self._sections.addWidget(self._where, 2)
            layout.addLayout(self._sections)
            layout = self._who_layout
        self.inherit_check = ThemedCheckBox("Use BBS access list")
        layout.addWidget(self.inherit_check)
        self.inherited_access_host = QWidget()
        inherited_layout = QVBoxLayout(self.inherited_access_host)
        inherited_layout.setContentsMargins(0, 0, 0, 0)
        self.inherited_access_status = QLabel("Saved BBS access: loading…")
        self.inherited_access_status.setWordWrap(True)
        inherited_layout.addWidget(self.inherited_access_status)
        self.inherited_callsigns = CallsignList("Saved BBS access list")
        inherited_layout.addWidget(self.inherited_callsigns)
        self.manage_bbs_access_button = QPushButton("Manage BBS access…")
        self.manage_bbs_access_button.clicked.connect(self.manage_bbs_access_requested.emit)
        inherited_layout.addWidget(self.manage_bbs_access_button, 0, Qt.AlignLeft)
        layout.addWidget(self.inherited_access_host)
        self._saved_bbs_access = None
        self.access_editor = BbsAccessLookupEditor(operator_db_path=self.db_path.with_name("freqinout_nets.db"), compact_sources=central)
        self.access_editor.pending_changed.connect(lambda pending: self.review_button.setEnabled((not pending or self.access_editor.isHidden()) and self._loaded and not self._busy and not self._selection_missing))
        layout.addWidget(self.access_editor)
        if central:
            self.access_editor.retain_pending_on_hide = True
            where.addWidget(QLabel('Assign this reusable policy'))
            hint = QLabel('Check locations to assign this policy. Other policies stay assigned. Leave all unchecked to save an unassigned policy.')
            hint.setWordWrap(True); where.addWidget(hint)
            self.location_selector = PolicyLocationSelector()
            self.location_selector.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            where.addWidget(self.location_selector)
            self.assignment_note = QLabel('Removing the last named policy retains current access as location-specific settings. No location changes until Save.')
            self.assignment_note.setWordWrap(True); where.addWidget(self.assignment_note)
        self.status = QLabel("Loading policies…")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.review_button = QPushButton("Review changes…")
        self.review_button.setStyleSheet(button_style("primary", active_app_theme()))
        self.close_button = QPushButton("Revert policy draft" if central else "Cancel policy editing" if embedded else "Cancel")
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(self.close_button)
        actions.addWidget(self.review_button)
        outer.addLayout(actions)
        QWidget.setTabOrder(self._impact, self.close_button)
        QWidget.setTabOrder(self.close_button, self.review_button)
        metrics = self.fontMetrics()
        area = self.screen().availableGeometry()
        self.resize(min(int(area.width() * .85), 70 * metrics.averageCharWidth()), min(int(area.height() * .85), 35 * metrics.lineSpacing()))
        self.policy_picker.currentIndexChanged.connect(self._select)
        self.rule_combo.currentIndexChanged.connect(self._visibility)
        if self._central:
            self.access_mode_combo.currentIndexChanged.connect(self._access_mode_changed)
        self.inherit_check.toggled.connect(self._visibility)
        self.review_button.clicked.connect(self._review)
        self.close_button.clicked.connect(self._cancel_or_back)
        self._controls(False)
        self._visibility()

    def _unfinished_lookup(self):
        editor = self.access_editor
        role_query = getattr(editor, 'role_query', None)
        return (editor._requested_pairs is not None or bool(editor.operator_query.text().strip())
                or bool(editor.group_query.text().strip())
                or getattr(editor, '_requested_roles', None) is not None
                or bool(role_query is not None and role_query.text().strip()))

    def reload_catalog(self):
        if self._busy or not self._central:
            return
        if self._unfinished_lookup():
            self.status.setText('Finish or clear lookup selections before reloading. The draft is retained.')
            return
        if self._active_key is not None:
            self._drafts[self._active_key] = self._form_values()
            self._selected_policy_id = self._active_key[1] if self._active_key[0] == 'policy' else ''
        self._catalog_notice = 'Saved policies reloaded. Your policy drafts and location selections are retained.'
        self._start('central_load')

    def select_policy(self, policy_id):
        if self._busy or not self._loaded:
            self._selected_policy_id = str(policy_id or '')
            return
        self.policy_picker.setCurrentIndex(self.policy_picker.findData(str(policy_id or '')))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._central and hasattr(self, '_sections'):
            wide = self.width() >= self.fontMetrics().averageCharWidth() * 140
            direction = QBoxLayout.LeftToRight if wide else QBoxLayout.TopToBottom
            self._sections.setDirection(direction)
            self._policy_fields.setDirection(direction)

    def eventFilter(self, watched, event):
        # Cocoa's default Tab policy skips push buttons. This review has a clear
        # next action, so retain an explicit keyboard path on every platform.
        if (watched is self._impact and event.type() == QEvent.KeyPress
                and event.key() == Qt.Key_Tab and not event.modifiers()):
            self.close_button.setFocus(Qt.TabFocusReason)
            return True
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange) and hasattr(self, 'review_button'):
            self.review_button.setStyleSheet(button_style('primary', active_app_theme()))
            if self.heading is not None:
                self.heading.setStyleSheet(label_style('text', active_app_theme(), weight=700))
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange) and getattr(self, '_embedded', False) and hasattr(self, '_impact'):
            self._impact.setMinimumHeight(multiline_height_for_font(self._impact, visible_lines=12))

    def showEvent(self, event):
        super().showEvent(event)
        if (not self._loaded or self._catalog_pending) and not self._busy:
            self._start("central_load" if self._central else "load")
        elif not self._busy:
            self._controls(True)

    def hideEvent(self, event):
        if not self._mutation_active:
            self._generation += 1
            self._busy = False
            if self._embedded:
                self._back_to_editing()
        super().hideEvent(event)

    def reject(self):
        if self._central:
            # Escape may leave impact review, but must never dismiss the
            # retained inline workspace or discard its policy draft.
            if not self._mutation_active and self._pending_review is not None:
                self._back_to_editing()
            return
        if not self._mutation_active:
            super().reject()

    def closeEvent(self, event):
        if self._mutation_active:
            event.ignore()
        else:
            super().closeEvent(event)

    def _controls(self, enabled):
        for widget in (self.policy_picker, self.name_edit, self.rule_combo,
                       self.inherit_check, self.access_editor):
            widget.setEnabled(enabled)
        if self._central:
            self.access_mode_combo.setEnabled(enabled)
            self.location_selector.setEnabled(enabled)
            self.new_policy_button.setEnabled(enabled)
            self.reload_button.setEnabled(enabled)
            self.manage_bbs_access_button.setEnabled(enabled)
        self.review_button.setEnabled(enabled and self._loaded and not self._selection_missing and (self.access_editor.isHidden() or not self.access_editor.has_pending_changes))
        self.close_button.setEnabled(not self._mutation_active)

    def _access_mode_changed(self, *_args):
        mode = self.access_mode_combo.currentData()
        with QSignalBlocker(self.rule_combo), QSignalBlocker(self.inherit_check):
            self.rule_combo.setCurrentIndex(self.rule_combo.findData(
                "Public" if mode == "public" else "Allowed callsigns only"))
            self.inherit_check.setChecked(mode == "inherit")
        self._visibility()

    def _visibility(self, *_args):
        limited = self.rule_combo.currentData() == "Allowed callsigns only"
        if self._central:
            mode = "public" if not limited else "inherit" if self.inherit_check.isChecked() else "custom"
            with QSignalBlocker(self.access_mode_combo):
                self.access_mode_combo.setCurrentIndex(self.access_mode_combo.findData(mode))
        self.inherit_check.setVisible(limited and not self._central)
        self.access_editor.setVisible(limited and not self.inherit_check.isChecked())
        self.inherited_access_host.setVisible(self._central and limited and self.inherit_check.isChecked())
        if hasattr(self, "review_button"):
            self._controls(self._loaded and not self._busy)

    def refresh_saved_bbs_access(self):
        """Refresh only saved access evidence; policy drafts remain untouched."""
        if self._central and not self._busy:
            self.inherited_access_status.setText("Saved BBS access: loading…")
            self.inherited_callsigns.hide()
            self._start('access_load')

    def _set_saved_bbs_access(self, snapshot):
        self._saved_bbs_access = snapshot
        state = snapshot.get('state', 'unavailable') if isinstance(snapshot, dict) else 'unavailable'
        message = {
            'limited': 'Saved BBS access: limited to this list. Native VarAC enforcement is not verified.',
            'open': 'Saved BBS access: open. The saved list is not currently a restriction.',
            'legacy_open': 'Saved BBS access: open under the legacy empty-list rule. Review before limiting access.',
            'unavailable': 'Saved BBS access is unavailable or invalid. Review BBS access before relying on it.',
        }.get(state, 'Saved BBS access is unavailable or invalid. Review BBS access before relying on it.')
        self.inherited_access_status.setText(message)
        self.inherited_callsigns.setVisible(state in ('limited', 'open', 'legacy_open'))
        if state in ('limited', 'open', 'legacy_open'):
            self.inherited_callsigns.set_prepared(snapshot['callsigns'], snapshot['text'], snapshot['preview'])

    def _form_values(self):
        value = dict(name=self.name_edit.text(), access_rule=self.rule_combo.currentData(),
                    inherit=self.inherit_check.isChecked(), policy=self.access_editor.draft_policy())
        if self._central:
            value["location_ids"] = self.location_selector.selected_ids()
        return value

    def _select(self, *_args):
        if self._loading_form:
            return
        if self._central and self._active_key is not None and self._unfinished_lookup():
            self.policy_picker.blockSignals(True)
            old = self.policy_picker.findData(self._active_key[1]) if self._active_key[0] == 'policy' else 0
            self.policy_picker.setCurrentIndex(old)
            self.policy_picker.blockSignals(False)
            self.status.setText('Use or cancel pending group changes and finish or clear lookup text before switching policies.')
            return
        if self._active_key is not None:
            self._drafts[self._active_key] = self._form_values()
        picker_index = self.policy_picker.currentIndex()
        if picker_index >= 0:
            self._selection_missing = False
            self.review_button.setEnabled(self._loaded and not self._busy)
        index = picker_index - 1
        record = self._records[index] if 0 <= index < len(self._records) else self._seed
        key = ("policy", str(record["id"])) if index >= 0 else ("new",)
        values = self._drafts.get(key, record)
        self._loading_form = True
        try:
            self.name_edit.setText(values.get("name", ""))
            rule = values.get("access_rule", "Public")
            self.rule_combo.setCurrentIndex(max(0, self.rule_combo.findData(rule)))
            self.inherit_check.setChecked(bool(values.get("inherit", False)))
            self.access_editor.set_policy(values.get("policy"))
        finally:
            self._loading_form = False
        self._active_key = key if picker_index >= 0 else None
        if self._central:
            self.location_selector.set_locations(self._location_rows)
            self.location_selector.set_selected_ids(values.get('location_ids', tuple(row['id'] for row in record.get('locations', ()))))
        locations = record.get("locations", []) if index >= 0 else []
        names = "" if self._central else ", ".join(str(row.get("name", "")) for row in locations)
        self.assignments.setText(record.get('assignment_label', 'Saved assignments: none') if self._central else
                                 f"Assigned locations: {len(locations)}" + (f" — {names}" if names else ""))
        self._visibility()

    def _payload(self):
        index = self.policy_picker.currentIndex() - 1
        record = self._records[index] if 0 <= index < len(self._records) else {}
        payload = dict(policy_id=record.get("id", ""), name=self.name_edit.text().strip(),
                    access_rule=self.rule_combo.currentData(), inherit=self.inherit_check.isChecked(),
                    policy=self.access_editor.policy(), expected_revision=record.get("revision", ""))
        if self._central:
            payload.update(location_ids=self.location_selector.selected_ids(),
                           expected_assignment_ids=tuple(row['id'] for row in record.get('locations', ())),
                           location_versions=dict(self._location_versions))
        return payload

    def _review(self):
        if getattr(self.access_editor, '_policy_error', ''):
            self.status.setText('Saved membership is invalid. Reload or repair it before reviewing changes.')
            return
        if self._mutation_guard is not None:
            reason = self._mutation_guard()
            if reason:
                self.status.setText(reason)
                return
        if self.access_editor.isVisible() and self.access_editor.has_pending_changes:
            self.status.setText("Finish adding lookup selections and Use or Cancel group changes before reviewing the policy.")
            return
        if self._loaded and not self._busy:
            if self._pending_review is not None:
                if self._payload() != self._review_payload:
                    self._back_to_editing()
                    self.status.setText('The draft changed. Review its impact again before saving.')
                    return
                self._start('central_save' if self._central else 'save', self._pending_review)
            else:
                self._start("central_review" if self._central else "review", self._payload())

    def _cancel_or_back(self):
        if self._pending_review is not None and not self._busy:
            self._back_to_editing()
        elif self._central and not self._busy:
            if self._active_key is not None:
                self._drafts.pop(self._active_key, None)
            self._active_key = None
            self._select()
            self.status.setText('Selected policy draft reverted. Saved policy and assignments are unchanged.')
        else:
            self.reject()

    def _back_to_editing(self):
        self._pending_review = None
        self._review_payload = None
        self._review_page.hide()
        if self._embedded:
            self._form.show()
        self.review_button.setText('Review changes…')
        self.close_button.setText('Revert policy draft' if self._central else 'Cancel policy editing' if self._embedded else 'Cancel')
        self._impact.clear()

    def _start(self, action, value=None):
        if self._busy:
            return
        self._busy = True
        self._active_action = action
        if action == 'central_load':
            self._catalog_pending = True
        if action in ('review', 'central_review'):
            self._review_payload = value
        self._mutation_active = action in ("save", "central_save")
        self.mutation_changed.emit(self._mutation_active)
        self._generation += 1
        self._controls(False)
        self.status.setText({"load": "Loading policies…", "access_load": "Refreshing saved BBS access…", "review": "Preparing impact review…",
                             "save": "Saving policy and reviewed assignments…"}[action.removeprefix("central_")])
        job = _PolicyJob(self._generation, action, self.db_path, value, self)
        _POLICY_JOBS.add(job)
        job.finished.connect(job.release)
        job.start()

    @Slot(int, str, object)
    def _result(self, generation, action, value):
        if generation != self._generation:
            return
        self._busy = False
        self._mutation_active = False
        self.mutation_changed.emit(False)
        if action in ("load", "central_load"):
            if self._central:
                self._catalog_pending = False
                self._set_saved_bbs_access(value.get('saved_bbs_access'))
                self._active_key = None
                self._location_rows = value["locations"]
                self._location_versions = value["location_versions"]
                value = value["policies"]
            self._records = list(value)
            self.policy_picker.blockSignals(True)
            self.policy_picker.clear()
            self.policy_picker.addItem("New policy", "")
            for record in self._records:
                self.policy_picker.addItem(record["name"], record["id"])
            index = self.policy_picker.findData(self._selected_policy_id) if self._selected_policy_id else 0
            self._selection_missing = index < 0
            self.policy_picker.setCurrentIndex(index)
            self.policy_picker.blockSignals(False)
            self._loaded = True
            self._select()
            self.status.setText("Selected policy is unavailable. Choose another policy or New policy."
                                if self._selection_missing else
                                (self._catalog_notice or "Reusable policy: review membership and selected locations before saving.") if self._central else
                                "Review changes before saving. Saving updates every assigned location.")
            self._catalog_notice = ""
        elif action == 'access_load':
            self._set_saved_bbs_access(value)
            self.status.setText('Saved BBS access refreshed. Policy draft and assignments are retained.')
        elif action in ("review", "central_review"):
            review_text = None
            if action == 'central_review':
                value, review_text = value
            self._controls(True)
            if self._embedded and self.isVisible():
                self._pending_review = value
                self._impact.setPlainText(review_text if review_text is not None else self._review_text(value))
                self._form.hide()
                self._review_page.show()
                self.review_button.setText('Save policy')
                self.close_button.setText('Back to editing')
                self.status.setText('Save commits the policy and reviewed location assignments together. Codes, folders and retention remain unchanged.' if self._central else 'Save applies this policy to every listed location. Access codes remain unchanged.')
                self.reveal_requested.emit(self._review_heading)
                return
            if self.isVisible() and self._confirm_review(value):
                if self.isVisible() and generation == self._generation:
                    self._start("save", value)
                    return
            self.status.setText("Review cancelled. Policy remains unchanged.")
        elif action == "central_save":
            if self._active_key is not None:
                self._drafts.pop(self._active_key, None)
            self._active_key = None
            self._selected_policy_id = value['id']
            self._catalog_notice = 'Policy saved with reviewed location assignments. Other drafts are retained.'
            self._back_to_editing()
            self.saved.emit(value)
            self._start('central_load')
            return
        elif action == "save":
            self.status.setText("Policy saved. Save a location separately to assign it.")
            self.saved.emit(value)
            self.accept()
            return
        self._controls(self._loaded)

    @Slot(int, str)
    def _error(self, generation, error):
        if generation != self._generation:
            return
        self._busy = False
        self._mutation_active = False
        self.mutation_changed.emit(False)
        if getattr(self, '_active_action', '') in ('access_load', 'central_load'):
            self._set_saved_bbs_access(None)
        if self._embedded:
            self._back_to_editing()
        self._catalog_pending = False
        self._controls(self._loaded)
        self.status.setText("Could not complete the policy action: " + error)

    def _confirm_review(self, review):
        dialog = QDialog(self)
        dialog.setWindowTitle("Review policy impact")
        metrics = dialog.fontMetrics()
        screen = dialog.screen()
        available = screen.availableGeometry() if screen else None
        width, height = 75 * metrics.averageCharWidth(), 25 * metrics.lineSpacing()
        dialog.resize(min(width, int(available.width() * 0.9)) if available else width,
                      min(height, int(available.height() * 0.85)) if available else height)
        layout = QVBoxLayout(dialog)
        hint = QLabel("Saving updates this policy for every listed location. Location access codes remain unchanged.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        detail.setPlainText(self._review_text(review))
        metrics = self.fontMetrics()
        area = self.screen().availableGeometry()
        dialog.resize(min(int(area.width() * .85), 90 * metrics.averageCharWidth()), min(int(area.height() * .85), 32 * metrics.lineSpacing()))
        layout.addWidget(detail)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Save policy")
        buttons.button(QDialogButtonBox.Save).setStyleSheet(button_style("primary", active_app_theme()))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.Accepted

    @staticmethod
    def _review_text(review):
        record = review.get("record", {})
        lines = [f"Policy: {record.get('name', '')}",
                 "Rule: " + ("All stations admitted to the BBS" if record.get("access_rule") == "Public"
                              else "Allowed stations only")]
        station = review.get('station_snapshot', {})
        flag = station.get('station_limit_access_enabled')
        if flag == '0':
            lines.append('BBS access: unrestricted in saved CommsPlan settings. An inherited policy adds no restriction. Native VarAC enforcement is not verified.')
        elif flag == '1' and station.get('station_allowed_callsigns'):
            lines.append('Saved CommsPlan BBS access uses an allowlist; Location Policies may further restrict access. Native VarAC enforcement is not verified.')
        else:
            lines.append('BBS access is unresolved here; review saved BBS access. Native VarAC enforcement is not verified.')
        affected = review.get("affected", [])
        if not affected:
            lines.append("No locations selected. This reusable policy will remain unassigned." if "location_ids" in review else "No locations currently assigned.")
        def describe(state):
            rule = state.get("access_rule")
            code = rule in ("Allowed callsigns + access code", "Access code required")
            if rule in ("Public", "Access code required"):
                text = "All stations admitted to the BBS"
            elif rule in ("Allowed callsigns only", "Allowed callsigns + access code"):
                if state.get("inherit"):
                    text = "BBS access list"
                else:
                    text = "Allowed stations: " + (", ".join(state.get("allowed_callsigns", [])) or "none")
            else:
                return str(rule or "Unknown")
            return text + ("; location access code required" if code else "")

        for row in affected:
            before, after = row.get("before", {}), row.get("after", {})
            lines.extend([f"\n{row.get('name', '')}",
                          row.get("assignment_action", ""),
                          f"Before: {describe(before)}", f"After: {describe(after)}",
                          "Added: " + (", ".join(row.get("added", [])) or "none"),
                          "Removed: " + (", ".join(row.get("removed", [])) or "none"), row.get("scope_note", "")])
            if len(row.get('policies', [])) > 1:
                lines.append('Combined policies (ANY): ' + ' + '.join(row['policies']))
        return "\n".join(lines)
