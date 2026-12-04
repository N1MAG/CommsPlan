"""Cache-only Local Net occurrence selection for SOP setup."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from freqinout.gui.theme import (active_app_theme, apply_text_size_accessibility_guards,
                                 button_style, label_style)


def _text(value):
    return str(value or '').strip()


def _utc_time(value):
    value = _text(value)
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)
    except ValueError:
        return None


def _when(start_value, end_value):
    start, end = _utc_time(start_value), _utc_time(end_value)
    if start and end:
        first = f'{start.day} {start:%b %Y %H:%M}'
        last = (f'{end:%H:%M}' if start.date() == end.date()
                else f'{end.day} {end:%b %Y %H:%M}')
        return f'{first}–{last} UTC'
    if start or end:
        value = start or end
        return f'{value.day} {value:%b %Y %H:%M} UTC'
    # Preserve unparseable worker text as evidence without inventing a time.
    return ' – '.join(part for part in (_text(start_value), _text(end_value)) if part)


def _description(item):
    """Describe the supplied occurrence without interpreting its source identity."""
    name = _text(item.get('name')) or 'Unnamed Local Net'
    when = _when(item.get('start_utc'), item.get('end_utc'))
    zone = _text(item.get('timezone'))
    where = _text(item.get('where_text'))
    return ' · '.join(part for part in (name, when, zone, where) if part)


class SOPLocalNetChoice(QWidget):
    """Choose an exact worker-supplied occurrence; the caller owns all I/O."""

    reference_changed = Signal(str)
    search_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._reference = ''
        self._items = []
        self._resolved = {}
        self._warnings = []
        self._warning_page = 0
        self._geometry_pending = False
        self._geometry_width = -1
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self.selected_label = self._label('No Local Net selected.', 'text')
        self._root.addWidget(self.selected_label)
        self.search_label = self._label('Find a Local Net occurrence', 'text')
        self._root.addWidget(self.search_label)
        row = QHBoxLayout()
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText('Local Net name or group')
        self.search_input.setAccessibleName('Local Net name or group')
        self.search_button = QPushButton('Search', self)
        row.addWidget(self.search_input, 1)
        row.addWidget(self.search_button)
        self._root.addLayout(row)
        self.choices = QComboBox(self)
        self.choices.setAccessibleName('Local Net occurrence')
        self.choices.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.choices.setMinimumContentsLength(12)
        self.choices.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._root.addWidget(self.choices)
        self.status_label = self._label('Search to find Local Net occurrences.', 'muted')
        self._root.addWidget(self.status_label)
        self.warning_button = QPushButton('Show source warnings', self)
        self.warning_button.setCheckable(True)
        self._root.addWidget(self.warning_button, 0, Qt.AlignLeft)
        self.warning_details = self._label('', 'text')
        self._root.addWidget(self.warning_details)
        warning_row = QHBoxLayout()
        self.warning_previous = QPushButton('Previous warnings', self)
        self.warning_next = QPushButton('Next warnings', self)
        warning_row.addWidget(self.warning_previous)
        warning_row.addWidget(self.warning_next)
        warning_row.addStretch(1)
        self._root.addLayout(warning_row)
        self.warning_button.toggled.connect(self._show_warnings)
        self.warning_previous.clicked.connect(lambda: self._move_warning_page(-1))
        self.warning_next.clicked.connect(lambda: self._move_warning_page(1))
        self.clear_button = QPushButton('Clear selection', self)
        self._root.addWidget(self.clear_button, 0, Qt.AlignLeft)
        self.search_button.clicked.connect(self._search)
        self.search_input.returnPressed.connect(self._search)
        self.choices.activated.connect(self._activated)
        self.clear_button.clicked.connect(self._clear)
        self._sync_selection()
        self._show_warnings(False)
        self._sync_geometry()

    @staticmethod
    def _label(text, role):
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setProperty('localNetRole', role)
        return label

    def set_choices(self, payload):
        """Replace cached results and separately resolved saved references."""
        payload = payload or {}
        supplied_items = [dict(item) for item in (payload.get('items') or ())
                          if isinstance(item, dict) and _text(item.get('reference'))]
        supplied_selected = [dict(item) for item in (payload.get('selected') or ())
                             if isinstance(item, dict) and _text(item.get('reference'))]
        self._items = supplied_items[:500]
        self._resolved = {}
        for item in self._items + supplied_selected[:50]:
            if isinstance(item, dict) and _text(item.get('reference')):
                self._resolved[_text(item['reference'])] = dict(item)
        blocked = self.choices.blockSignals(True)
        self.choices.clear()
        self.choices.addItem('Choose an occurrence', '')
        for item in self._items:
            reference = _text(item['reference'])
            label = _description(item)
            if not item.get('ready'):
                label += ' — unavailable / review'
            self.choices.addItem(label, reference)
            index = self.choices.count() - 1
            reason = _text(item.get('reason'))
            self.choices.setItemData(index, '<qt>' + escape(reason or label) + '</qt>', Qt.ToolTipRole)
            if not item.get('ready'):
                model_item = self.choices.model().item(index)
                if model_item is not None:
                    model_item.setEnabled(False)
        self.choices.setCurrentIndex(0)
        self.choices.blockSignals(blocked)
        self._warnings = [dict(w) for w in (payload.get('warnings') or ()) if isinstance(w, dict)]
        self._warning_page = min(self._warning_page, max(0, (len(self._warnings) - 1) // 5))
        warnings = self._warnings
        parts = [f'{len(self._items)} occurrence(s) shown']
        horizon = payload.get('horizon_days')
        limit = payload.get('limit')
        if horizon is not None:
            parts.append(f'{horizon}-day search horizon')
        if limit is not None:
            parts.append(f'limit {limit}')
        if len(supplied_items) > 500:
            parts.append(f'{len(supplied_items) - 500} additional occurrence(s) omitted')
        if len(supplied_selected) > 50:
            parts.append(f'{len(supplied_selected) - 50} saved resolution(s) omitted; review binding')
        if payload.get('bounded'):
            parts.append('results are bounded; search to narrow')
        if warnings:
            parts.append(f'{len(warnings)} source warning(s); review details')
        elif not self._items and not payload.get('bounded'):
            parts.append('no occurrences found in this search')
        self.status_label.setText(' · '.join(parts) + '.')
        self.status_label.setToolTip('<qt>' + '<br>'.join(
            escape(' — '.join(filter(None, (_text(w.get('name')) or 'Source', _text(w.get('reason'))))))
            for w in warnings) + '</qt>' if warnings else '')
        self._sync_selection()
        self._show_warnings(self.warning_button.isChecked())
        self._schedule_geometry()

    def _show_warnings(self, expanded):
        has_warnings = bool(self._warnings)
        self.warning_button.setVisible(has_warnings)
        self.warning_button.setText('Hide source warnings' if expanded else 'Show source warnings')
        self.warning_details.setVisible(has_warnings and expanded)
        self.warning_previous.setVisible(has_warnings and expanded)
        self.warning_next.setVisible(has_warnings and expanded)
        page_count = max(1, (len(self._warnings) + 4) // 5)
        self.warning_previous.setEnabled(self._warning_page > 0)
        self.warning_next.setEnabled(self._warning_page + 1 < page_count)
        entries = self._warnings[self._warning_page * 5:(self._warning_page + 1) * 5]
        lines = [' — '.join(filter(None, (_text(w.get('name')) or 'Source',
                                            _text(w.get('reason')) or 'Needs review'))) for w in entries]
        self.warning_details.setText(f'Warnings {self._warning_page + 1} of {page_count}\n' + '\n'.join(lines))
        self._schedule_geometry()

    def _move_warning_page(self, delta):
        self._warning_page = max(0, min(self._warning_page + delta, (len(self._warnings) - 1) // 5))
        self._show_warnings(True)

    def set_reference(self, reference):
        """Display a saved reference without changing it or emitting a signal."""
        self._reference = str(reference or '')
        self._sync_selection()
        self._schedule_geometry()

    def reference(self):
        return self._reference

    def _sync_selection(self):
        item = self._resolved.get(self._reference)
        if not self._reference:
            text, why = 'No Local Net selected.', ''
        elif item is None:
            text = 'Selected Local Net unavailable — review the saved binding.'
            why = 'The saved occurrence was not resolved by the latest lookup.'
        else:
            text = 'Selected: ' + _description(item)
            why = _text(item.get('reason'))
            if not item.get('ready'):
                text += ' — unavailable / review'
                if why:
                    text += '. ' + why
        self.selected_label.setText(text)
        self.selected_label.setToolTip('<qt>' + escape(why) + '</qt>' if why else '')
        self.clear_button.setEnabled(bool(self._reference))

    def _search(self):
        self.search_requested.emit(self.search_input.text())

    def _activated(self, index):
        if index <= 0 or index >= self.choices.count():
            return
        model_item = self.choices.model().item(index)
        if model_item is not None and not model_item.isEnabled():
            self.choices.setCurrentIndex(0)
            return
        reference = self.choices.itemData(index)
        if reference and reference != self._reference:
            self._reference = str(reference)
            self._sync_selection()
            self.reference_changed.emit(self._reference)
            self._schedule_geometry()
        self.choices.setCurrentIndex(0)

    def _clear(self):
        if self._reference:
            self._reference = ''
            self._sync_selection()
            self.reference_changed.emit('')
            self._schedule_geometry()

    def _schedule_geometry(self):
        if not self._geometry_pending:
            self._geometry_pending = True
            QTimer.singleShot(0, self, self._sync_geometry)

    def _sync_geometry(self):
        self._geometry_pending = False
        self._root.setSpacing(max(1, self.fontMetrics().lineSpacing() // 2))
        theme = active_app_theme()
        for label in (self.selected_label, self.search_label, self.status_label, self.warning_details):
            label.setStyleSheet(label_style(label.property('localNetRole'), theme))
        for button in (self.search_button, self.clear_button, self.warning_button, self.warning_previous, self.warning_next):
            button.setStyleSheet(button_style('secondary', theme))
        apply_text_size_accessibility_guards(self, include_widths=False)
        self._root.invalidate()
        self.updateGeometry()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange,
                            QEvent.PaletteChange, QEvent.ApplicationPaletteChange) and hasattr(self, '_geometry_pending'):
            self._schedule_geometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_geometry_width') and self.width() != self._geometry_width:
            self._geometry_width = self.width()
            self._schedule_geometry()
