"""Dense, bounded Resources rows made from ordinary accessible controls."""
from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from html import escape
from math import ceil
from types import MappingProxyType

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter
from PySide6.QtWidgets import QAbstractButton, QFrame, QScrollArea, QSizePolicy, QStyle, QVBoxLayout, QWidget

from freqinout.gui.responsive_geometry import NaturalWrapLabel
from freqinout.gui.theme import ThemedCheckBox, active_app_theme, button_height_for_font, control_height_for_font


RESOURCE_RECORD_LIMIT = 200
_PRESERVE = object()
_NAVIGATION_KEYS = (Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown)
_TOGGLE_MODIFIERS = Qt.ControlModifier | Qt.MetaModifier


@dataclass(frozen=True, slots=True)
class ResourceRecord:
    key: Hashable
    cells: tuple[str, ...]
    payload: object = None
    checkable: bool = False


class _CellLabel(NaturalWrapLabel):
    def __init__(self, parent):
        super().__init__(parent)
        self._full_text = ''
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

    def set_value(self, value, description=''):
        self._full_text = value
        self.setAccessibleName(value)
        self.setAccessibleDescription(description)
        tooltip = '<br>'.join(escape(line) for line in value.splitlines())
        self.setToolTip(f'<qt>{tooltip}</qt>' if value else '')
        self._elide()

    def _elide(self):
        line = ' '.join(self._full_text.splitlines())
        text = self.fontMetrics().elidedText(line, Qt.ElideRight, self.width())
        if text != self.text():
            self.setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self._elide()


class _StripAppearance:
    def _init_strip(self, theme, *, header=False):
        self.labels = {}
        self.header = header
        self.current = False
        self.selected = False
        self.focus_marker = False
        self.apply_theme(theme)

    def apply_theme(self, theme):
        self._surface = QColor(theme['surface'])
        self._selected_surface = QColor(theme['surface_alt'])
        self._divider = QColor(theme['border'])
        self._accent = QColor(theme['accent'])
        self._focus = QColor(theme['focus'])
        self.update()

    def _paint_strip(self, event):
        painter = QPainter(self)
        surface = self._selected_surface if self.header or self.current or self.selected else self._surface
        painter.fillRect(event.rect(), surface)
        painter.fillRect(0, self.height() - 1, self.width(), 1, self._divider)
        if self.current:
            painter.fillRect(0, 0, 2, self.height(), self._accent)
        if self.hasFocus() or self.focus_marker:
            painter.setPen(self._focus)
            painter.drawRect(self.rect().adjusted(0, 0, -1, -1))

    def place_labels(self, columns, padding):
        for column, label in self.labels.items():
            left, width = columns.get(column, (0, 0))
            label.setVisible(width > 0)
            if width > 0:
                label.setGeometry(left + padding, 0, max(0, width - 2 * padding), self.height() - 1)


class _RecordHeader(QWidget, _StripAppearance):
    def __init__(self, parent, theme):
        super().__init__(parent)
        self._init_strip(theme, header=True)

    def paintEvent(self, event):
        self._paint_strip(event)


class _RowControls(QAbstractButton, _StripAppearance):
    checkToggled = Signal(object, bool)
    chooseRequested = Signal(object)

    def __init__(self, record, owner, body):
        super().__init__(body)
        self._init_strip(owner._theme)
        self.key = record.key
        self.check = None
        self.setFocusPolicy(Qt.ClickFocus)
        self.installEventFilter(owner)
        self.checkToggled.connect(owner._user_checked)
        self.chooseRequested.connect(owner._accessibility_choose)
        self.clicked.connect(self._request_choose)
        self.set_record(record, owner)

    def _request_choose(self):
        self.chooseRequested.emit(self.key)

    def paintEvent(self, event):
        self._paint_strip(event)

    def set_record(self, record, owner):
        identity = next((cell for cell in record.cells if cell), str(record.key))
        self.setAccessibleName(identity)
        self._context = ' · '.join(
            f'{heading}: {value}' for heading, value in zip(owner.headers, record.cells)
            if value and value != identity
        )
        self._update_accessible_description()
        if owner._check_header and record.checkable and self.check is None:
            self.check = ThemedCheckBox(self)
            self.check.setFocusPolicy(Qt.ClickFocus)
            self.check.installEventFilter(owner)
            self.check.toggled.connect(self._check_toggled)
        if self.check is not None:
            self.check.setAccessibleName(f'{owner._check_header} {identity}')
            self.check.setEnabled(record.checkable)
        for column, label in self.labels.items():
            if record.cells[column] != label.accessibleName():
                label.set_value(record.cells[column], owner._headers[column])

    def _check_toggled(self, checked):
        self.checkToggled.emit(self.key, checked)

    def set_state(self, current, selected, checked):
        if (current, selected) != (self.current, self.selected):
            self.current, self.selected = current, selected
            self._update_accessible_description()
            self.update()
        if self.check is not None and self.check.isChecked() != checked:
            with QSignalBlocker(self.check):
                self.check.setChecked(checked)

    def _update_accessible_description(self):
        states = []
        if self.current:
            states.append('Current')
        if self.selected:
            states.append('Selected')
        description = ' · '.join(filter(None, (', '.join(states), self._context)))
        self.setAccessibleDescription(description)


def _allocate_widths(preferred, floor, stretch, budget):
    """Fit responsive widths using the same positions for every displayed row."""
    widths = dict(preferred)
    if sum(widths.values()) > budget:
        # Contract stretch columns first, then use all remaining reducible space.
        for columns in (stretch, tuple(widths)):
            shrink = min(sum(widths.values()) - budget, sum(widths[i] - floor[i] for i in columns))
            remaining = sum(widths[i] - floor[i] for i in columns)
            for column in columns:
                capacity = widths[column] - floor[column]
                reduction = shrink * capacity // remaining if remaining else 0
                widths[column] -= reduction
                shrink -= reduction
                remaining -= capacity
    total = sum(widths.values())
    if total > budget:
        # At extreme widths retain proportional columns and accessible full values.
        edge, used = 0, 0
        for column, width in widths.items():
            edge += width
            next_edge = edge * budget // total
            widths[column] = next_edge - used
            used = next_edge
    elif stretch:
        extra = budget - total
        for index, column in enumerate(stretch):
            added = extra // (len(stretch) - index)
            widths[column] += added
            extra -= added
    return widths


class ResourceRecordRows(QWidget):
    """Show one owner-paged snapshot with keyed, ordinary Qt controls.

    Current is the keyboard and inspector position. Extended selection is
    independent of current, and export checks are independent of both. Record
    cells correspond to the data headers, excluding the optional check column.
    """

    currentChanged = Signal(object)
    selectionChanged = Signal()
    activated = Signal(object)
    checkToggled = Signal(object, bool)
    viewportResized = Signal(int)
    geometryChanged = Signal()

    def __init__(self, headers, parent=None, *, stretch_columns=(0,), check_header='', selection_mode='single'):
        super().__init__(parent)
        if selection_mode not in ('single', 'extended'):
            raise ValueError('Invalid Resources selection mode.')
        self._headers = tuple(headers)
        if not self._headers:
            raise ValueError('At least one data column is required.')
        self._stretch_columns = tuple(dict.fromkeys(stretch_columns))
        for column in self._stretch_columns:
            self._validate_column(column)
        self._check_header = check_header
        self._checks_visible = bool(check_header)
        self._selection_mode = selection_mode
        self._rows = ()
        self._records = {}
        self._positions = {}
        self._controls = {}
        self._checkable = set()
        self._current = None
        self._selected = set()
        self._checked = set()
        self._anchor = None
        self._hidden_columns = set()
        self._fixed_widths = {}
        self._measurements = None
        self._geometry_key = None
        self._row_height = 0
        self._cell_font = None
        self._theme = active_app_theme()

        self.setFocusPolicy(Qt.StrongFocus)
        # Cell controls inherit foreground styling but expose the strip beneath.
        self.setStyleSheet('QLabel, QCheckBox { background-color: transparent; }')
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._header = _RecordHeader(self, self._theme)
        self._header.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._header.labels = {column: _CellLabel(self._header) for column in range(len(self._headers))}
        for column, label in self._header.labels.items():
            label.set_value(self._headers[column])
        if self._check_header:
            self._header.labels[-1] = _CellLabel(self._header)
            self._header.labels[-1].set_value(self._check_header)
        layout.addWidget(self._header)

        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setFocusPolicy(Qt.NoFocus)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._body = QWidget()
        self._body.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._scroll.setWidget(self._body)
        self._scroll.viewport().installEventFilter(self)
        layout.addWidget(self._scroll, 1)

        self._geometry_timer = QTimer(self)
        self._geometry_timer.setSingleShot(True)
        self._geometry_timer.timeout.connect(self._fit_geometry)
        self._fit_geometry()

    @property
    def headers(self):
        return self._headers

    @property
    def rows(self):
        return self._rows

    @property
    def row_controls(self):
        return MappingProxyType(self._controls)

    def record(self, key):
        return self._records.get(key)

    def current_key(self):
        return self._current

    def selected_keys(self):
        return set(self._selected)

    def checked_keys(self):
        return set(self._checked)

    def row_control(self, key):
        return self._controls.get(key)

    def check_control(self, key):
        row = self.row_control(key)
        return row.check if row is not None else None

    def header_label(self, column):
        self._validate_column(column)
        return self._header.labels[column]

    def viewport(self):
        return self._scroll.viewport()

    def verticalScrollBar(self):
        return self._scroll.verticalScrollBar()

    def horizontalScrollBar(self):
        return self._scroll.horizontalScrollBar()

    def row_height(self):
        return self._row_height

    def header_height(self):
        return self._header.height()

    def preferred_column_width(self, column):
        self._validate_column(column)
        return self._measure_columns()[1][column]

    def _validate_column(self, column):
        if not 0 <= column < len(self._headers):
            raise IndexError(column)

    def set_column_width(self, column, width):
        self._validate_column(column)
        if width != self._fixed_widths.get(column):
            if width is None:
                self._fixed_widths.pop(column, None)
            else:
                self._fixed_widths[column] = max(1, int(width))
            self._geometry_timer.start(0)

    def set_column_hidden(self, column, hidden):
        self._validate_column(column)
        if bool(hidden) != (column in self._hidden_columns):
            self._hidden_columns.symmetric_difference_update({column})
            self._geometry_timer.start(0)

    def set_checks_visible(self, visible):
        if visible and not self._check_header:
            raise ValueError('A check header is required to display checks.')
        if bool(visible) != self._checks_visible:
            self._checks_visible = bool(visible)
            self._geometry_timer.start(0)

    def set_rows(self, records, *, current_key=_PRESERVE, selected_keys=None, checked_keys=None):
        rows = tuple(records)
        published = {record.key: record for record in rows}
        if len(rows) > RESOURCE_RECORD_LIMIT:
            raise ValueError(f'Resources pages may contain at most {RESOURCE_RECORD_LIMIT} records.')
        if len(published) != len(rows) or None in published:
            raise ValueError('Resources record keys must be unique and non-None.')
        if any(len(record.cells) != len(self._headers) for record in rows):
            raise ValueError('Resources records must have one cell per data column.')

        previous_records = self._records
        previous_current = self._current
        previous_selection = self._selected
        current = previous_current if current_key is _PRESERVE else current_key
        selected = previous_selection if selected_keys is None else set(selected_keys)
        checked = self._checked if checked_keys is None else set(checked_keys)
        self._rows = rows
        self._records = published
        self._positions = {record.key: index for index, record in enumerate(rows)}
        self._checkable = {record.key for record in rows if record.checkable}
        self._current = current if current in published else None
        self._selected = self._single_selection() if self._selection_mode == 'single' else selected & published.keys()
        self._checked = checked & self._checkable
        if self._anchor not in published:
            self._anchor = self._current

        for key in self._controls.keys() - published.keys():
            control = self._controls.pop(key)
            if control.hasFocus() or (control.check is not None and control.check.hasFocus()):
                self.setFocus(Qt.OtherFocusReason)
            control.hide()
            control.deleteLater()

        ordered = {}
        cells_changed = len(previous_records) != len(rows)
        for record in rows:
            previous = previous_records.get(record.key)
            control = self._controls.get(record.key)
            if control is None:
                control = _RowControls(record, self, self._body)
            elif previous.cells != record.cells or previous.checkable != record.checkable:
                control.set_record(record, self)
            cells_changed |= previous is None or previous.cells != record.cells
            ordered[record.key] = control
        self._controls.clear()
        self._controls.update(ordered)
        if cells_changed:
            self._measurements = None
        self._update_states(self._controls)
        self._fit_geometry(published=True)
        self._emit_selection_changes(previous_current, previous_selection)

    def _single_selection(self):
        return {self._current} if self._current is not None else set()

    def _emit_selection_changes(self, previous_current, previous_selection):
        if self._current != previous_current:
            self.currentChanged.emit(self._current)
        if self._selected != previous_selection:
            self.selectionChanged.emit()

    def _update_states(self, keys):
        for key in keys:
            control = self._controls.get(key)
            if control is not None:
                control.set_state(key == self._current, key in self._selected, key in self._checked)
                control.focus_marker = self.hasFocus() and control.current
                control.update()
        self._header.focus_marker = self.hasFocus() and self._current is None
        self._header.update()

    def _set_position(self, key, selected, *, reveal):
        previous_current = self._current
        previous_selection = self._selected
        self._current = key
        self._selected = selected
        self._update_states((selected ^ previous_selection) | {previous_current, key})
        if key is not None and reveal:
            top = self._positions[key] * self._row_height
            scroll = self.verticalScrollBar()
            scroll.setValue(min(top, max(scroll.value(), top + self._row_height - self.viewport().height())))
        self._emit_selection_changes(previous_current, previous_selection)

    def set_current_key(self, key, *, reveal=True):
        key = key if key in self._records else None
        selected = self._selected if self._selection_mode == 'extended' else ({key} if key is not None else set())
        self._anchor = key
        self._set_position(key, selected, reveal=reveal)

    def set_selected_keys(self, keys):
        selected = set(keys) & self._records.keys()
        if self._selection_mode == 'single':
            self.set_current_key(min(selected, key=self._positions.__getitem__, default=None))
        else:
            self._set_position(self._current, selected, reveal=False)

    def set_checked_keys(self, keys):
        checked = set(keys) & self._checkable
        previous = self._checked
        self._checked = checked
        self._update_states(checked ^ previous)

    def _user_checked(self, key, checked):
        if key not in self._checkable or checked == (key in self._checked):
            return
        self._checked.symmetric_difference_update({key})
        self.checkToggled.emit(key, checked)

    def apply_theme(self, theme=None):
        theme = theme if theme is not None else active_app_theme()
        if theme != self._theme:
            self._theme = theme
            self._header.apply_theme(theme)
            for control in self._controls.values():
                control.apply_theme(theme)
        self._measurements = None
        self._geometry_timer.start(0)

    def changeEvent(self, event):
        super().changeEvent(event)
        if not hasattr(self, '_geometry_timer'):
            return
        if event.type() in (QEvent.ApplicationPaletteChange, QEvent.PaletteChange, QEvent.StyleChange):
            self.apply_theme()
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange):
            self._measurements = None
            self._geometry_timer.start(0)

    def _sync_cell_fonts(self):
        font = self.font()
        if font == self._cell_font:
            return
        self._cell_font = font
        self._measurements = None
        heading = QFont(font)
        heading.setBold(True)
        for label in self._header.labels.values():
            label.setFont(heading)
        for row in self._controls.values():
            for label in row.labels.values():
                label.setFont(font)

    def _measure_columns(self):
        self._sync_cell_fonts()
        if self._measurements is None:
            metrics = QFontMetricsF(self._cell_font)
            padding = max(1, ceil(metrics.averageCharWidth()))
            floors = {
                column: ceil(QFontMetricsF(self._header.labels[column].font()).horizontalAdvance(title)) + 2 * padding
                for column, title in enumerate(self._headers)
            }
            preferred = floors.copy()
            cap = ceil(30 * metrics.horizontalAdvance('M'))
            for record in self._rows:
                for column, value in enumerate(record.cells):
                    text = ' '.join(value.splitlines())
                    width = min(cap, ceil(metrics.horizontalAdvance(text)) + 2 * padding)
                    preferred[column] = max(preferred[column], width)
            self._measurements = floors, preferred, padding
        return self._measurements

    def _fit_geometry(self, *, published=False):
        self._geometry_timer.stop()
        floors, preferred, padding = self._measure_columns()
        columns = tuple(i for i in range(len(self._headers)) if i not in self._hidden_columns)
        check = next((row.check for row in self._controls.values() if row.check is not None), None)
        check_size = check.sizeHint() if check is not None else None
        check_width = 0
        row_height = button_height_for_font(self)
        header_height = control_height_for_font(self, vertical_padding=10)
        header_font_height = self._header.labels[0].fontMetrics().lineSpacing() + 10
        header_height = max(header_height, header_font_height)
        if self._checks_visible:
            indicator_width = check_size.width() if check_size is not None else self.style().pixelMetric(QStyle.PM_IndicatorWidth)
            indicator_height = check_size.height() if check_size is not None else self.style().pixelMetric(QStyle.PM_IndicatorHeight)
            check_metrics = QFontMetricsF(self._header.labels[-1].font())
            check_width = max(indicator_width, ceil(check_metrics.horizontalAdvance(self._check_header))) + 2 * padding
            row_height = max(row_height, indicator_height + padding)
        width = self.viewport().width()
        check_width = min(width, check_width)
        target = {i: self._fixed_widths.get(i, preferred[i]) for i in columns}
        floor = {i: self._fixed_widths.get(i, floors[i]) for i in columns}
        stretch = tuple(i for i in self._stretch_columns if i in target and i not in self._fixed_widths)
        fitted = _allocate_widths(target, floor, stretch, width - check_width)

        positions = {-1: (0, check_width)}
        left = check_width
        for column, column_width in fitted.items():
            positions[column] = (left, column_width)
            left += column_width

        changed_height = row_height != self._row_height or header_height != self._header.height()
        self._row_height = row_height
        geometry_key = (width, tuple(positions.items()), padding, row_height, header_height,
                        self._checks_visible)
        refit = self._geometry_key != geometry_key
        if not refit and not published:
            return
        self._geometry_key = geometry_key
        if refit:
            self._header.setFixedHeight(header_height)
            self._header.place_labels(positions, padding)
        if self._body.height() != len(self._rows) * row_height:
            self._body.setFixedHeight(len(self._rows) * row_height)
        for index, record in enumerate(self._rows):
            self._place_row(record, index, positions, width, check_width, check_size, padding, refit)
        if changed_height:
            self.geometryChanged.emit()

    def _place_row(self, record, index, positions, width, check_width, check_size, padding, refit):
        row = self._controls[record.key]
        top = index * self._row_height
        new = row.isHidden()
        if new or refit or row.y() != top:
            row.setGeometry(0, top, width, self._row_height)
        for column in positions.keys() - row.labels.keys() - {-1}:
            label = _CellLabel(row)
            label.setFont(self._cell_font)
            label.installEventFilter(self)
            label.set_value(record.cells[column], self._headers[column])
            row.labels[column] = label
        if new or refit:
            row.place_labels(positions, padding)
        if row.check is not None:
            row.check.setVisible(bool(check_width) and record.checkable)
            if check_width and record.checkable:
                check_height = max(check_size.height(), row.check.minimumHeight())
                row.check.setGeometry(max(0, (check_width - check_size.width()) // 2),
                                      (self._row_height - check_height) // 2,
                                      min(check_width, check_size.width()), check_height)
        if new:
            row.show()

    def _accessibility_choose(self, key):
        control = self._controls.get(key)
        if control is not None:
            control.setFocus(Qt.OtherFocusReason)
            self._choose(key, Qt.NoModifier)

    def _choose(self, key, modifiers, *, move_only=False):
        if self._selection_mode == 'single':
            self.set_current_key(key)
            return
        toggle = bool(modifiers & _TOGGLE_MODIFIERS)
        if modifiers & Qt.ShiftModifier:
            anchor = self._anchor if self._anchor in self._positions else self._current
            first, last = sorted((self._positions.get(anchor, self._positions[key]), self._positions[key]))
            selected = {record.key for record in self._rows[first:last + 1]}
            if toggle:
                selected |= self._selected
        elif toggle:
            selected = self._selected if move_only else self._selected ^ {key}
        else:
            selected = {key}
        if not modifiers & Qt.ShiftModifier:
            self._anchor = key
        self._set_position(key, selected, reveal=True)

    def _handle_key(self, event):
        if not self._rows or event.modifiers() & Qt.AltModifier:
            return False
        key = event.key()
        if key in _NAVIGATION_KEYS:
            index = self._positions.get(self._current)
            last = len(self._rows) - 1
            page = max(1, self.viewport().height() // self._row_height - 1)
            if key == Qt.Key_Home or (index is None and key in (Qt.Key_Down, Qt.Key_PageDown)):
                target = 0
            elif key == Qt.Key_End or index is None:
                target = last
            else:
                step = {Qt.Key_Up: -1, Qt.Key_Down: 1, Qt.Key_PageUp: -page, Qt.Key_PageDown: page}[key]
                target = min(last, max(0, index + step))
            row_key = self._rows[target].key
            self._choose(row_key, event.modifiers(), move_only=True)
            control = self._controls.get(row_key)
            if control is not None:
                control.setFocus(Qt.OtherFocusReason)
            return True
        if self._current is None:
            return False
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if not event.isAutoRepeat():
                self.activated.emit(self._current)
            return True
        if key == Qt.Key_Space:
            if not event.isAutoRepeat():
                check = self.check_control(self._current)
                if self._checks_visible and check is not None and check.isEnabled():
                    check.click()
                elif self._selection_mode == 'extended':
                    self.set_selected_keys(self._selected ^ {self._current})
            return True
        return False

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._update_states((self._current,))

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._update_states((self._current,))

    def keyPressEvent(self, event):
        if self._handle_key(event):
            event.accept()
        else:
            super().keyPressEvent(event)

    def eventFilter(self, watched, event):
        event_type = event.type()
        if watched is self.viewport():
            if event_type == QEvent.Resize:
                self._geometry_timer.start(0)
                self.viewportResized.emit(event.size().width())
            return False

        row = watched if isinstance(watched, _RowControls) else watched.parentWidget()
        if not isinstance(row, _RowControls) or self._controls.get(row.key) is not row:
            return False
        if event_type == QEvent.KeyPress:
            if watched is row.check and event.key() == Qt.Key_Space:
                return False  # Preserve native checkbox keyboard behavior.
            return self._handle_key(event)
        if event_type in (QEvent.FocusIn, QEvent.FocusOut):
            row.update()
        if watched is not row.check and event_type in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            if event.button() == Qt.LeftButton:
                row.setFocus(Qt.MouseFocusReason)
                self._choose(row.key, event.modifiers())
                if event_type == QEvent.MouseButtonDblClick:
                    self.activated.emit(row.key)
                return True
        return super().eventFilter(watched, event)
