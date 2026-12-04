"""Criteria-only report scope controls; all reads and generation belong to the host."""
from __future__ import annotations

from freqinout.core.message_status import message_status_label, message_status_choices

import datetime as dt
from copy import deepcopy

from PySide6.QtCore import QDate, QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QDateEdit, QLabel, QLineEdit,
                               QSizePolicy, QVBoxLayout, QWidget)

from freqinout.core.group_utils import normalize_group_name
from freqinout.core.message_summary import message_source_label
from freqinout.gui.collapsible_section import CollapsibleSection, compact_disclosure_spacing
from freqinout.gui.dropdown_checklist import DropdownChecklist
from freqinout.gui.responsive_geometry import ContentWidthContainer, WrappingControlLayout
from freqinout.gui.theme import control_height_for_font, control_width_for_text


class ReportCriteriaWidget(QWidget):
    """Cached scope editor. `values` never opens data sources or performs queries.

    Rolling windows are anchored when selected. Call `refresh_relative_period`
    once at an explicit Build/Update action before freezing that request.
    `set_applied` updates disclosure indicators after the host accepts a result.
    """
    changed = Signal()
    committed = Signal()

    def __init__(self, parent=None, *, clock=None, operator_builder=False):
        super().__init__(parent)
        self._operator_builder = operator_builder
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self._relative_bounds = ()
        self._explicit_facets = set()
        self._applied = {}
        self._geometry_pending = False
        self._geometry_timer = QTimer(self)
        self._geometry_timer.setSingleShot(True)
        self._geometry_timer.timeout.connect(self._sync_geometry)
        self._suppress = False
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        outer.setAlignment(Qt.AlignTop)
        outer.setSpacing(compact_disclosure_spacing(self))
        self._flows = []
        self._field_entries = []

        self.main_controls, flow = self._make_flow()
        outer.addWidget(self.main_controls)
        self.period_filter = QComboBox()
        for label, key in (('Choose a time frame…', None), ('Last 24 hours', '24h'),
                           ('Last 7 days', '7d'), ('Last 30 days', '30d'), ('Custom UTC dates', 'custom')):
            self.period_filter.addItem(label, key)
        today = self._clock().astimezone(dt.timezone.utc).date()
        self.start_date_filter = QDateEdit(QDate(today.year, today.month, today.day).addDays(-7))
        self.end_date_filter = QDateEdit(QDate(today.year, today.month, today.day))
        for control in (self.start_date_filter, self.end_date_filter):
            control.setCalendarPopup(True); control.setDisplayFormat('yyyy-MM-dd')
        self.source_filter = DropdownChecklist('') if operator_builder else self._combo('All sources')
        self.topic_filter = DropdownChecklist('') if operator_builder else self._combo('All topics')
        self.area_filter = self._combo('All reported areas')
        self.traffic_type_filter = self._combo('Normal', 'Normal')
        for text in ('Exercise',):
            self.traffic_type_filter.addItem(text, text)
        for label, control in (('Received period (UTC)', self.period_filter),
                               ('From date (UTC)', self.start_date_filter),
                               ('Through date (UTC)', self.end_date_filter),
                               ('Source', self.source_filter), ('Topic', self.topic_filter),
                               ('Reported area', self.area_filter), ('Traffic type', self.traffic_type_filter)):
            field = self._add_field(flow, label, control)
            if control in (self.start_date_filter, self.end_date_filter): field.hide()
            if control is self.start_date_filter: self._start_field = field
            if control is self.end_date_filter: self._end_field = field
        self.period_filter.setToolTip('Select the received-time window in UTC. Older records may use their stored event time.')
        self.start_date_filter.setToolTip('Custom range begins at 00:00 UTC on this date.')
        self.end_date_filter.setToolTip('Custom range includes this entire UTC date.')
        self.search = QLineEdit(); self.search.setAccessibleName('Search retained traffic')
        self.search.setPlaceholderText('Optional keyword in the selected scope')
        outer.addWidget(self.search)
        if operator_builder:
            self.trusted_only_filter = QCheckBox('Trusted operators only')
            self.trusted_only_filter.setToolTip('Use the current operator roster. Unknown and untrusted senders are excluded.')
            outer.addWidget(self.trusted_only_filter)

        self.identity_section = CollapsibleSection('Identity')
        self.identity_controls, identity_flow = self._make_flow()
        self.identity_section.layout().addWidget(self.identity_controls); self.identity_controls.hide()
        self.identity_section.toggled.connect(self.identity_controls.setVisible)
        outer.addWidget(self.identity_section)
        self.from_call_filter = QLineEdit(); self.role_filter = QLineEdit()
        self.message_group_filter = self._editable_combo(); self.operator_group_filter = self._editable_combo()
        self.match_filter = QComboBox(); self.match_filter.addItem('Match all', 'all'); self.match_filter.addItem('Match any', 'any')
        for label, control in (('From callsign', self.from_call_filter), ('To', self.message_group_filter),
                               ('Operator group', self.operator_group_filter), ('Role', self.role_filter),
                               ('Combine identity filters', self.match_filter)):
            self._add_field(identity_flow, label, control)
        self.from_call_filter.setToolTip('Exact sender callsign, including any portable suffix.')
        self.message_group_filter.setToolTip('Recorded message destination or group.')
        help_text = 'Current roster membership and role must match the same operator. Match any combines identity alternatives only; date, topic and location always narrow results.'
        self.operator_group_filter.setToolTip(help_text); self.role_filter.setToolTip(help_text); self.match_filter.setToolTip(help_text)

        self.location_section = CollapsibleSection('Location' if operator_builder else 'Operator location and message filters')
        if operator_builder:
            self.location_section.setToolTip('Operator state, FEMA region and grid; message type and status.')
        self.location_controls, location_flow = self._make_flow()
        self.location_section.layout().addWidget(self.location_controls); self.location_controls.hide()
        self.location_section.toggled.connect(self.location_controls.setVisible)
        outer.addWidget(self.location_section)
        self.operator_state_filter = self._combo('All operator states')
        self.fema_region_filter = self._combo('All FEMA regions')
        self.operator_grid_filter = QLineEdit()
        self.message_type_filter = self._combo('All message types')
        self.message_status_filter = self._combo('All message statuses')
        for label, control in (('Operator state', self.operator_state_filter),
                               ('Operator FEMA region', self.fema_region_filter),
                               ('Operator grid prefix', self.operator_grid_filter),
                               ('Message type', self.message_type_filter), ('Message status', self.message_status_filter)):
            self._add_field(location_flow, label, control)
        for control in (self.operator_state_filter, self.fema_region_filter, self.operator_grid_filter):
            control.setToolTip('Current sender roster location; this does not identify the reported event location.')
        for control in (self.area_filter, self.traffic_type_filter, self.match_filter, self.operator_state_filter,
                        self.fema_region_filter, self.message_type_filter, self.message_status_filter):
            control.currentIndexChanged.connect(self._on_changed)
            control.currentIndexChanged.connect(self._commit)
        for key, control in (('sources', self.source_filter), ('topics', self.topic_filter)):
            signal = control.selectionChanged if operator_builder else control.currentIndexChanged
            if operator_builder:
                signal.connect(lambda key=key: self._facet_changed(key))
            signal.connect(self._on_changed); signal.connect(self._commit)
        self.period_filter.currentIndexChanged.connect(self._period_changed)
        self.period_filter.currentIndexChanged.connect(self._commit)
        for control in (self.search, self.from_call_filter, self.role_filter, self.operator_grid_filter):
            control.textChanged.connect(self._on_changed)
            control.editingFinished.connect(self._commit)
        for control in (self.message_group_filter, self.operator_group_filter):
            control.editTextChanged.connect(self._on_changed)
            control.activated.connect(self._commit)
            control.lineEdit().editingFinished.connect(self._commit)
        self.start_date_filter.dateChanged.connect(self._on_changed)
        self.end_date_filter.dateChanged.connect(self._on_changed)
        self.start_date_filter.dateChanged.connect(self._commit)
        self.end_date_filter.dateChanged.connect(self._commit)
        if operator_builder:
            self.trusted_only_filter.toggled.connect(self._on_changed)
            self.trusted_only_filter.toggled.connect(self._commit)
        self.identity_section.toggled.connect(self._queue_geometry)
        self.location_section.toggled.connect(self._queue_geometry)
        self.installEventFilter(self)
        self._sync_indicators()
        self._committed_values = deepcopy(self.values())
        self._queue_geometry()

    @staticmethod
    def _combo(label, data=None):
        combo = QComboBox(); combo.addItem(label, data)
        return combo

    @staticmethod
    def _editable_combo():
        combo = QComboBox(); combo.setEditable(True); combo.addItem('')
        return combo

    def _make_flow(self):
        widget = QWidget()
        widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = WrappingControlLayout(widget, alignment=Qt.AlignLeft, constrain_width=True,
                                       spacing=compact_disclosure_spacing(self))
        widget.installEventFilter(self)
        self._flows.append((widget, layout))
        return widget, layout

    def _add_field(self, flow, label, control):
        control.setAccessibleName(label); control.setMinimumWidth(0)
        control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        control.setMinimumHeight(control_height_for_font(control))
        if isinstance(control, QComboBox):
            control.setProperty('fio_no_auto_fit', True)
            control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            control.setMinimumContentsLength(0)
        field = ContentWidthContainer()
        layout = QVBoxLayout(field); layout.setContentsMargins(0, 0, 0, 0)
        caption = QLabel(label); caption.setBuddy(control)
        layout.addWidget(caption); layout.addWidget(control); flow.addWidget(field)
        self._field_entries.append((field, caption, control))
        return field

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Show, QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange, QEvent.LayoutRequest):
            self._queue_geometry()
        elif event.type() == QEvent.Resize and event.size().width() != event.oldSize().width():
            self._queue_geometry()
        return super().eventFilter(watched, event)

    def _queue_geometry(self, *_):
        if self._geometry_pending: return
        self._geometry_pending = True; self._geometry_timer.start(0)

    def _sync_geometry(self):
        self._geometry_pending = False
        spacing = compact_disclosure_spacing(self)
        for field, caption, control in self._field_entries:
            text = control.currentText() if isinstance(control, QComboBox) else (control.date().toString('yyyy-MM-dd') if isinstance(control, QDateEdit) else control.text())
            floor = caption.sizeHint().width()
            target = max(floor, control_width_for_text(control, text), control_width_for_text(control, '0' * 10))
            if self._operator_builder:
                target = max(floor, min(target, control_width_for_text(control, '0' * 24)))
            field.setContentWidth(target, floor)
        for widget, flow in self._flows:
            if flow.spacing() != spacing: flow.setSpacing(spacing)
            height = flow.heightForWidth(max(1, widget.width())) if not widget.isHidden() else 0
            if widget.minimumHeight() != height: widget.setMinimumHeight(height)

    def _period_changed(self, *_):
        key = self.period_filter.currentData()
        if key != 'restored':
            index = self.period_filter.findData('restored')
            if index >= 0: self.period_filter.removeItem(index)
            self.period_filter.setToolTip('Select the received-time window in UTC. Older records may use their stored event time.')
        custom = key == 'custom'
        self._start_field.setVisible(custom); self._end_field.setVisible(custom)
        if not custom: self.refresh_relative_period(emit=False)
        self._queue_geometry()
        self._on_changed()

    def refresh_relative_period(self, *, emit=False):
        key = self.period_filter.currentData()
        if key == 'restored':
            return
        durations = {'24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400}
        if key in durations:
            now = int(self._clock().timestamp()); self._relative_bounds = (now - durations[key], now)
        else:
            self._relative_bounds = ()
        if emit: self._on_changed()

    def validation_error(self):
        key = self.period_filter.currentData()
        if key is None: return 'Choose a received time frame.'
        if self.traffic_type_filter.currentData() not in ('Normal', 'Exercise'):
            return 'Choose Normal or Exercise traffic for this report.'
        if key == 'custom' and self.start_date_filter.date() > self.end_date_filter.date():
            return 'Choose an end date on or after the start date.'
        return ''

    def values(self):
        values = {'from_call': self.from_call_filter.text().strip().upper(),
                  'message_group': normalize_group_name(self.message_group_filter.currentText()),
                  'operator_group': normalize_group_name(self.operator_group_filter.currentText()),
                  'role': self.role_filter.text().strip(), 'match': self.match_filter.currentData(),
                  'search': self.search.text().strip(), 'traffic_type': self.traffic_type_filter.currentData()}
        if self.period_filter.currentData() == 'custom':
            start = self.start_date_filter.date(); end = self.end_date_filter.date().addDays(1)
            values['start_ts'] = int(dt.datetime(start.year(), start.month(), start.day(), tzinfo=dt.timezone.utc).timestamp())
            values['end_ts'] = int(dt.datetime(end.year(), end.month(), end.day(), tzinfo=dt.timezone.utc).timestamp())
        elif self._relative_bounds:
            values['start_ts'], values['end_ts'] = self._relative_bounds
        if self._operator_builder:
            values['trusted_only'] = self.trusted_only_filter.isChecked()
            for key, control in (('sources', self.source_filter), ('topics', self.topic_filter)):
                if key in self._explicit_facets or (control._options and not control.all_selected()):
                    values[key] = tuple(sorted(control.selected_values()))
        else:
            for key, control in (('source', self.source_filter), ('topic', self.topic_filter)):
                if control.currentData() not in (None, ''): values[key] = control.currentData()
        for key, control in (('area', self.area_filter),
                             ('operator_state', self.operator_state_filter), ('fema_region', self.fema_region_filter),
                             ('message_type', self.message_type_filter), ('status', self.message_status_filter)):
            if control.currentData() not in (None, ''): values[key] = control.currentData()
        if self.operator_grid_filter.text().strip(): values['operator_grid'] = self.operator_grid_filter.text().strip().upper()
        return values

    def set_applied(self, values):
        self._applied = deepcopy(dict(values or {})); self._sync_indicators()

    def set_values(self, values):
        """Restore a cached scope without querying or emitting scope signals."""
        values = dict(values or {})
        if values.get('status'):
            values['status'] = message_status_label(values['status'])
        if 'message_statuses' in values:
            values['message_statuses'] = message_status_choices(values['message_statuses'])
        start, end = values.get('start_ts'), values.get('end_ts')
        if (start is None) != (end is None):
            raise ValueError('A restored period needs both UTC bounds')
        self._suppress = True
        try:
            if start is None:
                self.period_filter.setCurrentIndex(0); self._relative_bounds = ()
            else:
                first = dt.datetime.fromtimestamp(start, dt.timezone.utc)
                last = dt.datetime.fromtimestamp(end, dt.timezone.utc)
                if first >= last:
                    raise ValueError('The restored period end must follow its start')
                if first.time() == dt.time() and last.time() == dt.time():
                    self.period_filter.setCurrentIndex(self.period_filter.findData('custom'))
                    self.start_date_filter.setDate(QDate(first.year, first.month, first.day))
                    through = last.date() - dt.timedelta(days=1)
                    self.end_date_filter.setDate(QDate(through.year, through.month, through.day))
                    self._relative_bounds = ()
                else:
                    index = self.period_filter.findData('restored')
                    if index < 0:
                        self.period_filter.addItem('Applied UTC period', 'restored')
                        index = self.period_filter.findData('restored')
                    self.period_filter.setItemData(index, f'{first.isoformat()} to {last.isoformat()}', Qt.ToolTipRole)
                    self.period_filter.setCurrentIndex(index)
                    self.period_filter.setToolTip(f'Applied UTC period: {first.isoformat()} to {last.isoformat()}')
                    self._relative_bounds = (start, end)
            self._start_field.setVisible(self.period_filter.currentData() == 'custom')
            self._end_field.setVisible(self.period_filter.currentData() == 'custom')
            self.from_call_filter.setText(values.get('from_call', ''))
            self.message_group_filter.setEditText(values.get('message_group', ''))
            self.operator_group_filter.setEditText(values.get('operator_group', ''))
            self.role_filter.setText(values.get('role', ''))
            self.search.setText(values.get('search', ''))
            self.operator_grid_filter.setText(values.get('operator_grid', ''))
            for key, control, default in (
                ('match', self.match_filter, 'all'), ('traffic_type', self.traffic_type_filter, 'Normal'),
                ('area', self.area_filter, None), ('operator_state', self.operator_state_filter, None),
                ('fema_region', self.fema_region_filter, None), ('message_type', self.message_type_filter, None),
                ('status', self.message_status_filter, None)):
                value = values.get(key, default)
                index = control.findData(value)
                if index < 0 and value is not None:
                    control.addItem(str(value) + ' (not in catalogue)', value)
                    index = control.findData(value)
                control.setCurrentIndex(max(0, index))
            if self._operator_builder:
                self.trusted_only_filter.setChecked(values.get('trusted_only', False))
                self._explicit_facets.clear()
                for key, control in (('sources', self.source_filter), ('topics', self.topic_filter)):
                    options = list(control._options)
                    if key in values:
                        selected = tuple(values[key]); self._explicit_facets.add(key)
                        known = {value for value, _ in options}
                        options.extend((value, value + ' (not in catalogue)') for value in selected if value not in known)
                        control.set_options(options, selected_values=selected, select_all_when_empty=False)
                    else:
                        control.set_options(options, selected_values=None, select_all_when_empty=True)
            else:
                for key, control in (('source', self.source_filter), ('topic', self.topic_filter)):
                    value = values.get(key)
                    index = control.findData(value)
                    if index < 0 and value is not None:
                        control.addItem(str(value) + ' (not in catalogue)', value)
                        index = control.findData(value)
                    control.setCurrentIndex(max(0, index))
        finally:
            self._suppress = False
        self._committed_values = deepcopy(self.values())
        self._sync_indicators(); self._queue_geometry()

    def _facet_changed(self, key):
        if not self._suppress:
            self._explicit_facets.discard(key)

    def _sync_indicators(self):
        draft = self.values()
        for section, keys in ((self.identity_section, ('from_call', 'message_group', 'operator_group', 'role')),
                              (self.location_section, ('operator_state', 'fema_region', 'operator_grid', 'message_type', 'status'))):
            count = sum(bool(self._applied.get(k)) for k in keys)
            check = keys + (('match',) if section is self.identity_section else ())
            def normalized(mapping, key): return mapping.get(key) or ('all' if key == 'match' else '')
            edited = any(normalized(draft, k) != normalized(self._applied, k) for k in check)
            section.setSummary(count, edited)

    def _on_changed(self, *_):
        if self._suppress: return
        self._sync_indicators(); self._queue_geometry(); self.changed.emit()

    def _commit(self, *_, force=False):
        if self._suppress: return
        current = self.values()
        if force or current != self._committed_values:
            self._committed_values = deepcopy(current)
            self.committed.emit()

    def set_catalog(self, catalog):
        """Publish cached worker-provided choices without changing current scope."""
        catalog = dict(catalog or {})
        def source_label(value):
            return (catalog.get('source_labels') or {}).get(str(value), message_source_label(value))
        if 'statuses' in catalog: catalog['statuses'] = message_status_choices(catalog['statuses'])
        for editor, key in ((self.from_call_filter, 'from_calls'), (self.role_filter, 'roles')):
            values = [str(v) for v in catalog.get(key, ()) if v]
            completer = QCompleter(values, editor); completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains); editor.setCompleter(completer)
        for control, key in ((self.message_group_filter, 'message_groups'), (self.operator_group_filter, 'operator_groups')):
            old = control.currentText(); blocker = QSignalBlocker(control)
            control.clear(); control.addItem(''); control.addItems([str(v) for v in catalog.get(key, ()) if v]); control.setEditText(old)
            del blocker
        if self._operator_builder:
            self.trusted_only_filter.setToolTip('Trust is unavailable in this roster; no senders will match.'
                if catalog.get('trust_available') is False else
                'Use the current operator roster. Unknown and untrusted senders are excluded.')
            for control, key in ((self.source_filter, 'sources'), (self.topic_filter, 'topics')):
                old = control.selected_values(); all_before = key not in self._explicit_facets and (control.all_selected() or not control._options)
                options = [(str(v), source_label(v) if key == 'sources' else str(v))
                           for v in catalog.get(key, ()) if v]
                known = {v for v, _ in options}
                options.extend((v, v + ' (not in catalogue)') for v in sorted(old - known))
                control.set_options(options, selected_values=None if all_before else sorted(old), select_all_when_empty=all_before)
        combo_catalog = [(self.area_filter,'areas','All reported areas'),
                (self.operator_state_filter,'operator_states','All operator states'),
                (self.fema_region_filter,'fema_regions','All FEMA regions'),
                (self.message_type_filter,'message_types','All message types'),
                (self.message_status_filter,'statuses','All message statuses')]
        if not self._operator_builder:
            combo_catalog[:0] = [(self.source_filter,'sources','All sources'), (self.topic_filter,'topics','All topics')]
        for control, key, all_label in combo_catalog:
            old = control.currentData()
            if key == 'statuses' and old is not None: old = message_status_label(old)
            blocker = QSignalBlocker(control)
            control.clear(); control.addItem(all_label, None)
            for value in catalog.get(key, ()):
                if not value: continue
                display = ('Not reported' if value == '__UNREPORTED__' else
                           source_label(value) if key == 'sources' else str(value))
                control.addItem(display, value)
            if old is not None and control.findData(old) < 0: control.addItem(str(old) + ' (not in catalogue)', old)
            control.setCurrentIndex(max(0, control.findData(old))); del blocker
        self._sync_indicators(); self._queue_geometry()

    def clear(self):
        """Stage a reset to the criteria-only initial state; do not run a query."""
        self._suppress = True
        try:
            for control in (self.period_filter, self.area_filter,
                            self.traffic_type_filter, self.match_filter, self.operator_state_filter,
                            self.fema_region_filter, self.message_type_filter, self.message_status_filter):
                control.setCurrentIndex(0)
            if self._operator_builder:
                self._explicit_facets.clear()
                self.source_filter._select_all(); self.topic_filter._select_all()
                self.trusted_only_filter.setChecked(False)
            else:
                self.source_filter.setCurrentIndex(0); self.topic_filter.setCurrentIndex(0)
            for control in (self.search, self.from_call_filter, self.role_filter, self.operator_grid_filter): control.clear()
            self.message_group_filter.setEditText(''); self.operator_group_filter.setEditText('')
            self._relative_bounds = (); self._start_field.hide(); self._end_field.hide()
        finally:
            self._suppress = False
        self._on_changed()
        self._commit(force=True)
