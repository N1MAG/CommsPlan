"""Cached condition-review view; the controller owns every storage operation."""
from copy import deepcopy

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QDialog, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QScrollArea, QSplitter, QTextEdit, QVBoxLayout, QWidget)

from freqinout.gui.current_page_stack import CurrentPageTabs
from freqinout.gui.callsign_list import CallsignList
from freqinout.gui.collapsible_section import CollapsibleSection
from freqinout.gui.theme import active_app_theme, button_style


def _label(text=''):
    widget = QLabel(str(text))
    widget.setTextFormat(Qt.PlainText)
    widget.setWordWrap(True)
    return widget


def _section(text):
    widget = _label(text)
    font = widget.font()
    font.setBold(True)
    widget.setFont(font)
    return widget


def _frame(title):
    frame = QFrame()
    frame.setFrameShape(QFrame.StyledPanel)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(6)
    layout.addWidget(_section(title))
    return frame, layout


class SOPConditionReview(QDialog):
    refresh_requested = Signal()
    source_selected = Signal(str)
    prepare_requested = Signal()
    apply_requested = Signal()
    policy_review_requested = Signal()
    policy_save_requested = Signal()
    policy_reset_requested = Signal()
    scope_changed = Signal()
    policy_edited = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Review received conditions')
        self.resize(1100, 780)
        self._busy = self._committing = self._loading = False
        self._close_guard = None
        self._policy_hold = ''
        self._source = self._prepared = self._policy_review = None
        self._policy_scope = {'group': '', 'scope_kind': 'national', 'region': ''}
        self._policy_saved = {}
        self._operator_values = set()
        self._roles = []
        self._calls = []
        self._role_values = []
        self._policy_edit_buttons = []
        outer = QVBoxLayout(self)
        outer.addWidget(_section('Review received conditions'))
        criteria = QHBoxLayout()
        self.group_combo = QComboBox()
        self.group_combo.setEditable(True)
        self.scope_combo = QComboBox()
        self.scope_combo.addItem('National', 'national')
        self.scope_combo.addItem('Regional', 'regional')
        self.region_combo = QComboBox()
        self.region_combo.setEditable(True)
        self.period_combo = QComboBox()
        for name, value in [('Last 24 hours', 1), ('Last 7 days', 7), ('Last 30 days', 30), ('All retained', None)]:
            self.period_combo.addItem(name, value)
        for text, widget in [('Group', self.group_combo), ('Permitted scope', self.scope_combo),
                             ('Authority region', self.region_combo), ('Candidate period', self.period_combo)]:
            cell = QVBoxLayout()
            cell.addWidget(_label(text))
            cell.addWidget(widget)
            criteria.addLayout(cell, 1)
        self.refresh_button = QPushButton('Refresh')
        criteria.addWidget(self.refresh_button, 0, Qt.AlignBottom)
        outer.addLayout(criteria)
        self.posture_label = _label('National: Unknown · Regional: Not selected · Effective: Unknown · Protective: None known')
        outer.addWidget(self.posture_label)
        self.tabs = CurrentPageTabs()
        self.tabs.addTab(self._source_page(), 'Received conditions')
        self.tabs.addTab(self._policy_page(), 'Authority policies')
        outer.addWidget(self.tabs, 1)
        self.status_label = _label('')
        outer.addWidget(self.status_label)
        self.refresh_button.clicked.connect(self.refresh_requested)
        for widget in (self.scope_combo, self.period_combo):
            widget.currentIndexChanged.connect(self._criteria_changed)
        for widget in (self.group_combo, self.region_combo):
            widget.currentTextChanged.connect(self._criteria_changed)
        self.source_list.currentItemChanged.connect(self._selection_changed)
        self.line_combo.currentIndexChanged.connect(self._line_changed)
        self.prepare_button.clicked.connect(self.prepare_requested)
        self.apply_button.clicked.connect(self.apply_requested)
        self.actor_edit.textChanged.connect(self._actor_changed)
        self.reason_edit.textChanged.connect(self._sync)
        self.scope_confirm.toggled.connect(self._sync)
        self.current_confirm.toggled.connect(self._sync)
        self.policy_review_button.clicked.connect(self.policy_review_requested)
        self.policy_save_button.clicked.connect(self.policy_save_requested)
        self.policy_reset_button.clicked.connect(self.policy_reset_requested)
        for widget in (self.policy_actor, self.policy_reason):
            widget.textChanged.connect(self._sync)
        self.policy_name.textChanged.connect(self._policy_change)
        self.policy_enabled.toggled.connect(self._policy_change)
        self.signature_required.toggled.connect(self._policy_change)
        self._policy_saved = self.policy_document()
        self._sync()

    def _source_page(self):
        wrapper = QWidget()
        wrapper_layout = QVBoxLayout(wrapper)
        wrapper_layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        page = QWidget()
        layout = QVBoxLayout(page)
        self.source_split = QSplitter(Qt.Horizontal)
        left, left_layout = _frame('Recent candidates')
        self.count_label = _label('No candidates loaded.')
        left_layout.addWidget(self.count_label)
        self.source_list = QListWidget()
        self.source_list.setAccessibleName('Condition candidates')
        left_layout.addWidget(self.source_list, 1)
        self.source_split.addWidget(left)
        right, right_layout = _frame('Selected source')
        self.source_status = _label('Select a candidate for review.')
        right_layout.addWidget(self.source_status)
        self.source_details = _label('')
        right_layout.addWidget(self.source_details)
        self.source_more = CollapsibleSection('Source details')
        self.source_secondary = _label('')
        self.source_secondary.hide()
        self.source_more.layout().addWidget(self.source_secondary)
        self.source_more.toggled.connect(self.source_secondary.setVisible)
        right_layout.addWidget(self.source_more)
        self.declared_scope_label = _label('Declaration scope: Unknown or not stated')
        right_layout.addWidget(self.declared_scope_label)
        right_layout.addWidget(_section('Declaration line'))
        row = QHBoxLayout()
        self.line_combo = QComboBox()
        self.line_combo.setAccessibleName('Declaration line')
        row.addWidget(self.line_combo, 1)
        self.prepare_button = QPushButton('Prepare review')
        row.addWidget(self.prepare_button)
        right_layout.addLayout(row)
        self.prepare_reason = _label('Select a candidate and declaration line, and enter a reviewer.')
        right_layout.addWidget(self.prepare_reason)
        self.prepared_label = _label('')
        right_layout.addWidget(self.prepared_label)
        right_layout.addWidget(_section('Retained report'))
        self.report_text = QTextEdit()
        self.report_text.setReadOnly(True)
        self.report_text.setAccessibleName('Retained source report')
        right_layout.addWidget(self.report_text, 1)
        right_layout.addWidget(_label('Source/log time is not independently verified radio arrival. A condition token does not establish scope.'))
        self.source_split.addWidget(right)
        self.source_split.setSizes([300, 700])
        layout.addWidget(self.source_split, 1)
        self.confirmations = QHBoxLayout()
        self.scope_confirm = QCheckBox('I confirm the permitted scope')
        self.current_confirm = QCheckBox('This declares the current condition')
        self.confirmations.addWidget(self.scope_confirm)
        self.confirmations.addWidget(self.current_confirm)
        layout.addLayout(self.confirmations)
        self.source_footer = QHBoxLayout()
        self.actor_edit = QLineEdit()
        self.reason_edit = QLineEdit()
        self.actor_edit.setAccessibleName('Condition reviewer')
        self.reason_edit.setAccessibleName('Condition review reason')
        self.source_footer.addWidget(_label('Reviewer'))
        self.source_footer.addWidget(self.actor_edit, 1)
        self.source_footer.addWidget(_label('Reason'))
        self.source_footer.addWidget(self.reason_edit, 2)
        self.apply_button = QPushButton('Apply reviewed condition')
        self.apply_button.setStyleSheet(button_style('primary', active_app_theme()))
        self.source_footer.addWidget(self.apply_button)
        layout.addLayout(self.source_footer)
        self.apply_reason = _label('Prepare a review and confirm its scope and current declaration.')
        layout.addWidget(self.apply_reason)
        scroll.setWidget(page)
        wrapper_layout.addWidget(scroll)
        return wrapper

    def _policy_page(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        self.policy_split = QSplitter(Qt.Horizontal)
        form_frame, layout = _frame('Station authority policy')
        self.policy_revision = _label('No saved policy for this scope.')
        layout.addWidget(self.policy_revision)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.policy_name = QLineEdit()
        self.policy_enabled = QCheckBox('Enable this policy')
        self.signature_required = QCheckBox('Require verified signature')
        form.addRow('Name', self.policy_name)
        form.addRow('Status', self.policy_enabled)
        form.addRow('Trusted source', _label('Required'))
        form.addRow('Signature', self.signature_required)
        layout.addLayout(form)
        layout.addWidget(_label('National authority requires an actual trusted S2 roster role. A required signature remains on hold without verification.'))
        self.operator_input, self.operator_list = self._lookup(layout, 'Approved HF Operators',
            'Search HF Operators…', self._add_operator, self._remove_operator)
        self.role_input, self.role_list = self._lookup(layout, 'Approved roles',
            'Search saved roles or enter a custom role…', self._add_role, self._remove_role)
        layout.addStretch(1)
        self.policy_split.addWidget(form_frame)
        review_frame, layout = _frame('Review policy changes')
        self.policy_impact = _label('Review the draft before saving. A disabled incomplete policy can be saved.')
        layout.addWidget(self.policy_impact)
        self.policy_review_button = QPushButton('Review changes')
        layout.addWidget(self.policy_review_button, 0, Qt.AlignLeft)
        review_form = QFormLayout()
        self.policy_actor, self.policy_reason = QLineEdit(), QLineEdit()
        review_form.addRow('Reviewer', self.policy_actor)
        review_form.addRow('Reason', self.policy_reason)
        layout.addLayout(review_form)
        self.policy_save_button = QPushButton('Save reviewed policy')
        self.policy_save_button.setStyleSheet(button_style('primary', active_app_theme()))
        layout.addWidget(self.policy_save_button, 0, Qt.AlignRight)
        self.policy_reset_button = QPushButton('Discard policy changes')
        layout.addWidget(self.policy_reset_button, 0, Qt.AlignRight)
        self.policy_save_reason = _label('Review changes and enter reviewer and reason before saving.')
        layout.addWidget(self.policy_save_reason)
        layout.addStretch(1)
        self.policy_split.addWidget(review_frame)
        self.policy_split.setSizes([590, 410])
        content_layout.addWidget(self.policy_split)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        return page

    def _lookup(self, layout, title, placeholder, add, remove):
        layout.addWidget(_section(title))
        row = QHBoxLayout()
        edit = QLineEdit()
        edit.setPlaceholderText(placeholder)
        edit.setAccessibleName(title + ' lookup')
        row.addWidget(edit, 1)
        add_button = QPushButton('Add')
        self._policy_edit_buttons.append(add_button)
        row.addWidget(add_button)
        layout.addLayout(row)
        display = CallsignList('Selected ' + title)
        layout.addWidget(display)
        selected = QComboBox()
        selected.setAccessibleName('Choose selected ' + title + ' to remove')
        layout.addWidget(selected)
        if title == 'Approved HF Operators':
            self.operator_display = display
        else:
            self.role_display = display
        remove_button = QPushButton('Remove selected')
        self._policy_edit_buttons.append(remove_button)
        layout.addWidget(remove_button, 0, Qt.AlignLeft)
        add_button.clicked.connect(add)
        edit.returnPressed.connect(add)
        remove_button.clicked.connect(remove)
        return edit, selected

    def criteria(self):
        scope = self.scope_combo.currentData() or 'national'
        return dict(group=self.group_combo.currentText(), scope_kind=scope,
                    region=self.region_combo.currentText() if scope == 'regional' else '',
                    period_days=self.period_combo.currentData())

    def selected_observation_id(self):
        item = self.source_list.currentItem()
        return str(item.data(Qt.UserRole)) if item else ''

    def selected_line_number(self):
        return self.line_combo.currentData()

    def prepared_review_id(self):
        return str((self._prepared or {}).get('review_id') or '')

    def set_close_guard(self, guard):
        if guard is not None and not callable(guard):
            raise TypeError('Close guard must be callable or None.')
        self._close_guard = guard

    def review_details(self):
        return dict(actor=self.actor_edit.text().strip(), reason=self.reason_edit.text().strip(),
                    confirms_scope=self.scope_confirm.isChecked(),
                    confirms_current_declaration=self.current_confirm.isChecked())

    def policy_review_details(self):
        return dict(actor=self.policy_actor.text().strip(), reason=self.policy_reason.text().strip())

    def policy_document(self):
        return dict(self._policy_scope, name=self.policy_name.text(), enabled=self.policy_enabled.isChecked(),
                    allowed_callsigns=list(self._calls), allowed_roles=list(self._role_values),
                    require_signed=self.signature_required.isChecked())

    def policy_is_dirty(self):
        return self.policy_document() != self._policy_saved

    def set_metadata(self, metadata):
        self._loading = True
        try:
            for combo, values in ((self.group_combo, metadata.get('groups', [])),
                                  (self.region_combo, metadata.get('regions', []))):
                previous = combo.currentText()
                combo.clear()
                combo.addItems(sorted(set(str(v) for v in values if v)))
                index = combo.findText(previous)
                if index >= 0:
                    combo.setCurrentIndex(index)
                elif previous:
                    combo.setEditText(previous)
            operators = metadata.get('operators', [])
            self._operator_values = {str(row.get('callsign', '')).strip().upper() for row in operators if row.get('callsign')}
            self._roles = sorted(set(str(role) for role in metadata.get('roles', []) if role))
            self.operator_input.setCompleter(QCompleter(sorted(self._operator_values), self.operator_input))
            self.role_input.setCompleter(QCompleter(self._roles, self.role_input))
            actor = str(metadata.get('actor') or '')
            if not self.actor_edit.text():
                self.actor_edit.setText(actor)
            if not self.policy_actor.text():
                self.policy_actor.setText(actor)
        finally:
            self._loading = False
        self._sync()

    def set_candidates(self, rows, truncated=False):
        self._loading = True
        try:
            self.source_list.clear()
            for row in rows:
                title = str(row.get('title') or 'Condition candidate')
                detail = ' · '.join(str(row.get(k) or '') for k in ('received_utc', 'from_call') if row.get(k))
                item = QListWidgetItem(title + ('\n' + detail if detail else ''))
                item.setData(Qt.UserRole, str(row.get('observation_id') or ''))
                self.source_list.addItem(item)
            self.count_label.setText(f'{len(rows)} candidates shown.' + (' Older traffic may be omitted.' if truncated else ''))
        finally:
            self._loading = False
        self.set_source(None)

    def set_source(self, preview):
        self._loading = True
        try:
            self._source = deepcopy(preview) if isinstance(preview, dict) else None
            self._prepared = None
            source = (self._source or {}).get('source') or {}
            sender = (self._source or {}).get('sender') or {}
            policy = (self._source or {}).get('policy') or {}
            basis = str(source.get('receive_time_basis') or '')
            human_basis = {
                'js8_api_utc': 'JS8Call source clock (UTC)',
                'js8_api_event_time': 'JS8Call event clock',
                'js8_directed_log_utc': 'Directed log clock (UTC)',
                'processing_time_fallback': 'Local processing time; source time unavailable',
            }.get(basis, 'Source time basis unknown')
            self.source_status.setText(str((self._source or {}).get('state') or 'Select a candidate for review.'))
            self.source_details.setText('\n'.join([
                'Recorded sender: ' + str(source.get('recorded_sender') or 'Unavailable'),
                'Source / log time: ' + str(source.get('source_time') or 'Unavailable'),
                'Saved policy: ' + str(policy.get('name') or 'Unavailable') + (' · revision ' + str(policy['revision']) if policy.get('revision') else ''),
                'Permitted policy scope: ' + str(self.criteria()['scope_kind']).capitalize() + (' · ' + self.criteria()['region'] if self.criteria()['region'] else ''),
                'Hold: ' + '; '.join(map(str, (self._source or {}).get('requirements') or [])) if self._source and self._source.get('state') != 'Ready for source review' else human_basis,
            ]))
            self.source_secondary.setText('\n'.join([
                'Claimed body origin: ' + str(source.get('claimed_origin') or 'Unavailable'),
                'Roster: ' + str(sender.get('role') or 'Unknown') + (' · trusted' if sender.get('trusted') else ' · trust not established'),
                'Clock basis: ' + human_basis,
                'Recorded basis code: ' + (basis or 'unknown'),
            ]))
            text = str(source.get('text') or '')
            self.report_text.setPlainText(text)
            self.line_combo.clear()
            lines = (self._source or {}).get('declaration_lines') or []
            if len(lines) > 1:
                self.line_combo.addItem('Choose a declaration line…', None)
            for line in lines:
                if isinstance(line, dict) and type(line.get('line_number')) is int and line['line_number'] > 0:
                    self.line_combo.addItem(f"{line['line_number']}: {str(line.get('text') or '')[:2048]}", line['line_number'])
                    self.line_combo.setItemData(self.line_combo.count()-1, list(line.get('scope_qualifiers') or []), Qt.UserRole+1)
            self._update_declared_scope()
            self.scope_confirm.setChecked(False)
            self.current_confirm.setChecked(False)
            self.prepared_label.clear()
        finally:
            self._loading = False
        self._sync()

    def set_prepared(self, prepared):
        self._prepared = deepcopy(prepared) if isinstance(prepared, dict) else None
        scope = (self._prepared or {}).get('scope') or {}
        declaration = (self._prepared or {}).get('declaration') or {}
        qualifiers = (self._prepared or {}).get('source_scope_qualifiers') or []
        self.prepared_label.setText(
            'Prepared: ' + str(scope.get('group') or '') + ' · ' + str(scope.get('scope_kind') or '')
            + (' · ' + str(scope['region']) if scope.get('region') else '')
            + ' · level ' + str((self._prepared or {}).get('proposed_level') or 'Unknown')
            + ' · line ' + str(declaration.get('line_number') or 'Unknown')
            + ' · source scope ' + (', '.join(map(str, qualifiers)) if qualifiers else 'not stated')
            if self._prepared else '')
        self.scope_confirm.setChecked(False)
        self.current_confirm.setChecked(False)
        self._sync()

    def clear_prepared(self):
        self._prepared = None
        self.prepared_label.clear()
        self.scope_confirm.setChecked(False)
        self.current_confirm.setChecked(False)
        self._sync()

    def set_posture(self, posture):
        value = posture or {}
        self.posture_label.setText('National: ' + str(value.get('national_level') if value.get('national_level') is not None else 'Unknown')
            + ' · Regional: ' + str(value.get('regional_level') if value.get('regional_level') is not None else 'Unknown or not selected')
            + ' · State: ' + str(value.get('state') or 'Unknown')
            + ' · Effective: ' + str(value.get('effective_level') if value.get('effective_level') is not None else 'Unknown')
            + ' · Protective: ' + str(value.get('protective_level') if value.get('protective_level') is not None else 'None known')
            + (' · ' + '; '.join(map(str, value.get('reasons') or [])) if value.get('reasons') else ''))

    def set_policy(self, record_or_none, default_document=None):
        record = record_or_none or {}
        doc = deepcopy(record.get('document') or default_document or {})
        criteria = self.criteria()
        doc = dict(group=doc.get('group', criteria['group']), scope_kind=doc.get('scope_kind', criteria['scope_kind']),
                   region=doc.get('region', criteria['region']), name=doc.get('name', ''),
                   enabled=bool(doc.get('enabled', False)), allowed_callsigns=list(doc.get('allowed_callsigns', [])),
                   allowed_roles=list(doc.get('allowed_roles', [])), require_signed=bool(doc.get('require_signed', False)))
        self._loading = True
        try:
            self._policy_hold = ''
            self._policy_scope = {k: doc[k] for k in ('group', 'scope_kind', 'region')}
            self.policy_name.setText(doc['name'])
            self.policy_enabled.setChecked(doc['enabled'])
            self.signature_required.setChecked(doc['require_signed'])
            self._calls = sorted(set(doc['allowed_callsigns']))
            self._role_values = sorted(set(doc['allowed_roles']))
            self._refresh_lists()
            self._policy_saved = self.policy_document()
            self.policy_revision.setText('Saved policy revision ' + str(record['revision']) if record.get('revision') else 'No saved policy for this scope.')
            self._policy_review = None
        finally:
            self._loading = False
        self._sync()

    def set_policy_hold(self, reason):
        self._policy_hold = str(reason or 'Authority policy needs review.')
        self.policy_revision.setText(self._policy_hold)
        self.policy_impact.setText(self._policy_hold)
        self.clear_policy_review()
        self.policy_impact.setText(self._policy_hold)
        self.clear_prepared()
        self.set_status(self._policy_hold, error=True)
        self._sync()

    def set_policy_review(self, review):
        if self._policy_hold:
            self._policy_review = None
            self.policy_impact.setText(self._policy_hold)
            self._sync()
            return
        self._policy_review = deepcopy(review) if isinstance(review, dict) else None
        if self._policy_review:
            doc = self._policy_review.get('document') or {}
            names = {'name':'Name', 'enabled':'Enabled', 'allowed_callsigns':'Approved operators',
                     'allowed_roles':'Approved roles', 'require_signed':'Verified signature required'}
            def describe(value):
                if isinstance(value, list):
                    return ', '.join(map(str, value)) or 'None'
                if isinstance(value, bool):
                    return 'Yes' if value else 'No'
                return str(value or 'None')
            changes = [f'{label}: {describe(self._policy_saved.get(key))} → {describe(doc.get(key))}'
                       for key, label in names.items() if self._policy_saved.get(key) != doc.get(key)]
            scope = ' · '.join(str(doc.get(key) or '') for key in ('group', 'scope_kind', 'region') if doc.get(key))
            self.policy_impact.setText('Scope: ' + scope + ' · Saved revision: '
                + str(self._policy_review.get('expected_revision', 0)) + '\n'
                + ('\n'.join(changes) if changes else 'No policy field changes.')
                + '\nExisting conditions need fresh review after saving.')
        else:
            self.policy_impact.setText('Review the draft before saving.')
        self._sync()

    def set_policy_draft(self, document):
        if not isinstance(document, dict):
            return
        self._loading = True
        try:
            self._policy_scope = {k: document.get(k, '') for k in ('group', 'scope_kind', 'region')}
            self.policy_name.setText(str(document.get('name') or ''))
            self.policy_enabled.setChecked(bool(document.get('enabled', False)))
            self.signature_required.setChecked(bool(document.get('require_signed', False)))
            self._calls = sorted(set(document.get('allowed_callsigns') or []))
            self._role_values = sorted(set(document.get('allowed_roles') or []))
            self._refresh_lists()
            self._policy_review = None
        finally:
            self._loading = False
        self._sync()

    def clear_policy_review(self):
        self._policy_review = None
        self.policy_impact.setText(self._policy_hold or 'Review the draft before saving.')
        self._sync()

    def set_outcome(self, result):
        value = result or {}
        count = (value.get('work') or {}).get('inserted', value.get('created_work', 0))
        self.set_status('Decision: ' + str(value.get('decision') or 'Unknown') + ' · New reminders: ' + str(count))
        if isinstance(value.get('posture'), dict):
            self.set_posture(value['posture'])
        self.clear_prepared()

    def set_status(self, text, error=False):
        self.status_label.setText(str(text or ''))
        self.status_label.setAccessibleDescription('Error' if error else 'Status')

    def set_busy(self, busy, committing=False):
        self._busy, self._committing = bool(busy), bool(committing)
        self._sync()

    def _criteria_changed(self, *_):
        if self._loading:
            return
        self.set_source(None)
        self.scope_changed.emit()

    def _selection_changed(self, *_):
        if self._loading:
            return
        self.set_source(None)
        self.source_selected.emit(self.selected_observation_id())

    def _line_changed(self, *_):
        if not self._loading:
            self._update_declared_scope()
            self.clear_prepared()

    def _update_declared_scope(self):
        qualifiers = self.line_combo.currentData(Qt.UserRole+1) or []
        self.declared_scope_label.setText('Declaration scope: ' + (', '.join(map(str, qualifiers)) if qualifiers else 'Unknown or not stated'))

    def _actor_changed(self, *_):
        if not self._loading:
            self.clear_prepared()

    def _policy_change(self, *_):
        if self._loading:
            return
        self.clear_policy_review()
        self.policy_edited.emit()

    def _refresh_lists(self):
        self.operator_list.clear()
        self.operator_list.addItems(self._calls)
        self.operator_display.set_prepared(tuple(self._calls), ', '.join(self._calls),
                                           ', '.join(self._calls[:80]))
        self.role_list.clear()
        self.role_list.addItems(self._role_values)
        self.role_display.set_prepared(tuple(self._role_values), ', '.join(self._role_values),
                                       ', '.join(self._role_values[:80]))

    def _add_operator(self):
        value = self.operator_input.text().strip().upper()
        if value and value in self._operator_values and value not in self._calls:
            self._calls = sorted(self._calls + [value])
            self._refresh_lists()
            self._policy_change()
        self.operator_input.clear()

    def _remove_operator(self):
        item = self.operator_list.currentText()
        if item:
            self._calls.remove(item)
            self._refresh_lists()
            self._policy_change()

    def _add_role(self):
        value = self.role_input.text().strip().upper()
        if value and value.casefold() not in {role.casefold() for role in self._role_values}:
            self._role_values = sorted(self._role_values + [value])
            self._refresh_lists()
            self._policy_change()
        self.role_input.clear()

    def _remove_role(self):
        item = self.role_list.currentText()
        if item:
            self._role_values.remove(item)
            self._refresh_lists()
            self._policy_change()

    def _sync(self, *_):
        ready = bool(self._source and self._source.get('state') == 'Ready for source review')
        can_prepare = not self._policy_hold and ready and bool(self.selected_observation_id() and self.selected_line_number() and self.actor_edit.text().strip())
        details = self.review_details()
        can_apply = bool(not self._policy_hold and self._prepared and details['actor'] and details['reason'] and details['confirms_scope'] and details['confirms_current_declaration'])
        self.prepare_button.setEnabled(not self._busy and can_prepare)
        self.apply_button.setEnabled(not self._busy and can_apply)
        self.prepare_reason.setText(self._policy_hold or ('Ready to prepare review.' if can_prepare else 'Select a ready source and line, and enter a reviewer.'))
        self.apply_reason.setText(self._policy_hold or ('Ready to apply the reviewed condition.' if can_apply else 'Prepare a review and confirm its scope and current declaration; enter reviewer and reason.'))
        self.refresh_button.setEnabled(not self._busy)
        for widget in (self.group_combo, self.scope_combo, self.period_combo, self.source_list,
                       self.line_combo, self.actor_edit, self.reason_edit, self.scope_confirm,
                       self.current_confirm, self.policy_name, self.policy_enabled,
                       self.signature_required, self.operator_input, self.operator_list,
                       self.role_input, self.role_list, self.policy_actor, self.policy_reason):
            widget.setEnabled(not self._busy)
        self.region_combo.setEnabled(not self._busy and self.scope_combo.currentData() == 'regional')
        for widget in self._policy_edit_buttons:
            widget.setEnabled(not self._busy)
        self.policy_review_button.setEnabled(not self._busy and not self._policy_hold)
        self.policy_save_button.setEnabled(not self._busy and not self._policy_hold and bool(self._policy_review) and all(self.policy_review_details().values()))
        self.policy_reset_button.setVisible(self.policy_is_dirty())
        self.policy_reset_button.setEnabled(not self._busy and self.policy_is_dirty())

    def reject(self):
        if self._committing:
            self.set_status('A save or Apply is finishing; wait for its result.')
            return
        if self._close_guard is not None and not self._close_guard():
            return
        super().reject()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'policy_split'):
            compact = self.width() < 960
            self.policy_split.setOrientation(Qt.Vertical if compact else Qt.Horizontal)
            self.source_split.setOrientation(Qt.Vertical if compact else Qt.Horizontal)
            self.confirmations.setDirection(QVBoxLayout.TopToBottom if compact else QHBoxLayout.LeftToRight)
            self.source_footer.setDirection(QVBoxLayout.TopToBottom if compact else QHBoxLayout.LeftToRight)
