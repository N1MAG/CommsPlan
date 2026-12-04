"""Cached, staged editor for one HF net schedule entry.

The owner retains the row identity and merges only the returned patch. This
editor never loads configuration, commits a schedule or controls a radio.
"""
from __future__ import annotations

import math
import re
from copy import deepcopy
from collections.abc import Mapping
from collections import Counter

from freqinout.core.operating_group_frequency import (ensure_operating_group_frequency_keys, frequency_identity,
    format_frequency_mhz, normalize_frequency_hz, resolve_operating_group_frequency)

from PySide6.QtCore import Qt, QStringListModel
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QDialog, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QTabBar, QVBoxLayout, QWidget)

from freqinout.gui.current_page_stack import CurrentPageStack
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font, label_style


class NetEditorValidationError(ValueError):
    """A field error that can be revealed without losing the detached draft."""
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


class NetScheduleEditor(QDialog):
    """Edit detached row values; :meth:`patch` leaves untouched values out."""

    def __init__(self, row: Mapping, options: Mapping | None = None, parent=None, *, theme=None,
                 tuning_dialog_factory=None):
        super().__init__(parent)
        self._row = deepcopy(dict(row))
        self._new_row = not bool(self._row)
        self._options = deepcopy(dict(options or {}))
        raw_rows = [dict(item, _editor_saved_key=bool(str(item.get('operating_group_frequency_key') or '').strip()))
                    for item in self._options.get('group_frequency_rows', ()) if isinstance(item, Mapping)]
        self._group_frequency_rows = ensure_operating_group_frequency_keys(raw_rows)
        self._catalog_key_counts = Counter(str(item.get('operating_group_frequency_key') or '') for item in self._group_frequency_rows)
        self._catalog_identity_counts = Counter(frequency_identity(item) for item in self._group_frequency_rows)
        self._theme = dict(theme or active_app_theme())
        self._tuning_factory = tuning_dialog_factory
        self._tuning_value = deepcopy(self._row.get('fldigi_tuning_json', '{}'))
        self._tuning_changed = False
        self._loading = True
        self._changed = set()
        self._frequency_variant = None
        self._frequency_variant_invalidated = False
        self._frequency_variant_error = ''
        self._selecting_variant = False
        self._frequency_candidates = {}
        title_text = 'Add scheduled net' if self._new_row else 'Edit scheduled net'
        self.setWindowTitle(title_text)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 12, 20, 12)
        root.setSpacing(6)
        title = QLabel(title_text, self)
        title.setStyleSheet(label_style('text', self._theme, weight=700))
        root.addWidget(title)
        schedule_name = str(self._options.get('schedule_name') or '').strip()
        context = QLabel(f'Schedule: {schedule_name}' if schedule_name else 'Set when and how this net runs.', self)
        context.setTextFormat(Qt.PlainText)
        context.setWordWrap(True)
        root.addWidget(context)
        self.tabs = QTabBar(self)
        self.tabs.addTab('Schedule')
        self.tabs.addTab('Radio && modem')
        self.tabs.setAccessibleName('Scheduled net editor sections')
        root.addWidget(self.tabs)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setAccessibleName('Scheduled net fields')
        self.stack = CurrentPageStack()
        self.scroll.setWidget(self.stack)
        root.addWidget(self.scroll, 1)
        self._schedule_page()
        self._radio_page()
        self._validation_fields = {
            'net_name': self.net_name, 'day_utc': self.day,
            'start_utc': self.start, 'end_utc': self.end,
            'band': self.band, 'mode': self.mode, 'frequency': self.frequency,
            'early_checkin': self.early, 'fldigi_offset': self.fldigi_offset,
            'month_weeks': self.month_weeks, 'target_scope': self.scope,
            'target': self.target,
        }
        self.tabs.currentChanged.connect(self._switch)
        self.error_label = QLabel(self)
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.PlainText)
        self.error_label.hide()
        root.addWidget(self.error_label)
        footer = QHBoxLayout()
        note = QLabel('Returns to HF Nets without saving. Then choose Save Schedule to apply the row.', self)
        note.setWordWrap(True)
        footer.addWidget(note, 1)
        self.cancel_button = QPushButton('Cancel', self)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setStyleSheet(button_style('muted', self._theme))
        self.cancel_button.clicked.connect(self.reject)
        self.use_button = QPushButton('Add to schedule' if self._new_row else 'Apply changes', self)
        self.use_button.setDefault(True)
        self.use_button.setStyleSheet(button_style('eligible_primary', self._theme))
        self.use_button.clicked.connect(self._accept)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.use_button)
        root.addLayout(footer)
        self._loading = False
        self._baseline = self._values()
        self.resize(900, 560)

    def _page(self, title, description):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(8, 7, 8, 7)
        outer.setSpacing(7)
        heading = QLabel(title, page)
        heading.setStyleSheet(label_style('text', self._theme, weight=700))
        outer.addWidget(heading)
        hint = QLabel(description + (' Fields marked * are required across both sections.' if self._new_row else ''), page)
        hint.setWordWrap(True)
        outer.addWidget(hint)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        outer.addLayout(grid)
        outer.addStretch(1)
        self.stack.addWidget(page)
        return grid

    def _field(self, grid, pos, label, widget):
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        required = self._new_row and label in {'Net name', 'Start (UTC)', 'End (UTC)', 'Band', 'Mode', 'Frequency (MHz)'}
        caption = QLabel(label + (' *' if required else ''))
        caption.setBuddy(widget)
        widget.setAccessibleName(label)
        box.addWidget(caption)
        box.addWidget(widget)
        grid.addWidget(container, *pos)
        return widget

    def _mark(self, key):
        if not self._loading:
            if key in {'group_name', 'band', 'mode', 'frequency'} and not self._selecting_variant:
                if self._frequency_variant is not None:
                    self._frequency_variant_invalidated = True
                self._frequency_variant = None
                self._frequency_variant_error = ''
            self._changed.add(key)
            self.error_label.hide()

    def _text(self, key, value=''):
        control = QLineEdit(str(self._row.get(key, value) or ''))
        control.textChanged.connect(lambda _text, k=key: self._mark(k))
        return control

    def _combo(self, key, values, default='', *, editable=False):
        control = QComboBox()
        control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        control.setEditable(editable)
        for value in values:
            control.addItem(str(value), value)
        current = self._row.get(key, default)
        text = str(current if current is not None else '')
        idx = control.findText(text)
        if idx < 0:
            control.addItem(text, current)
            idx = control.count() - 1
        control.setCurrentIndex(idx)
        if editable:
            control.setEditText(text)
        control.currentTextChanged.connect(lambda _text, k=key: self._mark(k))
        return control

    def _schedule_page(self):
        grid = self._page('When and where', 'All times are UTC. Choose the operating group and schedule for this net.')
        self.net_name = self._field(grid, (0, 0), 'Net name', self._text('net_name'))
        self.group = self._field(grid, (0, 1), 'Operating group', self._combo('group_name', self._options.get('groups', ()), editable=True))
        self.day = self._field(grid, (1, 0), 'Day (UTC)', self._combo('day_utc', ('ALL', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'), 'ALL'))
        self.recurrence = self._field(grid, (1, 1), 'Recurrence', self._combo('recurrence', ('Weekly', 'Daily', 'Bi-Weekly', 'Periodic'), 'Weekly'))
        self.month_weeks = self._field(grid, (2, 0), 'Month weeks', self._text('month_weeks'))
        self.month_weeks.setPlaceholderText('For Periodic, e.g. 1, 3')
        self.early = self._field(grid, (2, 1), 'Early check-in (minutes)', self._combo('early_checkin', ('0', '5', '10', '15'), '0', editable=True))
        self.phase = QComboBox()
        self.phase.addItem('Even ISO weeks (offset 0)', 0)
        self.phase.addItem('Odd ISO weeks (offset 1)', 1)
        raw_phase = self._row.get('biweekly_offset_weeks', 0)
        try:
            idx = self.phase.findData(int(raw_phase))
        except (TypeError, ValueError):
            idx = -1
        if idx < 0:
            self.phase.addItem(f'Saved offset: {raw_phase}', raw_phase)
            idx = self.phase.count() - 1
        self.phase.setCurrentIndex(idx)
        self.phase.currentIndexChanged.connect(lambda _index: self._mark('biweekly_offset_weeks'))
        self._field(grid, (3, 0), 'Alternating week', self.phase)
        self.comment = self._field(grid, (3, 1), 'Comment', self._text('comment'))
        self.start = self._field(grid, (4, 0), 'Start (UTC)', self._text('start_utc'))
        self.end = self._field(grid, (4, 1), 'End (UTC)', self._text('end_utc'))
        self.recurrence.currentTextChanged.connect(self._update_recurrence)
        self._update_recurrence(self.recurrence.currentText())

    def _update_recurrence(self, value):
        self.month_weeks.setEnabled(value == 'Periodic')
        self.month_weeks.setToolTip('Available for Periodic recurrence; retained when disabled.')
        self.phase.setEnabled(value == 'Bi-Weekly')
        self.phase.setToolTip('Available for Bi-Weekly recurrence; retained when disabled.')

    def _radio_page(self):
        grid = self._page('Radio and modem', 'Settings apply at the scheduled change after you save the schedule.')
        self.scope = QComboBox()
        for text, value in (('Station', 'station'), ('Radio Profile', 'device_profile'), ('Operating Model', 'operating_profile')):
            self.scope.addItem(text, value)
        scope_value = self._row.get('target_scope') or 'station'
        index = self.scope.findData(scope_value)
        if index < 0:
            self.scope.addItem('Saved scope needs review', scope_value)
            index = self.scope.count()-1
        self.scope.setCurrentIndex(index)
        self._field(grid, (0, 0), 'Target scope', self.scope)
        self.target = QComboBox()
        self._field(grid, (0, 1), 'Target', self.target)
        self._fill_targets(scope_value, preserve=True)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        self.target.currentIndexChanged.connect(lambda _index: self._mark('target'))
        self.band = self._field(grid, (1, 0), 'Band', self._combo('band', self._options.get('bands', ()), editable=True))
        self.mode = self._field(grid, (1, 1), 'Mode', self._combo('mode', self._options.get('modes', ('JS8','Digi','Tri','SSB')), editable=True))
        self.frequency = self._field(grid, (2, 0), 'Frequency (MHz)', self._text('frequency'))
        self._suggestion_models = {}
        for key, control in (('band', self.band.lineEdit()), ('mode', self.mode.lineEdit()), ('frequency', self.frequency)):
            model = QStringListModel(control)
            completer = QCompleter(model, control)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            control.setCompleter(completer)
            self._suggestion_models[key] = model
        self.frequency.completer().activated[str].connect(self._select_frequency_variant)
        for control in (self.group, self.band, self.mode):
            control.currentTextChanged.connect(self._refresh_suggestions)
        self._refresh_suggestions()
        self.vfo = self._field(grid, (2, 1), 'VFO', self._combo('vfo', ('A','B'), 'A'))
        self.fldigi_mode = self._field(grid, (3, 0), 'FLDigi starting mode', self._combo('fldigi_mode', ('', *self._options.get('fldigi_modes', ())), editable=True))
        self.fldigi_offset = self._field(grid, (3, 1), 'FLDigi starting offset (Hz)', self._text('fldigi_offset'))
        self.tuning = QPushButton('Edit FLDigi tuning…')
        self.tuning.setAccessibleName('Edit FLDigi tuning preset')
        self.tuning.clicked.connect(self._edit_tuning)
        self._field(grid, (4, 0), 'FLDigi tuning preset', self.tuning)
        self.auto_tune = QCheckBox('Auto-tune at scheduled change')
        self.auto_tune.setAccessibleName('Auto-tune at scheduled change')
        self.auto_tune.setMinimumHeight(control_height_for_font(self.auto_tune, vertical_padding=6, floor=24))
        self.auto_tune.setChecked(str(self._row.get('auto_tune', False)).strip().lower() in {'1', 'true', 'yes', 'on'})
        self.auto_tune.toggled.connect(lambda _checked: self._mark('auto_tune'))
        grid.addWidget(self.auto_tune, 4, 1, Qt.AlignBottom)
        self.js8 = QComboBox()
        self.js8.addItem('Default / not specified', None)
        self.js8.addItem('No', False)
        self.js8.addItem('Yes', True)
        raw = self._row.get('tx_coordination_js8')
        self.js8.setCurrentIndex(0 if raw is None else 2 if str(raw).lower() in ('1', 'true', 'yes', 'on') else 1)
        self.js8.currentIndexChanged.connect(lambda _index: self._mark('tx_coordination_js8'))
        self._field(grid, (5, 0), 'JS8 participation', self.js8)
        applicability = self._options.get('js8_applicable')
        if applicability is None and 'primary_js8call_group' in self._row:
            applicability = not bool(str(self._row.get('primary_js8call_group') or '').strip())
        self.js8.setEnabled(applicability is True)
        explanation = ('Available for FLDigi nets when TX Coordination is enabled.' if applicability is True else
                       'Not applicable to a JS8 net; the saved choice is retained.' if applicability is False else
                       'Applicability is unavailable; the saved choice is retained.')
        self.js8.setToolTip(explanation)
        hint = QLabel(explanation)
        hint.setWordWrap(True)
        grid.addWidget(hint, 5, 1)

    def _refresh_suggestions(self, *_args):
        """Filter detached configured choices without rewriting operator input."""
        rows = self._group_frequency_rows
        rows = [row for row in rows if isinstance(row, Mapping)
                and str(row.get('group') or row.get('group_name') or '').strip().casefold()
                == self.group.currentText().strip().casefold()]
        band = self.band.currentText().strip().casefold()
        mode = self.mode.currentText().strip().casefold()
        band_rows = [row for row in rows if str(row.get('band') or '').strip().casefold() == band]
        mode_rows = [row for row in band_rows if str(row.get('mode') or '').strip().casefold() == mode]
        for key, subset in (('band', rows), ('mode', band_rows)):
            self._suggestion_models[key].setStringList(sorted({str(row.get(key) or '').strip()
                                                               for row in subset if row.get(key)}))
        frequencies = [row for row in mode_rows if normalize_frequency_hz(row.get('frequency')) is not None]
        counts = Counter(normalize_frequency_hz(row.get('frequency')) for row in frequencies)
        proposed = []
        for row in frequencies:
            hz = normalize_frequency_hz(row.get('frequency'))
            label = format_frequency_mhz(row.get('frequency'))
            if counts[hz] > 1:
                modem = str(row.get('fldigi_mode') or '').strip() or 'Mode not set'
                offset = str(row.get('fldigi_offset') or '').strip()
                label += f" · {modem} · {offset + ' Hz' if offset else 'Offset not set'}"
            proposed.append((label, row))
        labels = Counter(label.casefold() for label, _row in proposed)
        self._frequency_candidates = {}
        displayed = []
        for label, row in proposed:
            key = str(row.get('operating_group_frequency_key') or '').strip()
            identity = frequency_identity(row)
            if (not row.get('_editor_saved_key') or not key or self._catalog_key_counts[key] != 1
                    or self._catalog_identity_counts[identity] != 1 or labels[label.casefold()] != 1):
                label += ' · Needs review'
                self._frequency_candidates[label] = None
            else:
                self._frequency_candidates[label] = dict(row)
            if label not in displayed:
                displayed.append(label)
        self._suggestion_models['frequency'].setStringList(sorted(displayed))

    def _select_frequency_variant(self, label):
        """Only an explicit completer activation can bind a configured variant."""
        if label not in self._frequency_candidates:
            return
        variant = self._frequency_candidates[label]
        if variant is not None:
            resolved = resolve_operating_group_frequency(
                self._group_frequency_rows, group=self.group.currentText(), band=self.band.currentText(),
                mode=self.mode.currentText(), frequency_key=variant.get('operating_group_frequency_key'),
                frequency=variant.get('frequency'))
            if not resolved.resolved or resolved.row.get('operating_group_frequency_key') != variant.get('operating_group_frequency_key'):
                variant = None
        if variant is None:
            self._frequency_variant = None
            self._frequency_variant_error = 'This configured frequency is ambiguous; review the operating group before selecting it.'
            self.error_label.setText(self._frequency_variant_error)
            self.error_label.show()
            return
        self._selecting_variant = True
        try:
            self.frequency.setText(format_frequency_mhz(variant.get('frequency')))
            self.fldigi_mode.setEditText(str(variant.get('fldigi_mode') or ''))
            self.fldigi_offset.setText(str(variant.get('fldigi_offset') or ''))
            self._frequency_variant = dict(variant)
            self._frequency_variant_invalidated = False
            self._frequency_variant_error = ''
            self.error_label.hide()
        finally:
            self._selecting_variant = False

    def _fill_targets(self, scope, *, preserve=False):
        old = self.target.blockSignals(True)
        try:
            self.target.clear()
            self.target.setToolTip('')
            if scope == 'station':
                self.target.addItem('Station', None)
                self.target.setEnabled(False)
                return
            if scope not in {'device_profile', 'operating_profile'}:
                self.target.addItem('Saved target needs review', None)
                self.target.setEnabled(False)
                self.target.setToolTip('Choose a supported scope to update the target; saved values are retained until then.')
                return
            choices = self._options.get('targets', {})
            choices = choices.get(scope, ()) if isinstance(choices, Mapping) else ()
            for label, ident in choices:
                self.target.addItem(str(label), ident)
            key = 'target_device_profile_id' if scope == 'device_profile' else 'target_operating_profile_id'
            wanted = self._row.get(key) if preserve else None
            idx = self.target.findData(wanted) if wanted is not None else -1
            if wanted is not None and idx < 0:
                self.target.addItem(f'Saved target unavailable ({wanted})', wanted)
                idx = self.target.count()-1
            if idx < 0:
                self.target.insertItem(0, 'Choose target', None)
                idx = 0
            self.target.setCurrentIndex(idx)
            self.target.setEnabled(True)
        finally:
            self.target.blockSignals(old)

    def _scope_changed(self, _index):
        self._mark('target_scope')
        self._fill_targets(self.scope.currentData(), preserve=self.scope.currentData() == (self._row.get('target_scope') or 'station'))

    def _edit_tuning(self):
        if self._tuning_factory is None:
            # Parent integration imports this existing dialog on explicit action.
            from freqinout.gui.net_schedule_tab import FldigiTuningDialog
            factory = FldigiTuningDialog
        else:
            factory = self._tuning_factory
        dialog = factory(self._tuning_value, self)
        if dialog.exec() == QDialog.Accepted:
            self._tuning_value = deepcopy(getattr(dialog, 'result_json', self._tuning_value))
            self._tuning_changed = self._tuning_value != self._row.get('fldigi_tuning_json', '{}')

    def _switch(self, index):
        self.stack.setCurrentIndex(index)
        self.scroll.verticalScrollBar().setValue(0)
        self.stack.updateGeometry()

    def _values(self):
        return {'net_name':self.net_name.text(), 'group_name':self.group.currentText(),
                'day_utc':self.day.currentText(), 'recurrence':self.recurrence.currentText(),
                'month_weeks':self.month_weeks.text(), 'early_checkin':self.early.currentText(),
                'biweekly_offset_weeks':self.phase.currentData(), 'comment':self.comment.text(),
                'start_utc':self.start.text(), 'end_utc':self.end.text(), 'band':self.band.currentText(),
                'mode':self.mode.currentText(), 'frequency':self.frequency.text(), 'vfo':self.vfo.currentText(),
                'fldigi_mode':self.fldigi_mode.currentText(), 'fldigi_offset':self.fldigi_offset.text(),
                'auto_tune':self.auto_tune.isChecked(), 'tx_coordination_js8':self.js8.currentData(),
                'target_scope':self.scope.currentData(), 'target':self.target.currentData()}

    def patch(self):
        """Validate changed fields and return a detached partial row update."""
        if self._frequency_variant_error:
            raise NetEditorValidationError('frequency', self._frequency_variant_error)
        values = self._values()
        changed = {key for key in self._changed if values.get(key) != self._baseline.get(key)}
        included = set(values) if self._new_row else changed
        result = {key: values[key] for key in included if key not in {'target_scope', 'target'}}
        if 'net_name' in included and not values['net_name'].strip():
            raise NetEditorValidationError('net_name', 'Net name is required.')
        for key in ('start_utc', 'end_utc'):
            if key in included:
                match = re.fullmatch(r'(\d{1,2}):(\d{2})', values[key].strip())
                if not match or int(match[1]) > 23 or int(match[2]) > 59:
                    raise NetEditorValidationError(key, 'Enter UTC times as HH:MM.')
        if self._new_row and not values['band'].strip():
            raise NetEditorValidationError('band', 'Band is required in Radio & modem.')
        if self._new_row and not values['mode'].strip():
            raise NetEditorValidationError('mode', 'Mode is required in Radio & modem.')
        for key in ('band', 'mode'):
            choices = self._options.get('bands' if key == 'band' else 'modes', ())
            if key in included and choices and values[key] not in choices:
                raise NetEditorValidationError(key, f'Choose a supported {key} in Radio & modem.')
        if 'frequency' in included:
            try:
                frequency = float(values['frequency'].strip())
            except ValueError:
                frequency = float('nan')
            if not math.isfinite(frequency) or frequency <= 0:
                raise NetEditorValidationError('frequency', 'Enter a valid positive frequency in MHz in Radio & modem.')
        if 'early_checkin' in included:
            raw_early = values['early_checkin'].strip()
            try:
                early = int(raw_early) if raw_early.isdigit() else -1
            except ValueError:
                early = -1
            if not 0 <= early <= 1440:
                raise NetEditorValidationError('early_checkin', 'Early check-in must be between 0 and 1440 minutes.')
        if 'fldigi_offset' in changed and values['fldigi_offset'].strip() and not values['fldigi_offset'].strip().isdigit():
            raise NetEditorValidationError('fldigi_offset', 'FLDigi starting offset must be a whole number of hertz.')
        if {'day_utc', 'recurrence'} & included and values['recurrence'] == 'Periodic' and values['day_utc'] == 'ALL':
            raise NetEditorValidationError('day_utc', 'Periodic nets require a specific day.')
        if {'month_weeks', 'recurrence'} & included and values['recurrence'] == 'Periodic':
            parts = [part.strip() for part in values['month_weeks'].split(',')]
            if not parts or any(part not in {'1','2','3','4','5'} for part in parts):
                raise NetEditorValidationError('month_weeks', 'Enter month weeks from 1 to 5, separated by commas.')
        if self._new_row or {'target_scope', 'target'} & changed:
            scope = values['target_scope']
            if scope not in {'station', 'device_profile', 'operating_profile'}:
                raise NetEditorValidationError('target_scope', 'Choose a supported target scope.')
            if scope != 'station' and values['target'] is None:
                raise NetEditorValidationError('target', 'Choose a target for this scope.')
            result.update(target_scope=scope, target_device_profile_id=values['target'] if scope == 'device_profile' else None,
                          target_operating_profile_id=values['target'] if scope == 'operating_profile' else None)
        if self._frequency_variant_invalidated:
            result['operating_group_frequency_key'] = ''
        if self._frequency_variant is not None:
            result.update(frequency=values['frequency'],
                          operating_group_frequency_key=str(self._frequency_variant['operating_group_frequency_key']),
                          fldigi_mode=values['fldigi_mode'], fldigi_offset=values['fldigi_offset'])
        if self._tuning_changed:
            result['fldigi_tuning_json'] = deepcopy(self._tuning_value)
        return result

    def _accept(self):
        try:
            self.patch()
        except ValueError as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
            control = self._validation_fields.get(getattr(exc, 'field', ''))
            if control is not None:
                for index in range(self.stack.count()):
                    if self.stack.widget(index).isAncestorOf(control):
                        self.tabs.setCurrentIndex(index)
                        break
                self.scroll.ensureWidgetVisible(control)
                control.setFocus(Qt.OtherFocusReason)
            return
        self.accept()
