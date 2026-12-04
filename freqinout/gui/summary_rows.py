"""Ordinary controls for a paged, cache-only collection of summary rows."""
from __future__ import annotations

from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QLayout, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QStyle, QVBoxLayout, QWidget,
)

from freqinout.gui.responsive_geometry import NaturalWrapLabel, WrappingControlLayout, soft_wrap_display_text
from freqinout.gui.theme import ThemedCheckBox, active_app_theme, button_style, label_style


SUMMARY_RENDER_LIMIT = 25
_FIELDS = ('title', 'when', 'where', 'target', 'detail', 'warning')
_COLUMN_EM = {'title': 20, 'when': 20, 'where': 21, 'target': 13, 'actions': 16}


@dataclass(frozen=True, slots=True)
class SummaryAction:
    key: Hashable
    label: str
    role: str = 'secondary'
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class SummaryRow:
    key: Hashable
    title: str
    when: str = ''
    where: str = ''
    target: str = ''
    detail: str = ''
    warning: str = ''
    actions: tuple[SummaryAction, ...] = ()
    enabled: bool = True
    selectable: bool = True

    @classmethod
    def from_mapping(cls, row):
        actions = row.get('actions') or ()
        if isinstance(actions, Mapping):
            actions = actions.items()
        return cls(
            row['key'],
            **{field: str(row.get(field) or '') for field in _FIELDS},
            actions=tuple(
                action if isinstance(action, SummaryAction) else
                SummaryAction(**action) if isinstance(action, Mapping) else SummaryAction(*action)
                for action in actions
            ),
            enabled=bool(row.get('enabled', True)),
            selectable=bool(row.get('selectable', True)),
        )


def _label(parent):
    label = NaturalWrapLabel(parent)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
    return label


def _button(text, parent):
    button = QPushButton(text, parent)
    button.setAutoDefault(False)
    return button


class _RowControls(QWidget):
    focused = Signal(object)
    activated = Signal(object)
    toggled = Signal(object, bool)
    actionTriggered = Signal(object, object)

    def __init__(self, row, selection_mode, parent):
        super().__init__(parent)
        self._row = row
        self._theme = None
        self._current = False
        self._geometry_key = None
        self._check = None
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setFocusPolicy(Qt.StrongFocus if selection_mode == 'none' else Qt.ClickFocus)
        self.installEventFilter(self)

        self._grid = QGridLayout(self)
        self._grid.setSizeConstraint(QLayout.SetNoConstraint)
        if selection_mode != 'none':
            self._check = QRadioButton(self) if selection_mode == 'single' else ThemedCheckBox(self)
            if selection_mode == 'single':
                self._check.setAutoExclusive(False)
            self._check.installEventFilter(self)
            self._check.toggled.connect(self._check_toggled)

        self._labels = {field: _label(self) for field in (*_FIELDS, 'timing', 'context')}
        for label in self._labels.values():
            label.installEventFilter(self)

        self._action_host = QWidget(self)
        self._action_layout = WrappingControlLayout(self._action_host, alignment=Qt.AlignRight)
        self._actions = {}
        self.set_row(row)

    @property
    def row(self):
        return self._row

    def set_row(self, row):
        old_actions = self._row.actions
        self._row = row
        self.setEnabled(row.enabled)
        self.setAccessibleName(row.title)
        description = ' · '.join(getattr(row, field) for field in _FIELDS[1:] if getattr(row, field))
        self.setAccessibleDescription(description)
        if self._check is not None:
            verb = 'Choose' if isinstance(self._check, QRadioButton) else 'Select'
            self._check.setAccessibleName(f'{verb} {row.title}')
            self._check.setAccessibleDescription(description)
            self._check.setEnabled(row.selectable)

        texts = {field: getattr(row, field) for field in _FIELDS}
        texts['timing'] = ' · '.join(value for value in (row.when, row.where) if value)
        texts['context'] = ' · '.join(value for value in (row.target, row.detail) if value)
        for field, label in self._labels.items():
            value = texts[field]
            label.setText(soft_wrap_display_text(value))
            label.setAccessibleName(value)
            label.setToolTip(value)

        if not self._actions or row.actions != old_actions:
            # Reuse buttons by key, including when an action's availability changes.
            self._geometry_key = None
            old_buttons = self._actions
            for button in old_buttons.values():
                self._action_layout.removeWidget(button)
            self._actions = {}
            for action in row.actions:
                button = old_buttons.pop(action.key, None)
                if button is None:
                    button = _button(action.label, self._action_host)
                    button.installEventFilter(self)
                    button.clicked.connect(self._action_clicked)
                button.setText(action.label)
                button.setEnabled(action.enabled)
                self._actions[action.key] = button
                self._action_layout.addWidget(button)
                button.show()
            for button in old_buttons.values():
                button.hide()
                button.deleteLater()
        for action in row.actions:
            self._actions[action.key].setAccessibleName(f'{action.label.rstrip(".…")} {row.title}')
        self._update_text_visibility()
        self.apply_theme(active_app_theme())

    def apply_theme(self, theme):
        if self._theme != theme:
            self._theme = theme
            for field, label in self._labels.items():
                role = 'warning' if field == 'warning' else 'muted' if field in ('detail', 'context') else 'text'
                label.setStyleSheet(label_style(role, theme, weight=700 if field in ('title', 'warning') else 400))
            self._divider = QColor(theme['border'])
            self._focus_marker = QColor(theme['accent'])
            self.update()
        for action in self._row.actions:
            button = self._actions[action.key]
            style = button_style(action.role, theme)
            if button.styleSheet() != style:
                button.setStyleSheet(style)

    def set_current(self, current):
        if current != self._current:
            self._current = current
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.fillRect(0, self.height() - 1, self.width(), 1, self._divider)
        if self._current:
            painter.fillRect(0, 0, 2, self.height(), self._focus_marker)

    def set_checked(self, checked):
        if self._check is not None:
            with QSignalBlocker(self._check):
                self._check.setChecked(checked)

    def row_focus(self):
        if self._check is not None and self._check.isEnabled():
            return self._check
        return self

    def _check_toggled(self, checked):
        self.focused.emit(self._row.key)
        self.toggled.emit(self._row.key, checked)

    def _action_clicked(self):
        button = self.sender()
        for key, control in self._actions.items():
            if control is button:
                self.focused.emit(self._row.key)
                self.actionTriggered.emit(self._row.key, key)
                break

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setWidth(0)
        return hint

    def set_columns(self, wide, columns, em, action_em):
        geometry_key = wide, columns, em, action_em
        if geometry_key == self._geometry_key:
            return
        self._geometry_key = geometry_key
        while self._grid.count():
            self._grid.takeAt(0)
        self._grid.setContentsMargins(em // 2, em // 2, em // 2, em // 2)
        self._grid.setHorizontalSpacing(em)
        self._grid.setVerticalSpacing(max(1, em // 3))
        self._action_layout.setSpacing(max(1, em // 2))
        for column in range(len(_COLUMN_EM) + 1):
            self._grid.setColumnStretch(column, 0)
            self._grid.setColumnMinimumWidth(column, 0)
        offset = int(self._check is not None)
        if self._check is not None:
            self._grid.addWidget(self._check, 0, 0, Qt.AlignTop | Qt.AlignLeft)

        if wide:
            for column, field in enumerate(columns, offset):
                widget = self._action_host if field == 'actions' else self._labels[field]
                self._grid.addWidget(widget, 0, column, Qt.AlignTop)
                self._grid.setColumnMinimumWidth(column, _COLUMN_EM[field] * em)
                self._grid.setColumnStretch(column, 0 if field == 'actions' else _COLUMN_EM[field])
            span = len(columns)
            self._grid.addWidget(self._labels['detail'], 1, offset, 1, span)
        else:
            span = 2 if 'actions' in columns else 1
            self._grid.addWidget(self._labels['title'], 0, offset, Qt.AlignTop)
            self._grid.setColumnStretch(offset, 1)
            if 'actions' in columns:
                self._grid.addWidget(self._action_host, 0, offset + 1, Qt.AlignTop)
                if self._actions:
                    self._grid.setColumnMinimumWidth(offset + 1, action_em * em)
            self._grid.addWidget(self._labels['timing'], 1, offset, 1, span)
            self._grid.addWidget(self._labels['context'], 2, offset, 1, span)
        self._grid.addWidget(self._labels['warning'], 3, offset, 1, span)
        self._update_text_visibility()

    def _update_text_visibility(self):
        wide, columns, *_ = self._geometry_key or (False, ())
        active = (*columns, 'detail', 'warning') if wide else ('title', 'timing', 'context', 'warning')
        for field, label in self._labels.items():
            label.setVisible(field in active and bool(label.text()))
        self._action_host.setVisible(bool(self._actions))

    def eventFilter(self, watched, event):
        event_type = event.type()
        if event_type == QEvent.FocusIn:
            self.focused.emit(self._row.key)
        if event_type in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick) and event.button() == Qt.LeftButton:
            if watched is self or watched in self._labels.values():
                self.row_focus().setFocus(Qt.MouseFocusReason)
                self.focused.emit(self._row.key)
                if event_type == QEvent.MouseButtonDblClick:
                    self.activated.emit(self._row.key)
                return True
        if (event_type == QEvent.MouseButtonRelease and watched is self._labels['title']
                and isinstance(self._check, QRadioButton) and event.button() == Qt.LeftButton
                and watched.rect().contains(event.position().toPoint())):
            self._check.click()
            return True
        if event_type == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if not event.isAutoRepeat():
                if isinstance(watched, QPushButton):
                    watched.click()
                else:
                    self.activated.emit(self._row.key)
            return True
        return super().eventFilter(watched, event)


class SummaryRows(QWidget):
    """Render at most 25 ordinary rows from the owner's already-loaded snapshot.

    Rows may be SummaryRow values or mappings with an equivalent shape. Keys
    are distinct, non-None and stable across publications. Selection belongs to
    the loaded collection across all pages. The caller may retain a broader
    selection separately when publishing a filtered subset.
    """

    selectionChanged = Signal()
    selectionCleared = Signal()
    currentChanged = Signal(object)
    activated = Signal(object)
    actionTriggered = Signal(object, object)
    pageChanged = Signal(int)

    def __init__(
        self, parent=None, *, selection_mode='multi', page_size=SUMMARY_RENDER_LIMIT,
        scroll=True, show_selection_controls=False, empty_text='No rows.',
    ):
        super().__init__(parent)
        if selection_mode not in ('none', 'single', 'multi'):
            raise ValueError('Invalid summary selection mode.')
        if not 1 <= page_size <= SUMMARY_RENDER_LIMIT:
            raise ValueError(f'Page size must be between 1 and {SUMMARY_RENDER_LIMIT}.')
        self._selection_mode = selection_mode
        self._page_size = page_size
        self._rows = ()
        self._positions = {}
        self._selectable = set()
        self._selected = set()
        self._external_selection_count = 0
        self._current = None
        self._page = 0
        self._widgets = {}
        self._columns = ('title',)
        self._theme = None
        self._publishing = False
        self._wide = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._body = QWidget(self)
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(0)
        self._empty = _label(self._body)
        self._empty.setText(soft_wrap_display_text(empty_text))
        self._body_layout.addWidget(self._empty)
        self._body_layout.addStretch()

        self.scroll_area = None
        if scroll:
            self.scroll_area = QScrollArea(self)
            self.scroll_area.setFrameShape(QFrame.NoFrame)
            self.scroll_area.setWidgetResizable(True)
            self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.scroll_area.setAccessibleName('Summary rows')
            self.scroll_area.setWidget(self._body)
            self.scroll_area.viewport().installEventFilter(self)
            layout.addWidget(self.scroll_area, 1)
        else:
            layout.addWidget(self._body)
            self._body.installEventFilter(self)

        self._pager = QWidget(self)
        pager = WrappingControlLayout(self._pager, alignment=Qt.AlignLeft, constrain_width=True)
        self._previous = _button('Previous', self._pager)
        self._next = _button('Next', self._pager)
        self._status = _label(self._pager)
        self._select_all = _button('Select all matches', self._pager)
        self._clear = _button('Clear selection', self._pager)
        self._previous.setAccessibleName('Previous page of summary rows')
        self._next.setAccessibleName('Next page of summary rows')
        self._select_all.setAccessibleName('Select all matching rows across all pages')
        self._clear.setAccessibleName('Clear selected rows across all pages')
        self._previous.clicked.connect(self._go_previous)
        self._next.clicked.connect(self._go_next)
        self._select_all.clicked.connect(self.select_all_matches)
        self._clear.clicked.connect(self.clear_selection)
        for widget in (self._previous, self._next, self._status, self._select_all, self._clear):
            pager.addWidget(widget)
        self._show_selection_controls = show_selection_controls and selection_mode == 'multi'
        layout.addWidget(self._pager)
        self._update_pager()
        self._apply_theme()

    def page(self):
        return self._page

    def page_count(self):
        return max(1, (len(self._rows) + self._page_size - 1) // self._page_size)

    def visible_keys(self):
        start = self._page * self._page_size
        return tuple(row.key for row in self._rows[start:start + self._page_size])

    def selected_keys(self):
        return set(self._selected)

    def current_key(self):
        return self._current

    def set_rows(self, rows: Iterable[SummaryRow | Mapping], *, preserve_selection=True):
        rows = tuple(row if isinstance(row, SummaryRow) else SummaryRow.from_mapping(row) for row in rows)
        if rows == self._rows and preserve_selection:
            return
        positions = {row.key: index for index, row in enumerate(rows)}
        if None in positions or len(positions) != len(rows):
            raise ValueError('Summary rows require unique, non-None keys.')
        if any(len({action.key for action in row.actions}) != len(row.actions) for row in rows):
            raise ValueError('Summary row actions require unique keys.')

        old_page, old_current, old_selected = self._page, self._current, self._selected
        anchor, offset = self._scroll_anchor()
        focused = QApplication.focusWidget()
        focused_key = next((key for key, widget in self._widgets.items()
                            if focused is widget or (focused is not None and widget.isAncestorOf(focused))), None)
        self._rows = rows
        self._positions = positions
        self._selectable = {row.key for row in rows if row.enabled and row.selectable}
        self._selected = old_selected & self._selectable if preserve_selection else set()
        self._current = old_current if old_current in positions else None
        self._columns = tuple(field for field in _COLUMN_EM if field == 'title' or any(getattr(row, field) for row in rows))
        retained = focused_key if focused_key in positions else anchor
        if retained in positions:
            self._page = positions[retained] // self._page_size
        else:
            self._page = min(self._page, self.page_count() - 1)
        self._render_page()

        if focused_key in self._widgets:
            row = self._widgets[focused_key]
            if QApplication.focusWidget() is not focused:
                target = focused if focused.isEnabled() and focused.isVisible() else row.row_focus()
                target.setFocus(Qt.OtherFocusReason)
        if self.scroll_area is not None and anchor in self._widgets:
            self.scroll_area.verticalScrollBar().setValue(self._widgets[anchor].y() + offset)

        if old_page != self._page:
            self.pageChanged.emit(self._page)
        if old_current != self._current:
            self.currentChanged.emit(self._current)
        if old_selected != self._selected:
            self.selectionChanged.emit()

    def _scroll_anchor(self):
        if self.scroll_area is None:
            return None, 0
        top = self.scroll_area.verticalScrollBar().value()
        for key, widget in self._widgets.items():
            if widget.y() + widget.height() > top:
                return key, top - widget.y()
        return None, 0

    def set_page(self, page):
        page = min(max(0, page), self.page_count() - 1)
        if page == self._page:
            return
        self._page = page
        self._render_page()
        if self.scroll_area is not None:
            self.scroll_area.verticalScrollBar().setValue(0)
        self.pageChanged.emit(page)

    def _go_previous(self):
        self.set_page(self._page - 1)

    def _go_next(self):
        self.set_page(self._page + 1)

    def set_current_key(self, key, *, reveal=True, focus=False):
        key = key if key in self._positions else None
        changed = key != self._current
        self._current = key
        if key is not None and reveal:
            self.set_page(self._positions[key] // self._page_size)
        for row_key, widget in self._widgets.items():
            widget.set_current(row_key == key)
        widget = self._widgets.get(key)
        if widget is not None:
            if focus:
                widget.row_focus().setFocus(Qt.OtherFocusReason)
            if reveal and self.scroll_area is not None:
                self.scroll_area.ensureWidgetVisible(widget)
        if changed:
            self.currentChanged.emit(key)

    def set_selected_keys(self, keys):
        if self._selection_mode == 'none':
            return
        selected = set(keys) & self._selectable
        if self._selection_mode == 'single' and len(selected) > 1:
            selected = {min(selected, key=self._positions.__getitem__)}
        if selected == self._selected:
            return
        self._selected = selected
        for key, widget in self._widgets.items():
            widget.set_checked(key in selected)
        self._update_pager()
        self.selectionChanged.emit()

    def select_all_matches(self):
        if self._selection_mode == 'multi':
            self.set_selected_keys(self._selectable)

    def set_external_selection_count(self, count: int):
        """Make Clear available for selections held outside the loaded rows."""
        count = max(0, count)
        if count != self._external_selection_count:
            self._external_selection_count = count
            self._update_pager()

    def clear_selection(self):
        self.set_selected_keys(())
        self.selectionCleared.emit()

    def _row_focused(self, key):
        if not self._publishing:
            self.set_current_key(key, reveal=False)

    def _row_toggled(self, key, checked):
        if key not in self._widgets or key not in self._selectable:
            return
        if self._selection_mode == 'single':
            self._widgets[key].set_checked(True)
            self.set_selected_keys((key,))
        elif checked:
            self.set_selected_keys(self._selected | {key})
        else:
            self.set_selected_keys(self._selected - {key})

    def _render_page(self):
        self._publishing = True
        try:
            self._update_page_controls()
        finally:
            self._publishing = False

    def _update_page_controls(self):
        start = self._page * self._page_size
        rows = self._rows[start:start + self._page_size]
        keys = {row.key for row in rows}
        for key in self._widgets.keys() - keys:
            widget = self._widgets.pop(key)
            self._body_layout.removeWidget(widget)
            widget.hide()
            widget.deleteLater()

        ordered = {}
        for index, row in enumerate(rows):
            widget = self._widgets.get(row.key)
            if widget is None:
                widget = _RowControls(row, self._selection_mode, self._body)
                widget.focused.connect(self._row_focused)
                widget.toggled.connect(self._row_toggled)
                widget.activated.connect(self.activated)
                widget.actionTriggered.connect(self.actionTriggered)
            elif widget.row != row:
                widget.set_row(row)
            if self._body_layout.indexOf(widget) != index:
                self._body_layout.removeWidget(widget)
                self._body_layout.insertWidget(index, widget)
            widget.set_current(row.key == self._current)
            widget.set_checked(row.key in self._selected)
            ordered[row.key] = widget
        self._widgets = ordered
        self._fit_rows()
        for widget in ordered.values():
            widget.show()
        self._empty.setVisible(not rows)
        self._update_pager()
        self._body_layout.activate()

    def _update_pager(self):
        paged = self.page_count() > 1
        self._pager.setVisible(paged or self._show_selection_controls)
        self._previous.setVisible(paged)
        self._next.setVisible(paged)
        self._previous.setEnabled(self._page > 0)
        self._next.setEnabled(self._page + 1 < self.page_count())
        self._select_all.setVisible(self._show_selection_controls)
        self._clear.setVisible(self._show_selection_controls)
        self._select_all.setEnabled(bool(self._selectable - self._selected))
        self._clear.setEnabled(bool(self._selected or self._external_selection_count))
        first = self._page * self._page_size + 1
        last = min(first + self._page_size - 1, len(self._rows))
        status = f'Page {self._page + 1} of {self.page_count()} · Showing {first}–{last} of {len(self._rows)}' if paged else ''
        if self._show_selection_controls:
            selected = f'{len(self._selected)} selected' + (' across all pages' if paged else '')
            status = f'{status} · {selected}' if status else selected
        self._status.setText(status)

    def _apply_theme(self):
        theme = active_app_theme()
        if theme == self._theme:
            return
        self._theme = theme
        for label in (self._empty, self._status):
            label.setStyleSheet(label_style('muted', theme))
        for button in (self._previous, self._next, self._select_all, self._clear):
            button.setStyleSheet(button_style('secondary', theme))
        for widget in self._widgets.values():
            widget.apply_theme(theme)

    def _fit_rows(self, width=None):
        em = max(1, self.fontMetrics().horizontalAdvance('M'))
        floor = sum(_COLUMN_EM[field] for field in self._columns) + len(self._columns) + 5
        viewport = self.scroll_area.viewport() if self.scroll_area is not None else self._body
        width = viewport.width() if width is None else width
        # A vertical scrollbar appearing at the breakpoint must not switch
        # back to the taller arrangement and then disappear on the next pass.
        extra = 0 if self._wide else self.style().pixelMetric(QStyle.PM_ScrollBarExtent)
        self._wide = width >= floor * em + extra
        action_em = min(_COLUMN_EM['actions'], width // (3 * em))
        for widget in self._widgets.values():
            widget.set_columns(self._wide, self._columns, em, action_em)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Resize:
            self._fit_rows(event.size().width())
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ApplicationPaletteChange, QEvent.StyleChange, QEvent.PaletteChange):
            self._apply_theme()
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange):
            self._fit_rows()
