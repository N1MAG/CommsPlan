"""Cache-only presentation of the host's bounded Today occurrence snapshot."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PySide6.QtCore import Qt, Signal, QSignalBlocker, QTimer, QSize
from PySide6.QtWidgets import (
    QAbstractItemView, QBoxLayout, QButtonGroup, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from .theme import active_app_theme, button_style, control_icon, label_style


def _instant(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _text(value, fallback=''):
    return str(value) if value is not None and str(value).strip() else fallback


def _concise(value, limit=160):
    text = _text(value)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


class TodayAgendaView(QWidget):
    """A view only: all occurrence, freshness and route data belong to the host."""
    horizonChanged = Signal(str)
    refreshRequested = Signal()
    openRequested = Signal(dict)
    overviewRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.clock = lambda: datetime.now(timezone.utc)
        self._snapshot = {'state': 'pending', 'items': (), 'horizon': 'today'}
        self._zone = timezone.utc
        self._zone_name = 'UTC'
        self._filter = 'all'
        self._selected_id = None
        self._rows = {}
        self._projection = None
        self._matching_count = 0
        self._theme = active_app_theme()
        self._expiry_timer = QTimer(self)
        self._expiry_timer.setSingleShot(True)
        self._expiry_timer.timeout.connect(self._expiry_tick)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setAccessibleName('Today agenda')
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.scroll, 1)
        self.page = QWidget()
        self.page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.scroll.setWidget(self.page)
        page = QVBoxLayout(self.page)
        self._page_layout = page
        top = QHBoxLayout()
        self.overview_button = QPushButton('Overview')
        self.overview_button.clicked.connect(self.overviewRequested)
        top.addWidget(self.overview_button)
        self.header = QLabel('Today')
        top.addWidget(self.header)
        top.addStretch()
        self.date_label = QLabel()
        top.addWidget(self.date_label)
        page.addLayout(top)
        horizon = QHBoxLayout()
        self.horizon_buttons = {}
        self._horizon_group = QButtonGroup(self)
        for value, title, icon in [('today', 'Today', 'calendar'), ('24h', 'Next 24 hours', 'clock')]:
            button = QPushButton(title)
            button.setCheckable(True)
            self._horizon_group.addButton(button)
            button.clicked.connect(lambda checked=False, v=value: self._change_horizon(v))
            horizon.addWidget(button)
            self.horizon_buttons[value] = button
            button.setProperty('agendaIcon', icon)
        horizon.addStretch()
        self.refresh_button = QPushButton('Refresh')
        self.refresh_button.clicked.connect(self.refreshRequested)
        horizon.addWidget(self.refresh_button)
        page.addLayout(horizon)
        filters = QHBoxLayout()
        filters.addWidget(QLabel('Show'))
        self.filter_buttons = {}
        self._filter_group = QButtonGroup(self)
        for value, title in [('all', 'All'), ('nets', 'Nets'), ('sop', 'SOP'), ('operating_window', 'Operating windows')]:
            button = QPushButton(title)
            button.setCheckable(True)
            self._filter_group.addButton(button)
            button.clicked.connect(lambda checked=False, v=value: self._set_filter(v))
            filters.addWidget(button)
            self.filter_buttons[value] = button
        filters.addStretch()
        page.addLayout(filters)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        page.addWidget(self.status_label)
        self.compact_summary = QLabel()
        self.compact_summary.setWordWrap(True)
        self.compact_summary.setTextFormat(Qt.TextFormat.PlainText)
        page.addWidget(self.compact_summary)
        self.content = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.content.setAlignment(Qt.AlignmentFlag.AlignTop)
        page.addLayout(self.content)
        list_area = QWidget()
        list_layout = QVBoxLayout(list_area)
        list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_title = QLabel('Commitments')
        list_layout.addWidget(self.list_title)
        self.list = QListWidget()
        self.list.setAccessibleName('Today commitments')
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentItemChanged.connect(self._selection_changed)
        list_layout.addWidget(self.list)
        list_layout.addStretch()
        self.content.addWidget(list_area, 3)
        self.detail = QWidget()
        detail_layout = QVBoxLayout(self.detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.detail_title = QLabel('Selected commitment')
        self.detail_name = QLabel()
        self.detail_time = QLabel()
        self.detail_body = QLabel()
        for label in (self.detail_name, self.detail_time, self.detail_body):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
        for label in (self.detail_title, self.detail_name, self.detail_time, self.detail_body):
            detail_layout.addWidget(label)
        detail_layout.addStretch()
        self.content.addWidget(self.detail, 2)
        page.addStretch()

        footer_line = QFrame()
        footer_line.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(footer_line)
        footer = QHBoxLayout()
        self.footer_text = QLabel()
        self.footer_text.setWordWrap(True)
        self.footer_text.setTextFormat(Qt.TextFormat.PlainText)
        footer.addWidget(self.footer_text, 1)
        self.open_button = QPushButton('Open details')
        self.open_button.clicked.connect(self._open_selected)
        footer.addWidget(self.open_button, 0, Qt.AlignmentFlag.AlignBottom)
        root.addLayout(footer)
        self.reason_label = QLabel()
        self.reason_label.setWordWrap(True)
        root.addWidget(self.reason_label)
        # Refresh/validity changes update these existing lines without moving
        # the agenda or its pinned action. Hidden empty labels retain their
        # font-derived space; real wrapped warnings can still grow naturally.
        for label in (self.status_label, self.reason_label):
            policy = label.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            label.setSizePolicy(policy)
        self.apply_theme()
        self._render(force=True)

    def apply_theme(self, theme=None):
        self._theme = dict(theme or active_app_theme())
        for label in (self.header, self.list_title, self.detail_name):
            label.setStyleSheet(label_style('text', self._theme, weight=700))
        for label in (self.date_label, self.status_label, self.detail_title, self.detail_time, self.reason_label):
            label.setStyleSheet(label_style('muted', self._theme))
        self.overview_button.setStyleSheet(button_style('muted', self._theme))
        self.refresh_button.setStyleSheet(button_style('muted', self._theme))
        self.open_button.setStyleSheet(button_style('primary', self._theme))
        size = self.fontMetrics().height()
        for button in self.horizon_buttons.values():
            button.setIcon(control_icon(button.property('agendaIcon'), self._theme, size, self.devicePixelRatioF()))
        self._style_buttons()
        self._measure_list()

    def _style_buttons(self):
        horizon = self._snapshot.get('horizon', 'today')
        for value, button in self.horizon_buttons.items():
            button.setChecked(value == horizon)
            button.setStyleSheet(button_style('primary' if value == horizon else 'muted', self._theme))
        for value, button in self.filter_buttons.items():
            button.setChecked(value == self._filter)
            button.setStyleSheet(button_style('primary' if value == self._filter else 'secondary', self._theme))

    def _change_horizon(self, horizon):
        if horizon != self._snapshot.get('horizon', 'today'):
            self.horizonChanged.emit(horizon)

    def _set_filter(self, value):
        if value != self._filter:
            self._filter = value
            self._render(force=True)
            self._style_buttons()

    def set_snapshot(self, snapshot: dict):
        self._snapshot = deepcopy(snapshot or {})
        self._zone_name = _text(self._snapshot.get('timezone'), 'UTC')
        try:
            self._zone = ZoneInfo(self._zone_name)
        except (ZoneInfoNotFoundError, ValueError):
            self._zone = timezone.utc
            self._zone_name = 'UTC (timezone unavailable)'
        self._render()
        self._style_buttons()
        self._schedule_expiry()

    def set_state(self, state: str, message=''):
        self._snapshot['state'] = state
        self._snapshot['message'] = message
        self._render()
        self._schedule_expiry()

    def _now(self):
        now = self.clock()
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)

    def _schedule_expiry(self):
        self._expiry_timer.stop()
        end = _instant(self._snapshot.get('valid_until'))
        if end and self._snapshot.get('state') == 'ready':
            delay = (end - self._now()).total_seconds()
            if delay > 0:
                self._expiry_timer.start(min(2_147_000_000, max(1, int(delay * 1000))))

    def _expiry_tick(self):
        self._update_status()
        self._schedule_expiry()

    def _visible_items(self):
        rows = []
        for item in self._snapshot.get('items', ()) or ():
            if not isinstance(item, dict) or not item.get('id'):
                continue
            kind = item.get('kind')
            if self._filter == 'nets' and kind not in ('hf_net', 'local_net'):
                continue
            if self._filter in ('sop', 'operating_window') and kind != self._filter:
                continue
            start = _instant(item.get('start_utc'))
            end = _instant(item.get('end_utc'))
            if start and end:
                rows.append((start, end, item))
        return sorted(rows, key=lambda row: (row[0], str(row[2]['id'])))

    def _render(self, force=False):
        now = self._now()
        rows = self._visible_items()
        future = [start for start, _, _ in rows if start > now]
        next_start = min(future) if future else None
        grouped = []
        for start, end, item in rows:
            group = 'Now' if start <= now < end else ('Next' if start == next_start else 'Later')
            if item.get('kind') == 'sop' and item.get('state') == 'overdue':
                group = 'Now'
            grouped.append((group, item))
        order = {'Now': 0, 'Next': 1, 'Later': 2}
        grouped.sort(key=lambda pair: (order[pair[0]], _instant(pair[1]['start_utc']), str(pair[1]['id'])))
        # Filter and group the complete cached result before limiting the display.
        self._matching_count = len(grouped)
        grouped = grouped[:500]
        # as_of and validity updates do not reconstruct the list or disturb scroll.
        projection = (self._filter, self._zone_name, tuple((group, repr(item)) for group, item in grouped))
        if force or projection != self._projection:
            position = self.scroll.verticalScrollBar().value()
            old_selection = self._selected_id
            with QSignalBlocker(self.list):
                self.list.clear()
                self._rows = {}
                previous = None
                selected_row = None
                for group, item in grouped:
                    if group != previous:
                        heading = QListWidgetItem(group.upper())
                        heading.setFlags(Qt.ItemFlag.NoItemFlags)
                        font = heading.font(); font.setBold(True); heading.setFont(font)
                        heading.setData(Qt.ItemDataRole.UserRole, None)
                        self.list.addItem(heading)
                        previous = group
                    name = _text(item.get('title'), 'Untitled commitment')
                    start = _instant(item.get('start_utc')).astimezone(self._zone)
                    full_context = ' · '.join(filter(None, [_text(item.get('radio_name')), _text(item.get('source_label')), 'Reminder only' if item.get('reminder_only') or item.get('kind') == 'local_net' else '', _text(item.get('what'))]))
                    context = _concise(full_context)
                    text = f'{start:%H:%M}   {name}' + (f'\n{context}' if context else '')
                    entry = QListWidgetItem(text)
                    entry.setToolTip(f'{start:%H:%M}   {name}' + (f'\n{full_context}' if full_context else ''))
                    entry.setData(Qt.ItemDataRole.UserRole, str(item['id']))
                    entry.setIcon(control_icon('net' if item.get('kind') in ('hf_net', 'local_net') else 'sop', self._theme, self.fontMetrics().height(), self.devicePixelRatioF()))
                    self.list.addItem(entry)
                    self._rows[str(item['id'])] = item
                    if str(item['id']) == old_selection:
                        selected_row = self.list.count() - 1
                if selected_row is None and old_selection is None and self._rows:
                    selected_row = next(i for i in range(self.list.count()) if self.list.item(i).data(Qt.ItemDataRole.UserRole))
                if selected_row is not None:
                    self.list.setCurrentRow(selected_row)
                    self._selected_id = self.list.currentItem().data(Qt.ItemDataRole.UserRole)
                else:
                    self._selected_id = None
            self._projection = projection
            self._measure_list()
            self.scroll.verticalScrollBar().setValue(position)
        self.date_label.setText(f'{now.astimezone(self._zone):%A, %B %d} · {self._zone_name}')
        self._update_detail()
        self._update_status()

    def _measure_list(self):
        height = self.list.frameWidth() * 2
        metrics = self.list.fontMetrics()
        for index in range(self.list.count()):
            item = self.list.item(index)
            lines = item.text().count('\n') + 1
            item.setSizeHint(QSize(0, metrics.height() * (lines + 1)))
            height += item.sizeHint().height()
        self.list.setFixedHeight(max(metrics.height() * 3, height + metrics.height()))

    def _selection_changed(self, current, previous):
        self._selected_id = current.data(Qt.ItemDataRole.UserRole) if current else None
        self._update_detail()
        self._update_status()

    def _update_detail(self):
        item = self._rows.get(self._selected_id)
        if not item:
            self.detail_name.setText('No commitment selected')
            self.detail_time.clear(); self.detail_body.clear(); self.compact_summary.clear()
            self.footer_text.setText('No commitment selected')
            return
        name = _text(item.get('title'), 'Untitled commitment')
        start, end = _instant(item.get('start_utc')), _instant(item.get('end_utc'))
        self.detail_name.setText(name)
        time_text = (f'{start.astimezone(self._zone):%H:%M} · no end specified' if item.get('open_ended')
                     else f'{start.astimezone(self._zone):%H:%M}–{end.astimezone(self._zone):%H:%M}')
        self.detail_time.setText(f'{time_text} · {self._zone_name}')
        lines = []
        for title, value in [('What', item.get('what')), ('Why', item.get('why')), ('Where', item.get('where'))]:
            if value: lines.append(f'{title}\n{value}')
        source = ' · '.join(filter(None, [_text(item.get('source_label')), _text(item.get('participation')), _text(item.get('radio_name'))]))
        if source: lines.append(f'Source and participation\n{source}')
        if item.get('reminder_only') or item.get('kind') == 'local_net': lines.append('Reminder only')
        if item.get('conflict'): lines.append('Schedule conflict · review details')
        if item.get('state') == 'overdue': lines.append('Overdue')
        self.detail_body.setText('\n\n'.join(lines))
        self.compact_summary.setText(f'Selected · {name}\n{_concise(_text(item.get("what"), "Review commitment details."))}')
        self.compact_summary.setVisible(self.content.direction() == QBoxLayout.Direction.TopToBottom)
        self.footer_text.setText(f'Selected: {name}')

    def _disabled_reason(self):
        state = self._snapshot.get('state', 'pending')
        if state != 'ready':
            return {'pending': 'Waiting for current agenda.', 'stale': 'Agenda is stale; refresh before opening.', 'error': 'Agenda unavailable; refresh before opening.'}.get(state, 'Agenda is unavailable.')
        valid = _instant(self._snapshot.get('valid_until'))
        if not valid or self._now() >= valid: return 'Agenda expired; refresh before opening.'
        item = self._rows.get(self._selected_id)
        if not item: return 'Select a commitment to open its details.'
        if not item.get('current', False): return 'This commitment is no longer current; refresh before opening.'
        if not isinstance(item.get('route'), dict) or not item['route']: return 'Details are unavailable for this commitment.'
        return ''

    def _update_status(self):
        reason = self._disabled_reason()
        self.open_button.setEnabled(not reason)
        # A nonbreaking blank measures a real text line on platforms where an
        # empty QLabel rounds its font height differently (notably Linux).
        self.reason_label.setText(reason or '\u00a0')
        self.reason_label.setVisible(bool(reason))
        issues = self._snapshot.get('issues', ()) or ()
        message = _text(self._snapshot.get('message'))
        if not message and not self._rows and self._snapshot.get('state') == 'ready':
            message = 'No commitments in this view. Manual operation remains available.'
        limit_message = (f'Showing 500 of {self._matching_count} matching commitments; narrow horizon or choose a type'
                         if self._matching_count > 500 else '')
        # Keep a partial-source warning useful at compact sizes. Full reasons
        # remain available without letting repeated procedure notices grow the
        # header and bury the agenda.
        notices = list(dict.fromkeys(str(i) for i in issues if i))
        visible = notices[:2]
        if len(notices) > 2:
            visible.append(f'{len(notices) - 2} more source notices; hover for details')
        status_text = ' · '.join(filter(None, [message, limit_message, *visible]))
        self.status_label.setText(status_text or '\u00a0')
        self.status_label.setToolTip('\n'.join(notices))
        self.status_label.setVisible(bool(status_text))

    def _open_selected(self):
        self._update_status()
        if not self._disabled_reason():
            self.openRequested.emit(deepcopy(self._rows[self._selected_id]))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.width() < self.fontMetrics().horizontalAdvance('M') * 85
        self.content.setDirection(QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight)
        self.compact_summary.setVisible(compact and bool(self._selected_id))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.FontChange and hasattr(self, 'list'):
            self._measure_list()
