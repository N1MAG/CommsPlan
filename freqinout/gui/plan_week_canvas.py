"""Cache-only weekly plan presentation; all edits are requests to the owner."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from freqinout.core.plan_view_focus import utc_window, window_contains

from PySide6.QtCore import QEvent, QItemSelectionModel, QMimeData, QSize, Qt, Signal, QSignalBlocker, QTimer
from PySide6.QtGui import QColor, QDrag, QFont, QPalette, QPen, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame, QGridLayout, QLabel,
                               QListView, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
                               QStyleOptionViewItem, QVBoxLayout, QWidget, QScrollArea)

from .theme import (active_app_theme, button_style, contrast_text_for_background, label_style,
                    PLANNED_WINDOW_ROLE, draw_planned_window_outline)

_MIME = 'application/x-fio-plan-week-activity'
_LIMIT = 500
_CARD_ROLE = Qt.UserRole + 1


def _valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (ValueError, TypeError):
        return False


class _CardDelegate(QStyledItemDelegate):
    """Four concise lines with all evidence retained in the accessible tooltip."""
    def __init__(self, parent):
        super().__init__(parent)
        self.theme = active_app_theme()

    def _margin(self, option):
        style = option.widget.style() if option.widget else QApplication.style()
        return max(2, style.pixelMetric(QStyle.PM_FocusFrameHMargin, None, option.widget) + 1)

    def sizeHint(self, option, index):
        margin = self._margin(option)
        return QSize(0, option.fontMetrics.lineSpacing() * 4 + margin * 4)

    def paint(self, painter, option, index):
        style = option.widget.style() if option.widget else QApplication.style()
        card = QStyleOptionViewItem(option)
        self.initStyleOption(card, index)
        card.text = ''
        card.palette.setColor(QPalette.Highlight, QColor(self.theme['accent']))
        card.palette.setColor(QPalette.HighlightedText, QColor(contrast_text_for_background(self.theme['accent'], self.theme)))
        card.palette.setColor(QPalette.Text, QColor(self.theme['text']))
        style.drawControl(QStyle.CE_ItemViewItem, card, painter, option.widget)
        selected = bool(option.state & QStyle.State_Selected)
        painter.save()
        margin = self._margin(option)
        rect = option.rect.adjusted(margin, margin, -margin, -margin)
        painter.setPen(QPen(QColor(self.theme['border'])))
        painter.drawRect(rect.adjusted(0, 0, -1, -1))
        text_rect = rect.adjusted(margin, margin, -margin, -margin)
        fields = index.data(_CARD_ROLE) or ['', '', '', '']
        line_height = option.fontMetrics.lineSpacing()
        for n, value in enumerate(fields):
            font = QFont(option.font)
            font.setBold(n == 1)
            painter.setFont(font)
            if selected:
                color = card.palette.color(QPalette.HighlightedText)
            else:
                color = QColor(self.theme['text'] if n in (0, 1) else self.theme['text_muted'])
            painter.setPen(color)
            line = text_rect.adjusted(0, n * line_height, 0, -(3 - n) * line_height)
            display = painter.fontMetrics().elidedText(str(value), Qt.ElideRight, max(0, line.width()))
            painter.drawText(line, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, display)
        painter.restore()
        if index.data(PLANNED_WINDOW_ROLE):
            draw_planned_window_outline(painter, option.rect, self.theme, option.widget, selected=selected)


class _ActivityList(QListView):
    def __init__(self, owner, day):
        super().__init__(day)
        self.owner = owner
        self.day = day
        self.setModel(QStandardItemModel(self))
        self.setItemDelegate(_CardDelegate(self))
        self.setWordWrap(True)
        self.setTextElideMode(Qt.ElideRight)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setAccessibleName('Activities for ' + day.description())
        self.clicked.connect(self._selected)
        self.selectionModel().currentChanged.connect(lambda current, _previous: self._selected(current))
        self.activated.connect(self._activated)

    def _selected(self, index):
        key = index.data(Qt.UserRole)
        if key:
            self.owner._select_from_view(key, self)
            if self.hasFocus():
                self.owner._reveal_activity(self, index)

    def _activated(self, index):
        key = index.data(Qt.UserRole)
        if key:
            self.owner._select_from_view(key, self)
            if self.owner._by_key.get(key, {}).get('editable'):
                self.owner.activity_activated.emit(key)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.currentIndex().isValid():
            self._activated(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)

    def startDrag(self, supported):
        index = self.currentIndex()
        key = index.data(Qt.UserRole) if index.isValid() else None
        if not key or not self.owner._can_move(key, self.day.day_date):
            return
        mime = QMimeData()
        mime.setData(_MIME, key.encode('utf-8'))
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.MoveAction)

    def dragEnterEvent(self, event):
        if event.source() in self.owner._lists and event.mimeData().hasFormat(_MIME):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        self.owner._drop(event, self.day.day_date)


class _Day(QFrame):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.day_date = ''
        self.day_label = ''
        self.detail = ''
        self.setFrameShape(QFrame.StyledPanel)
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignTop)
        self.heading = QLabel()
        self.heading.setWordWrap(True)
        self.heading.setMinimumWidth(0)
        layout.addWidget(self.heading)
        self.list = _ActivityList(owner, self)
        layout.addWidget(self.list)
        self.add = QPushButton('Add activity')
        self.add.clicked.connect(lambda: self.owner.add_requested.emit(self.day_date))
        layout.addWidget(self.add)

    def description(self):
        return ' '.join(x for x in (self.day_label, self.detail, self.day_date) if x)

    def set_day(self, data):
        self.day_date = str(data.get('date', ''))
        self.day_label = str(data.get('label', ''))
        self.detail = str(data.get('detail', ''))
        self.heading.setText(' '.join(x for x in (self.day_label, self.detail) if x))
        self.add.setAccessibleName('Add activity for ' + self.description())
        self.add.setEnabled(_valid_date(self.day_date))
        self.list.setAccessibleName('Activities for ' + self.description())

    def dragEnterEvent(self, event):
        if event.source() in self.owner._lists and event.mimeData().hasFormat(_MIME):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        self.owner._drop(event, self.day_date)


class PlanWeekCanvas(QWidget):
    activity_selected = Signal(str)
    activity_activated = Signal(str)
    add_requested = Signal(str)
    move_requested = Signal(str, str)
    content_geometry_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._days_data = []
        self._activities = []
        self._by_key = {}
        self._selected_key = None
        self._now = None
        self._clock_signature = None
        self._clock_items = {}
        self._timezone_name = 'UTC'
        self._timezone = timezone.utc
        self._columns = 0
        self._height_sync_pending = False
        self._height_sync_timer = QTimer(self)
        self._height_sync_timer.setSingleShot(True)
        self._height_sync_timer.timeout.connect(self._sync_day_heights)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setAccessibleName('Plan status')
        outer.addWidget(self.status_label)
        self.overflow_label = QLabel()
        self.overflow_label.setWordWrap(True)
        outer.addWidget(self.overflow_label)
        self.grid = QGridLayout()
        outer.addLayout(self.grid)
        self._day_widgets = [_Day(self) for _ in range(7)]
        self._lists = [day.list for day in self._day_widgets]
        self._reflow(7)
        self.apply_theme()
        self.set_status('')
        self.overflow_label.hide()

    def set_status(self, text):
        self.status_label.setText(str(text or ''))
        self.status_label.setVisible(bool(text))

    def set_week(self, days, activities, status='', *, timezone_name='UTC', display_timezone=None):
        # Detach caller-owned values before storing or comparing.
        days = deepcopy(list(days))[:7]
        activities = deepcopy(list(activities))
        self.set_status(status)
        if days == self._days_data and activities == self._activities and timezone_name == self._timezone_name:
            return
        self._days_data, self._activities = days, activities
        self._timezone_name = timezone_name
        if display_timezone is not None:
            self._timezone = display_timezone
        else:
            try:
                self._timezone = ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, TypeError, ValueError):
                self._timezone = timezone.utc
        self._clock_items = {}
        self._clock_signature = None
        shown_dates = {str(day.get('date', '')) for day in days if _valid_date(day.get('date'))}
        candidates = [a for a in activities if a.get('date') in shown_dates and a.get('key')]
        visible = candidates[:_LIMIT]
        self._by_key = {str(a.get('key', '')): a for a in visible if a.get('key')}
        overflow = max(0, len(candidates) - _LIMIT)
        self.overflow_label.setText(f'{overflow} more activities are not shown.' if overflow else '')
        self.overflow_label.setVisible(bool(overflow))
        for n, widget in enumerate(self._day_widgets):
            widget.setVisible(n < len(days))
            if n >= len(days):
                continue
            widget.set_day(days[n])
            view = widget.list
            model = view.model()
            with QSignalBlocker(view.selectionModel()):
                model.clear()
                for a in visible:
                    if a.get('date') != widget.day_date or not a.get('key'):
                        continue
                    title = str(a.get('title') or 'Untitled activity')
                    lines = [str(a.get('time') or ''), title, str(a.get('where') or ''), str(a.get('what') or ''), str(a.get('source_label') or '')]
                    item = QStandardItem('\n'.join(x for x in lines if x))
                    item.setEditable(False)
                    item.setData(str(a['key']), Qt.UserRole)
                    item.setData([str(a.get('time') or ''), title, str(a.get('where') or ''),
                                  str(a.get('source_label') or '')], _CARD_ROLE)
                    detail = [title, str(a.get('time') or ''), str(a.get('where') or ''),
                              str(a.get('what') or ''), str(a.get('source_label') or ''),
                              str(a.get('repeat') or ''), str(a.get('reason') or '')]
                    accessible = '\n'.join(x for x in detail if x)
                    item.setToolTip(accessible)
                    item.setData(accessible, Qt.AccessibleTextRole)
                    model.appendRow(item)
                    self._clock_items[str(a['key'])] = (item, utc_window(a.get('start_utc'), a.get('end_utc')),
                                                        list(item.data(_CARD_ROLE)), accessible)
        self.set_now(self._now)
        self._sync_day_heights()
        if self._selected_key not in self._by_key:
            self._selected_key = None
        self.set_selected_key(self._selected_key)

    def set_now(self, now):
        """Update cached indicators only; no model replacement, scroll or selection."""
        valid = isinstance(now, datetime) and now.utcoffset() is not None
        now = now.astimezone(timezone.utc) if valid else None
        active = frozenset(key for key, (_item, bounds, _fields, _text) in self._clock_items.items()
                           if now is not None and bounds and window_contains(*bounds, now))
        local = now.astimezone(self._timezone) if now is not None else None
        stamp = local.strftime('%Y-%m-%d %H:%M %z') if local is not None else None
        signature = stamp, active
        self._now = now
        if signature == self._clock_signature:
            return
        self._clock_signature = signature
        for key, (item, _bounds, fields, accessible) in self._clock_items.items():
            marked = key in active
            if bool(item.data(PLANNED_WINDOW_ROLE)) == marked:
                continue
            item.setData(marked, PLANNED_WINDOW_ROLE)
            shown = list(fields)
            shown[0] = ('▶ Now · ' if marked else '') + shown[0]
            item.setData(shown, _CARD_ROLE)
            prefix = 'Now · planned window, not execution status.\n' if marked else ''
            item.setToolTip(prefix + accessible)
            item.setData(prefix + accessible, Qt.AccessibleTextRole)
        for day in self._day_widgets:
            label = ' '.join(x for x in (day.day_label, day.detail) if x)
            if local is not None and day.day_date == local.date().isoformat():
                label += local.strftime(' · Now %H:%M %Z')
            if day.heading.text() != label:
                day.heading.setText(label)

    def set_selected_key(self, key):
        key = str(key) if key is not None else None
        self._selected_key = key if key in self._by_key else None
        for view in self._lists:
            selection = view.selectionModel()
            with QSignalBlocker(selection):
                selection.clearSelection()
                for row in range(view.model().rowCount()):
                    index = view.model().index(row, 0)
                    if index.data(Qt.UserRole) == self._selected_key and self._selected_key is not None:
                        selection.select(index, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
                        selection.setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
                        break
                else:
                    selection.setCurrentIndex(view.model().index(-1, -1), QItemSelectionModel.SelectionFlag.NoUpdate)

    def _select_from_view(self, key, origin):
        changed = key != self._selected_key
        self.set_selected_key(key)
        if changed:
            self.activity_selected.emit(key)

    def _can_move(self, key, target):
        activity = self._by_key.get(key)
        return bool(activity and activity.get('editable') and _valid_date(target)
                    and any(day.get('date') == target for day in self._days_data))

    def _drop(self, event, target):
        try:
            key = bytes(event.mimeData().data(_MIME)).decode('utf-8')
        except UnicodeDecodeError:
            event.ignore()
            return
        if (event.source() not in self._lists or not self._can_move(key, target)
                or self._by_key[key].get('date') == target):
            event.ignore()
            return
        self.move_requested.emit(key, target)
        event.acceptProposedAction()

    def _reveal_activity(self, view, index):
        # Keyboard selection uses the page's scroll owner, never an inner day.
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea) and parent.widget() is not None:
                rect = view.visualRect(index)
                point = view.viewport().mapTo(parent.widget(), rect.center())
                parent.ensureVisible(point.x(), point.y(), 0, max(1, rect.height() // 2))
                return
            parent = parent.parentWidget()

    def _queue_day_heights(self):
        if self._height_sync_pending:
            return
        self._height_sync_pending = True
        self._height_sync_timer.start(0)

    def _sync_day_heights(self):
        self._height_sync_timer.stop()
        self._height_sync_pending = False
        changed = False
        for view in self._lists:
            option = QStyleOptionViewItem()
            option.initFrom(view)
            index = view.model().index(0, 0)
            card_height = view.itemDelegate().sizeHint(option, index).height()
            height = max(1, view.model().rowCount()) * (card_height + 2 * view.spacing()) + 2 * view.frameWidth()
            if view.minimumHeight() != height or view.maximumHeight() != height:
                view.setFixedHeight(height)
                changed = True
        if changed:
            self.grid.invalidate()
            self.updateGeometry()
            self.content_geometry_changed.emit()

    def _reflow(self, columns):
        if columns == self._columns:
            return
        self._columns = columns
        for day in self._day_widgets:
            self.grid.removeWidget(day)
        for n, day in enumerate(self._day_widgets):
            self.grid.addWidget(day, n // columns, n % columns, Qt.AlignTop)
        for n in range(7):
            self.grid.setColumnStretch(n, 1 if n < columns else 0)
        self.grid.invalidate()
        self.updateGeometry()
        self.content_geometry_changed.emit()

    def _column_budget(self):
        margin = self.style().pixelMetric(QStyle.PM_LayoutHorizontalSpacing)
        margin = max(4, margin)
        fm = self.fontMetrics()
        return max(fm.horizontalAdvance('Wed Nov 30'), fm.horizontalAdvance('MMMMMMMMMM'),
                   self._day_widgets[0].add.minimumSizeHint().width()) + margin * 3

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Font-derived widths keep day headings and controls readable at large text.
        unit = self._column_budget()
        width = event.size().width()
        self._reflow(7 if width >= 7 * unit else 2 if width >= 2 * unit else 1)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange) and hasattr(self, '_day_widgets'):
            # Descendant font/style propagation finishes before measurement.
            self._queue_day_heights()
            unit = self._column_budget()
            self._reflow(7 if self.width() >= 7 * unit else 2 if self.width() >= 2 * unit else 1)

    def apply_theme(self, theme=None):
        theme = theme or active_app_theme()
        self.status_label.setStyleSheet(label_style('text', theme))
        self.overflow_label.setStyleSheet(label_style('text_muted', theme))
        for day in self._day_widgets:
            day.list.itemDelegate().theme = dict(theme)
            day.list.viewport().update()
            day.heading.setStyleSheet(label_style('text', theme, weight=700))
            day.add.setStyleSheet(button_style('secondary', theme))
        self._sync_day_heights()
        self._queue_day_heights()
