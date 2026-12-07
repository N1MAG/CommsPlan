"""Cache-only impact report scope controls."""
from __future__ import annotations

from freqinout.core.message_status import message_status_label, message_status_choices

from copy import deepcopy

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QInputDialog, QLabel, QMenu, QMessageBox, QPushButton

from freqinout.core.impact_report_categories import CATEGORIES
from freqinout.core.message_summary import normalize_message_source_family
from freqinout.core.report_keywords import parse_keywords
from freqinout.core.regional_intelligence import FEMA_REGIONS
from freqinout.gui.dropdown_checklist import DropdownChecklist
from freqinout.gui.intelligence_report_criteria import ReportCriteriaWidget


class ImpactReportCriteriaWidget(ReportCriteriaWidget):
    """Impact-specific presentation of the shared criteria, with no reads or I/O."""

    profileLoadRequested = Signal(str)
    profileSaveRequested = Signal(str, str)
    profileRenameRequested = Signal(str, str)
    profileDeleteRequested = Signal(str)

    def __init__(self, parent=None, *, clock=None):
        super().__init__(parent, clock=clock, operator_builder=True)
        self._state_explicit = False
        self._reported_regions_explicit = False; self._report_statuses_explicit = False
        self._profiles_busy = False
        self.profile_controls, profile_flow = self._make_flow()
        self.layout().insertWidget(0, self.profile_controls)
        self.profile_combo = QComboBox()
        self.profile_combo.addItem('Choose a saved profile…', '')
        self._add_field(profile_flow, 'Search profile', self.profile_combo)
        self.profile_load_button = QPushButton('Load')
        self.profile_load_button.setToolTip('Load this profile into filters; build or refresh separately.')
        self.profile_load_button.clicked.connect(self._request_profile_load)
        profile_flow.addWidget(self.profile_load_button)
        self.profile_save_button = QPushButton('Save…')
        self.profile_menu = QMenu(self.profile_save_button)
        self.profile_save_button.setMenu(self.profile_menu)
        self.profile_save_action = self.profile_menu.addAction('Save selected profile', self._request_profile_save)
        self.profile_save_as_action = self.profile_menu.addAction('Save as new profile…', self._request_profile_save_as)
        self.profile_rename_action = self.profile_menu.addAction('Rename selected profile…', self._request_profile_rename)
        self.profile_delete_action = self.profile_menu.addAction('Delete selected profile…', self._request_profile_delete)
        profile_flow.addWidget(self.profile_save_button)
        self.profile_combo.currentIndexChanged.connect(self._update_profile_actions)
        self._update_profile_actions()
        # Keep the keyword mode beside the search box and use the shared
        # responsive field layout for narrow and large-font windows.
        outer = self.layout()
        search_index = outer.indexOf(self.search)
        outer.removeWidget(self.search)
        self.keyword_controls, keyword_flow = self._make_flow()
        outer.insertWidget(search_index, self.keyword_controls)
        self.search.setPlaceholderText('Keywords…')
        keyword_help = ('Any keywords combines alternatives; All keywords narrows results to every term. '
                        'Put words in quotes to match a phrase.')
        self.search.setToolTip(keyword_help)
        self._add_field(keyword_flow, 'Keywords', self.search)
        self.keyword_match_filter = QComboBox()
        for label, value in (('Any keywords', 'any'), ('All keywords', 'all'), ('Exact phrase', 'literal')):
            self.keyword_match_filter.addItem(label, value)
        self.keyword_match_filter.setToolTip(keyword_help)
        self._add_field(keyword_flow, 'Keyword match', self.keyword_match_filter)
        self.keyword_hint = QLabel(); self.keyword_hint.setWordWrap(True)
        outer.insertWidget(search_index + 1, self.keyword_hint)
        self.keyword_match_filter.currentIndexChanged.connect(self._update_keyword_hint)
        self._update_keyword_hint()
        self.keyword_match_filter.currentIndexChanged.connect(self._on_changed)
        self.keyword_match_filter.currentIndexChanged.connect(self._commit)
        for field, caption, control in self._field_entries:
            if control is self.topic_filter:
                caption.setText('Report category'); control.setAccessibleName('Report category')
            elif control is self.area_filter:
                caption.setText('Reported region'); control.setAccessibleName('Reported region')
            elif control is self.traffic_type_filter:
                field.hide()
            elif control is self.message_status_filter:
                caption.setText('Inbox status'); control.setAccessibleName('Inbox status')
        # Keep the base's hidden combo as an inert compatibility detail: its
        # common-scope restore/catalog code expects QComboBox. The operator
        # interacts with the shared checklist in the same field.
        self.area_filter.currentIndexChanged.disconnect(self._on_changed)
        self.area_filter.currentIndexChanged.disconnect(self._commit)
        for index, (field, caption, control) in enumerate(self._field_entries):
            if control is self.area_filter:
                self.reported_regions_filter = DropdownChecklist('')
                self.reported_regions_filter.setAccessibleName('Reported region')
                self.reported_regions_filter.setMinimumWidth(0)
                field.layout().replaceWidget(control, self.reported_regions_filter)
                caption.setBuddy(self.reported_regions_filter)
                control.hide()
                self._field_entries[index] = (field, caption, self.reported_regions_filter)
                break
        self.reported_regions_filter.set_options([(region, self._region_label(region)) for region in sorted(FEMA_REGIONS)])
        self.reported_regions_filter._menu.actions()[0].triggered.connect(lambda: self._clear_explicit_all('_reported_regions_explicit'))
        for index, (field, caption, control) in enumerate(self._field_entries):
            if control is self.message_status_filter:
                self.message_statuses_filter = DropdownChecklist('')
                self.message_statuses_filter.setAccessibleName('Inbox status')
                self.message_statuses_filter.setMinimumWidth(0)
                field.layout().replaceWidget(control, self.message_statuses_filter)
                caption.setBuddy(self.message_statuses_filter)
                control.hide()
                self._field_entries[index] = (field, caption, self.message_statuses_filter)
                break
        self.message_status_filter.currentIndexChanged.disconnect(self._on_changed)
        self.message_status_filter.currentIndexChanged.disconnect(self._commit)
        self._message_status_explicit = False
        self.message_statuses_filter.selectionChanged.connect(self._message_status_changed)
        flow = self.main_controls.layout()
        self.reported_states_filter = DropdownChecklist('')
        self.states_field = self._add_field(flow, 'Reported states', self.reported_states_filter)
        self.states_field.hide()
        self.report_priority_filter = QComboBox()
        for label, value in (('All priorities', 'all'), ('Priority', 'priority'), ('Routine', 'routine')):
            self.report_priority_filter.addItem(label, value)
        self.report_priority_filter.setToolTip('All priorities includes unclassified reports. Priority includes Emergency, Urgent, Priority, Immediate and Flash.')
        self._add_field(flow, 'Priority', self.report_priority_filter)
        self.report_status_filter = DropdownChecklist('')
        self.report_status_filter.setToolTip('One status per report: any Red item makes it Red; otherwise any Yellow item makes it Yellow. Declared Priority/Emergency FLMSG, FLAMP and VarAC reports also match Red.')
        self.report_status_filter.set_options([(value, value.title()) for value in ('red', 'yellow', 'green')])
        self.report_status_filter._menu.actions()[0].triggered.connect(lambda: self._clear_explicit_all('_report_statuses_explicit'))
        self._add_field(flow, 'Condition status', self.report_status_filter)
        # Operator roster state is separate from the reported event location.
        for field, _caption, control in self._field_entries:
            if control is self.operator_state_filter:
                field.hide()
                break
        self.operator_states_filter = DropdownChecklist('')
        self.operator_states_field = self._add_field(self.location_controls.layout(), 'Operator states', self.operator_states_filter)
        self.operator_states_filter.setToolTip('Current sender roster states, limited by the selected operator FEMA region.')
        self.fema_region_filter.currentIndexChanged.disconnect(self._on_changed)
        self.fema_region_filter.currentIndexChanged.disconnect(self._commit)
        self.fema_region_filter.currentIndexChanged.connect(self._operator_region_changed)
        self.operator_states_filter.selectionChanged.connect(self._operator_states_changed)
        self._operator_states_explicit = False
        self._operator_region_changed()
        self.include_exercises_filter = QCheckBox('Include exercises, drills and tests')
        self.include_exercises_filter.setToolTip('Include separately labeled exercise, drill and test traffic alongside normal reports.')
        outer.addWidget(self.include_exercises_filter)
        self.reported_regions_filter.selectionChanged.connect(self._region_changed)
        self.reported_states_filter.selectionChanged.connect(self._states_changed)
        self.report_priority_filter.currentIndexChanged.connect(self._on_changed)
        self.report_priority_filter.currentIndexChanged.connect(self._commit)
        self.report_status_filter.selectionChanged.connect(self._report_status_changed)
        self.include_exercises_filter.toggled.connect(self._on_changed)
        self.include_exercises_filter.toggled.connect(self._commit)
        self.set_catalog({})
        self._committed_values = deepcopy(self.values()); self._queue_geometry()
        self.changed.connect(self._update_profile_validity)
        self._update_profile_validity()

    def _update_profile_validity(self):
        error = self.validation_error()
        self._profile_validation_error = error
        self.profile_save_button.setEnabled(not self._profiles_busy)
        self.profile_save_button.setToolTip(error or 'Save or manage search profiles.')
        self._update_profile_actions()

    def _update_profile_actions(self, *_):
        selected = bool(self.profile_combo.currentData()) and not self._profiles_busy
        self.profile_save_button.setEnabled(not self._profiles_busy and (selected or not getattr(self, '_profile_validation_error', True)))
        self.profile_combo.setEnabled(not self._profiles_busy)
        self.profile_load_button.setEnabled(selected)
        self.profile_save_action.setEnabled(selected and not getattr(self, '_profile_validation_error', True))
        self.profile_save_as_action.setEnabled(not self._profiles_busy and not getattr(self, '_profile_validation_error', True))
        self.profile_rename_action.setEnabled(selected); self.profile_delete_action.setEnabled(selected)

    def set_profiles_busy(self, busy):
        self._profiles_busy = bool(busy)
        self._update_profile_actions()
        self._update_profile_validity()

    def set_search_profiles(self, records, selected_id=''):
        """Replace cached choices; no selection performs a load or I/O."""
        with QSignalBlocker(self.profile_combo):
            self.profile_combo.clear(); self.profile_combo.addItem('Choose a saved profile…', '')
            for record in records or ():
                identity = str(record.get('id') or '')
                name = str(record.get('name') or '')
                if identity and name: self.profile_combo.addItem(name, identity)
            self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(str(selected_id or ''))))
        self._update_profile_actions(); self._queue_geometry()

    def profile_snapshot(self):
        return {'filters': deepcopy(self.values()), 'search': self.search.text().strip(),
                'period': self.period_filter.currentData()}

    def apply_profile(self, record):
        """Stage cached criteria; rolling periods are anchored at load time."""
        profile = dict(record.get('profile') or {})
        period = profile.get('period')
        if period not in (None, '24h', '7d', '30d', 'custom', 'restored'):
            raise ValueError('Choose a valid saved time frame')
        filters = deepcopy(dict(profile.get('filters') or {}))
        filters['search'] = str(profile.get('search') or '')
        with QSignalBlocker(self):
            self.set_values(filters)
            self._suppress = True
            try:
                if period in ('24h', '7d', '30d'):
                    self.period_filter.setCurrentIndex(self.period_filter.findData(period))
            finally:
                self._suppress = False
        self._on_changed(); self._commit(force=True)

    def _request_profile_load(self):
        identity = self.profile_combo.currentData()
        if identity: self.profileLoadRequested.emit(identity)

    def _request_profile_save(self):
        identity = self.profile_combo.currentData()
        if identity: self.profileSaveRequested.emit(identity, self.profile_combo.currentText())

    def _request_profile_save_as(self):
        name, accepted = QInputDialog.getText(self, 'Save search profile', 'Profile name:')
        if accepted and name.strip(): self.profileSaveRequested.emit('', name.strip())

    def _request_profile_rename(self):
        identity = self.profile_combo.currentData()
        if not identity: return
        name, accepted = QInputDialog.getText(self, 'Rename search profile', 'Profile name:', text=self.profile_combo.currentText())
        if accepted and name.strip(): self.profileRenameRequested.emit(identity, name.strip())

    def _request_profile_delete(self):
        identity = self.profile_combo.currentData()
        if identity and QMessageBox.question(self, 'Delete search profile',
                f'Delete the search profile “{self.profile_combo.currentText()}”?',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.profileDeleteRequested.emit(identity)

    def _update_keyword_hint(self, *_):
        hints = {
            'any': 'Any: Fire Elkhorn matches either keyword. Use quotes for a phrase.',
            'all': 'All: Fire Elkhorn requires both keywords, in any order. Use quotes for a phrase.',
            'literal': 'Exact phrase: matches the words together, in the same order; quotes are optional.',
        }
        self.keyword_hint.setText(hints[self.keyword_match_filter.currentData()])

    def _region_changed(self, *_):
        if not self._suppress:
            self._reported_regions_explicit = not self.reported_regions_filter.all_selected()
        regions = self.reported_regions_filter.selected_values()
        all_regions = self.reported_regions_filter.all_selected()
        available = set().union(*(set(FEMA_REGIONS[region]) for region in regions)) if regions else set()
        previous = self.reported_states_filter.selected_values()
        explicit = self._state_explicit
        self.states_field.setVisible(bool(regions) and (not all_regions or explicit))
        with QSignalBlocker(self.reported_states_filter):
            self.reported_states_filter.set_options(
                [(state, state) for state in sorted(available)],
                selected_values=sorted(previous & available) if explicit else None,
                select_all_when_empty=not explicit)
        self._state_explicit = explicit and bool(regions)
        self._queue_geometry()
        self._on_changed(); self._commit()

    def _operator_region_changed(self, *_):
        region = self.fema_region_filter.currentData()
        available = set(FEMA_REGIONS.get(region, ())) if region else set().union(*(set(states) for states in FEMA_REGIONS.values()))
        previous = self.operator_states_filter.selected_values()
        explicit = self._operator_states_explicit
        with QSignalBlocker(self.operator_states_filter):
            self.operator_states_filter.set_options(
                [(state, state) for state in sorted(available)],
                selected_values=sorted(previous & available) if explicit else None,
                select_all_when_empty=not explicit)
        self._queue_geometry(); self._on_changed(); self._commit()

    def _operator_states_changed(self):
        if self._suppress: return
        self._operator_states_explicit = not self.operator_states_filter.all_selected()
        self._on_changed(); self._commit()

    def _clear_explicit_all(self, attribute):
        # Selecting All is meaningful even when all known checkboxes are
        # already checked: it also includes unknown/unreported values.
        if not self._suppress and getattr(self, attribute):
            setattr(self, attribute, False)
            control = self.reported_regions_filter if attribute == '_reported_regions_explicit' else self.report_status_filter
            control.refresh_text()
            self._on_changed(); self._commit()

    def _report_status_changed(self):
        if self._suppress: return
        self._report_statuses_explicit = not self.report_status_filter.all_selected()
        self._on_changed(); self._commit()

    def _message_status_changed(self):
        if self._suppress: return
        self._message_status_explicit = not self.message_statuses_filter.all_selected()
        self._on_changed(); self._commit()

    def _states_changed(self):
        if self._suppress: return
        self._state_explicit = not self.reported_states_filter.all_selected()
        self._on_changed(); self._commit()

    def values(self):
        values = super().values()
        values['keyword_match'] = self.keyword_match_filter.currentData() if hasattr(self, 'keyword_match_filter') else 'any'
        values['report_mode'] = True
        values['include_exercises'] = bool(getattr(self, 'include_exercises_filter', None) and self.include_exercises_filter.isChecked())
        values['report_priority'] = self.report_priority_filter.currentData() if hasattr(self, 'report_priority_filter') else 'all'
        status = getattr(self, 'report_status_filter', None)
        if status and (getattr(self, '_report_statuses_explicit', False) or not status.all_selected()):
            values['report_statuses'] = tuple(sorted(status.selected_values()))
        if 'topics' in values: values['report_categories'] = values.pop('topics')
        values.pop('topic', None); values.pop('traffic_type', None); values.pop('operator_state', None); values.pop('status', None)
        message_statuses = getattr(self, 'message_statuses_filter', None)
        if message_statuses and self._message_status_explicit:
            values['message_statuses'] = tuple(sorted(message_statuses.selected_values()))
        operator_states = getattr(self, 'operator_states_filter', None)
        if operator_states and self._operator_states_explicit:
            values['operator_states'] = tuple(sorted(operator_states.selected_values()))
        values.pop('area', None)
        regions = getattr(self, 'reported_regions_filter', None)
        if regions and (getattr(self, '_reported_regions_explicit', False) or not regions.all_selected()):
            values['reported_regions'] = tuple(sorted(regions.selected_values()))
        states = getattr(self, 'reported_states_filter', None)
        if states and getattr(self, '_state_explicit', False):
            values['reported_states'] = tuple(sorted(states.selected_values()))
        return values

    def validation_error(self):
        error = super().validation_error()
        if error: return error
        try:
            parse_keywords(self.search.text().strip(), self.keyword_match_filter.currentData())
        except ValueError as exc:
            return str(exc)
        return ''

    def set_catalog(self, catalog):
        catalog = dict(catalog or {})
        sources = catalog.get('reporting_sources', catalog.get('sources', ()))
        catalog['sources'] = tuple(sorted({normalize_message_source_family(v) for v in sources if v}))
        catalog['topics'] = tuple(catalog.get('report_categories') or CATEGORIES)
        # Region choices come from the fixed FEMA mapping, not reported-area catalog values.
        catalog['areas'] = tuple(sorted(FEMA_REGIONS))
        super().set_catalog(catalog)
        if hasattr(self, 'message_statuses_filter'):
            checklist = self.message_statuses_filter
            selected = checklist.selected_values()
            options = [(str(self.message_status_filter.itemData(i)), self.message_status_filter.itemText(i))
                       for i in range(1, self.message_status_filter.count()) if self.message_status_filter.itemData(i) is not None]
            known = {value for value, _ in options}
            options.extend((value, value + ' (not in catalogue)') for value in sorted(selected - known))
            with QSignalBlocker(checklist):
                checklist.set_options(options, selected_values=sorted(selected) if self._message_status_explicit else None,
                                      select_all_when_empty=not self._message_status_explicit)

    @staticmethod
    def _region_label(region):
        return f'Region {int(region.removeprefix("R"))}'

    def _sync_indicators(self):
        super()._sync_indicators()
        if not hasattr(self, 'include_exercises_filter'): return
        keys = ('operator_states', 'fema_region', 'operator_grid', 'message_type', 'message_statuses')
        draft = self.values()
        multi_keys = {'operator_states', 'message_statuses'}
        count = sum((key in self._applied if key in multi_keys else bool(self._applied.get(key))) for key in keys)
        edited = any(((key in draft) != (key in self._applied) or
                      tuple(sorted(draft.get(key, ()))) != tuple(sorted(self._applied.get(key, ()))))
                     if key in multi_keys else (draft.get(key) or '') != (self._applied.get(key) or '')
                     for key in keys)
        self.location_section.setSummary(count, edited)

    def set_values(self, values):
        values = dict(values or {})
        if values.get('status'):
            values['status'] = message_status_label(values['status'])
        if 'message_statuses' in values:
            values['message_statuses'] = message_status_choices(values['message_statuses'])
        regions = values.get('reported_regions')
        if regions is None and values.get('reported_region'):
            regions = (values['reported_region'],)
        if regions is not None and not set(regions).issubset(FEMA_REGIONS):
            raise ValueError('Choose valid reported regions')
        states = values.get('reported_states')
        allowed_regions = set(FEMA_REGIONS) if regions is None else set(regions)
        allowed_states = set().union(*(set(FEMA_REGIONS[region]) for region in allowed_regions)) if allowed_regions else set()
        if states is not None and not set(states).issubset(allowed_states):
            raise ValueError('Reported states must belong to the selected regions')
        statuses = values.get('report_statuses')
        if statuses is None and values.get('report_status', 'all') != 'all':
            statuses = (values['report_status'],)
        if statuses is not None and not set(statuses).issubset({'red', 'yellow', 'green'}):
            raise ValueError('Choose valid condition statuses')
        operator_states = values.get('operator_states')
        if operator_states is None and values.get('operator_state'):
            operator_states = (values['operator_state'],)
        operator_region = values.get('fema_region')
        operator_allowed = set(FEMA_REGIONS.get(operator_region, ())) if operator_region else set().union(*(set(items) for items in FEMA_REGIONS.values()))
        if operator_states is not None and not set(operator_states).issubset(operator_allowed):
            raise ValueError('Operator states must belong to the selected operator FEMA region')
        message_statuses = values.get('message_statuses')
        if message_statuses is None and values.get('status'):
            message_statuses = (values['status'],)
        mode = values.get('keyword_match', 'literal')
        if mode not in ('any', 'all', 'literal'): raise ValueError('Choose a valid keyword match mode')
        base = dict(values)
        if 'report_categories' in values: base['topics'] = values['report_categories']
        base.pop('area', None); base.pop('operator_state', None); base.pop('status', None)
        # The base restores UTC bounds and common fields while suppressing its signals.
        super().set_values(base)
        self._suppress = True
        try:
            self._message_status_explicit = message_statuses is not None
            if message_statuses is not None:
                options = list(self.message_statuses_filter._options)
                known = {value for value, _ in options}
                options.extend((value, value + ' (not in catalogue)') for value in message_statuses if value not in known)
                self.message_statuses_filter.set_options(options, selected_values=message_statuses, select_all_when_empty=False)
            else:
                self.message_statuses_filter._select_all()
            self._operator_states_explicit = False
            self._operator_region_changed()
            if operator_states is not None:
                self.operator_states_filter.set_selected_values(operator_states)
                self._operator_states_explicit = True
            self._state_explicit = False
            self._reported_regions_explicit = regions is not None
            self._report_statuses_explicit = statuses is not None
            self.reported_regions_filter.set_selected_values(sorted(FEMA_REGIONS) if regions is None else regions)
            self._region_changed()
            if states is not None:
                self.reported_states_filter.set_selected_values(states)
                self._state_explicit = True
                self.states_field.setVisible(bool(allowed_regions))
            self.keyword_match_filter.setCurrentIndex(self.keyword_match_filter.findData(mode))
            self.report_priority_filter.setCurrentIndex(max(0, self.report_priority_filter.findData(values.get('report_priority', 'all'))))
            self.report_status_filter.set_selected_values(('red', 'yellow', 'green') if statuses is None else statuses)
            self.include_exercises_filter.setChecked(bool(values.get('include_exercises', False)))
        finally:
            self._suppress = False
        for explicit, control in ((self._reported_regions_explicit, self.reported_regions_filter),
                                  (self._report_statuses_explicit, self.report_status_filter)):
            control.refresh_text()
            if explicit and control.all_selected():
                control.setText('All known'); control.setToolTip('All known values only; unreported values are excluded.')
        self._committed_values = deepcopy(self.values()); self._sync_indicators(); self._queue_geometry()
        self._update_profile_validity()

    def clear(self):
        with QSignalBlocker(self):
            super().clear()
            self._suppress = True
            try:
                self.keyword_match_filter.setCurrentIndex(0)
                self.report_priority_filter.setCurrentIndex(0); self.report_status_filter._select_all()
                self._message_status_explicit = False; self.message_statuses_filter._select_all()
                self._operator_states_explicit = False; self._operator_region_changed()
                self._state_explicit = False; self._reported_regions_explicit = False; self._report_statuses_explicit = False
                self.reported_regions_filter._select_all()
                self.include_exercises_filter.setChecked(False); self._region_changed()
            finally:
                self._suppress = False
        self._on_changed(); self._commit(force=True)
