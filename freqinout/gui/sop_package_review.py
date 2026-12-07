"""Cached review of a portable SOP package; no import or persistence."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                               QSplitter, QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from freqinout.gui.theme import active_app_theme, button_style, label_style


_ROLE_LABELS = {'member':'Member', 'alternate':'Alternate', 'hub':'Hub', 's2':'S2',
                'local_liaison':'Local liaison', 'unresolved':'Needs review'}
_CADENCE_LABELS = {'manual':'As needed · operator initiated', 'on_entry':'On entry to applicable condition',
                   'weekly':'Weekly · local day and time need review', 'daily':'Daily · local time needs review',
                   'linked_occurrence':'Linked to a local occurrence · binding needs review'}
_FIELD_LABELS = {'sop_start_utc':'Procedure start (UTC)', 'window_hours':'Window (hours)',
    'frequency':'Frequency', 'band':'Band', 'software':'Software', 'mode':'Mode',
    'daily_start_utc':'Daily start (UTC)', 'daily_end_utc':'Daily end (UTC)',
    'duration_minutes':'Duration (minutes)', 'interval_hours':'Interval (hours)',
    'interval_minutes':'Interval (minutes)', 'interval_phase_minutes':'Interval phase (minutes)',
    'enabled':'Previously enabled', 'schedule_applied':'Previously included in schedule',
    'conflict_policy':'Conflict policy', 'sort_order':'Original order', 'day_utc':'Day (UTC)',
    'recurrence':'Recurrence', 'biweekly_offset_weeks':'Alternating-week offset',
    'month_weeks':'Month weeks', 'condition_levels':'Original condition levels', 'vfo':'VFO',
    'start_utc':'Start (UTC)', 'end_utc':'End (UTC)'}


def _html(value):
    return escape(str(value if value is not None else '')).replace('\n', '<br>')


def _plain(value):
    if isinstance(value, (list, tuple)):
        return ', '.join(str(item) for item in value)
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    return str(value if value is not None else 'Not recorded')


def _section(title, value):
    return f'<p><b>{_html(title)}</b><br>{_html(value)}</p>'


def _fields(value):
    if not isinstance(value, Mapping) or not value:
        return 'Not recorded'
    return '\n'.join(f'{_FIELD_LABELS.get(str(key), str(key).replace("_", " ").title())}: {_plain(item)}'
                     for key, item in value.items())


class SOPPackageReview(QDialog):
    """Render already-validated detached data and request owner-managed actions."""

    foundation_requested = Signal()
    save_requested = Signal()
    export_requested = Signal()
    draft_selected = Signal(str)

    def __init__(self, parent=None, theme=None):
        super().__init__(parent)
        self._theme = dict(theme or active_app_theme())
        self._document = {}
        self._busy = False
        self._loading = True
        self._readonly = False
        self.setWindowTitle('Review procedure package')
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 12, 18, 12)
        outer.setSpacing(6)
        title = QLabel('Review procedure package', self)
        title.setStyleSheet(label_style('text', self._theme, weight=700))
        outer.addWidget(title)
        description = QLabel('Import creates inactive drafts; existing procedures stay unchanged.', self)
        description.setWordWrap(True)
        outer.addWidget(description)
        binding = QLabel('Local bindings are unreviewed and unresolved. Review local times, groups, contacts and routes before use.', self)
        binding.setWordWrap(True)
        outer.addWidget(binding)
        self.draft_combo = QComboBox(self)
        self.draft_combo.setAccessibleName('Saved inactive procedure drafts')
        self.draft_combo.currentIndexChanged.connect(self._draft_changed)
        self.draft_combo.hide()
        outer.addWidget(self.draft_combo)
        self.status_label = QLabel('Loading package…', self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.actions = QTreeWidget(self.splitter)
        self.actions.setHeaderLabels(['Procedures and actions'])
        self.actions.setAccessibleName('Procedure actions')
        self.actions.setWordWrap(True)
        self.actions.setUniformRowHeights(False)
        self.actions.currentItemChanged.connect(self._selected)
        self.details = QTextBrowser(self.splitter)
        self.details.setAccessibleName('Selected procedure or action details')
        self.details.setOpenLinks(False)
        self.details.setOpenExternalLinks(False)
        self.splitter.addWidget(self.actions)
        self.splitter.addWidget(self.details)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        outer.addWidget(self.splitter, 1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.export_button = QPushButton('Export JSON…', self)
        self.export_button.clicked.connect(self.export_requested.emit)
        self.cancel_button = QPushButton('Cancel', self)
        self.cancel_button.setStyleSheet(button_style('muted', self._theme))
        self.cancel_button.clicked.connect(self.reject)
        self.save_button = QPushButton('Save inactive drafts', self)
        self.save_button.setStyleSheet(button_style('eligible_primary', self._theme))
        self.save_button.clicked.connect(self.save_requested.emit)
        self.foundation_button = QPushButton('Use as SOP foundation…', self)
        self.foundation_button.clicked.connect(self.foundation_requested.emit)
        footer.addWidget(self.foundation_button)
        footer.addWidget(self.export_button)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.save_button)
        outer.addLayout(footer)
        self.resize(900, 560)
        self._sync()

    def set_loading(self, text):
        self._loading = True
        self.status_label.setText(str(text or 'Loading package…'))
        self._sync()

    def set_review(self, document, status='', readonly=False):
        incoming = dict(document or {})
        unchanged = bool(self._document) and incoming == self._document
        self._document = deepcopy(incoming)
        self._loading = False
        self._readonly = bool(readonly)
        self.status_label.setText(str(status or ('Saved inactive draft' if readonly else 'Review each procedure and action before saving.')))
        if unchanged:
            self._sync()
            return
        self.actions.clear()
        first = None
        for procedure_index, procedure in enumerate(self._document.get('procedures', ())):
            if not isinstance(procedure, Mapping):
                continue
            name = str(procedure.get('name') or 'Procedure')
            action_rows = procedure.get('actions') or ()
            parent = QTreeWidgetItem([f'{name} · {len(action_rows)} actions'])
            parent.setToolTip(0, '<p>' + escape(name) + '</p>')
            parent.setData(0, Qt.UserRole, ('procedure', procedure_index))
            self.actions.addTopLevelItem(parent)
            for action_index, action in enumerate(action_rows):
                if not isinstance(action, Mapping):
                    continue
                text = str(action.get('title') or 'Action')
                child = QTreeWidgetItem([text])
                child.setToolTip(0, '<p>' + escape(text) + '</p>')
                child.setData(0, Qt.UserRole, ('action', procedure_index, action_index))
                parent.addChild(child)
                if first is None:
                    first = child
            parent.setExpanded(True)
            if first is None:
                first = parent
        if first is not None:
            self.actions.setCurrentItem(first)
            self.actions.verticalScrollBar().setValue(0)
        else:
            self.details.setPlainText('No procedures are available to review.')
        self._sync()

    def set_drafts(self, drafts):
        old = self.draft_combo.blockSignals(True)
        try:
            self.draft_combo.clear()
            self.draft_combo.addItem('Choose a saved inactive draft…', '')
            for item in drafts or ():
                if isinstance(item, Mapping):
                    ident = item.get('draft_id', item.get('id', item.get('value', '')))
                    label = item.get('label', item.get('name', 'Inactive draft'))
                    if ident not in ('', None):
                        self.draft_combo.addItem(str(label), str(ident))
        finally:
            self.draft_combo.blockSignals(old)
        self.draft_combo.setVisible(self.draft_combo.count() > 1)
        self._sync()

    def _draft_changed(self, _index):
        value = self.draft_combo.currentData()
        if value and not self._busy:
            self.draft_selected.emit(str(value))

    def set_busy(self, busy):
        self._busy = bool(busy)
        self._sync()

    def _sync(self):
        self.foundation_button.setEnabled(bool(self._document) and not self._busy and not self._loading)
        self.save_button.setVisible(not self._readonly)
        self.save_button.setEnabled(not self._busy and not self._loading and bool(self._document))
        self.export_button.setVisible(self._readonly)
        self.export_button.setEnabled(not self._busy and not self._loading and bool(self._document))
        self.cancel_button.setText('Close' if self._readonly else 'Cancel')
        self.cancel_button.setEnabled(not self._busy)
        self.draft_combo.setEnabled(not self._busy)
        self.splitter.setEnabled(not self._busy)

    def reject(self):
        if not self._busy:
            super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)

    def _selected(self, item, _previous):
        payload = item.data(0, Qt.UserRole) if item else None
        if not payload:
            self.details.setPlainText('Select a procedure or action to review.')
            return
        procedure = self._document['procedures'][payload[1]]
        if payload[0] == 'procedure':
            sections = [f'<h3>{_html(procedure.get("name") or "Procedure")}</h3>',
                        _section('Summary', procedure.get('summary') or 'No summary was included.'),
                        _section('Actions', str(len(procedure.get('actions') or ()))),
                        _section('Local bindings', 'Unreviewed and unresolved. No radio, route or contact has been selected.'),
                        _section('Common instructions', self._document.get('common_instructions', ''))]
        else:
            action = procedure['actions'][payload[2]]
            levels = action.get('condition_levels', 'ALL')
            level_text = 'All levels' if levels == 'ALL' else _plain(levels)
            roles = ', '.join(_ROLE_LABELS.get(str(role), str(role).replace('_', ' ').title())
                              for role in action.get('responsibilities', ())) or 'Needs review'
            cadence = action.get('cadence') or {}
            kind = cadence.get('kind') if isinstance(cadence, Mapping) else ''
            cadence_text = _CADENCE_LABELS.get(kind, 'Needs review')
            if isinstance(cadence, Mapping) and cadence.get('weekday_count') == 2:
                cadence_text = 'Twice weekly · local days and time need review'
            sections = [f'<h3>{_html(action.get("title") or "Action")}</h3>',
                        f'<p>{_html(procedure.get("name") or "Procedure")}</p>',
                        _section('Purpose', action.get('purpose', '')),
                        f'<p><b>Responsibility</b> · {_html(roles)}<br><b>Levels</b> · {_html(level_text)}<br><b>Cadence</b> · {_html(cadence_text)}</p>',
                        _section('Instructions', action.get('instructions', '')),
                        _section('Completion', action.get('completion_text', '')),
                        _section('Local bindings', 'Unreviewed and unresolved. No radio, route or contact has been selected.'),
                        _section('Common instructions', self._document.get('common_instructions', ''))]
            legacy = self._document.get('legacy_review') or {}
            if isinstance(legacy, Mapping):
                original = next((entry for entry in legacy.get('actions', ())
                                 if isinstance(entry, Mapping) and entry.get('key') == action.get('key')), None)
                if original is not None:
                    sections.append(_section('Legacy action · review only',
                        'Original action key: ' + str(original.get('original_action_key') or 'Not recorded') +
                        '\nOriginal description: ' + str(original.get('original_description') or 'Not recorded') +
                        '\nOriginal condition levels: ' + _plain(original.get('condition_levels')) +
                        '\n' + _fields(original.get('timing'))))
                if legacy.get('profile_timing'):
                    sections.append(_section('Legacy procedure timing · review only', _fields(legacy['profile_timing'])))
                if legacy.get('layers'):
                    sections.append(_section('Legacy schedule proposals · review only',
                        '\n\n'.join(f'Proposal {index}:\n{_fields(layer)}' for index, layer in enumerate(legacy['layers'], 1))))
        self.details.setHtml(''.join(sections))
        self.details.verticalScrollBar().setValue(0)
