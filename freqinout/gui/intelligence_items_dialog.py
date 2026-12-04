"""Review retained message items and submit explicit operator corrections."""
from __future__ import annotations

import json
import datetime as dt
import html
import textwrap

from PySide6.QtCore import QObject, Qt, Signal, QMargins, QEvent, QTimer, QDate
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QHeaderView, QGridLayout,
    QVBoxLayout, QTextEdit, QWidget, QSizePolicy, QStyle, QDateEdit, QCompleter, QScrollArea, QFrame,
)

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import control_height_for_font, button_height_for_font, button_style, active_app_theme, ThemedItemCheckDelegate, font_derived_widget_height
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed
from freqinout.gui.responsive_geometry import WrappingControlLayout, ContentWidthContainer
from freqinout.gui.theme import control_width_for_text
from freqinout.gui.collapsible_section import CollapsibleSection, compact_disclosure_spacing


def _traffic_preview(row, area, traffic_type, topics=''):
    """Build a bounded tooltip from cached list fields only."""
    def field(value, limit):
        text = ' '.join(str(value or '').split())
        if len(text) > limit:
            text = text[:limit - 1].rstrip() + '…'
        # Qt rich text does not reliably wrap an unbroken callsign or subject.
        return '<br>'.join(html.escape(line) for line in
                           textwrap.wrap(text, width=48, break_long_words=True,
                                         break_on_hyphens=False)) or 'Not reported'

    try:
        stamp = float(row.get('received_ts') or 0)
        received = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if stamp > 0 else 'Not reported'
    except (ValueError, TypeError, OverflowError, OSError):
        received = 'Not reported'
    sender = ' · '.join(str(row.get(key) or '') for key in ('from_call', 'source_family')).strip(' ·')
    return ('<qt><table width="380" cellspacing="2">'
            '<tr><td><b>' + field(row.get('subject'), 120) + '</b></td></tr>'
            '<tr><td><b>From / source:</b> ' + field(sender, 100) + '</td></tr>'
            '<tr><td><b>Received:</b> ' + field(received, 40) + '</td></tr>'
            '<tr><td><b>Reported area:</b> ' + field(area, 100) + '</td></tr>'
            '<tr><td><b>Traffic type:</b> ' + field(traffic_type, 40) + '</td></tr>'
            '<tr><td><b>Topics:</b> ' + field(topics, 120) + '</td></tr>'
            '<tr><td>' + field(row.get('text'), 240) + '</td></tr>'
            '<tr><td><i>Select the item and choose View full report.</i></td></tr>'
            '</table></qt>')


class _Completion(QObject):
    completed = Signal(str, int, object, object)


def _read(db_path, parent_id='', search='', filters=None):
    from freqinout.core.message_intelligence_item_store import read_intelligence_review
    if filters is not None and not parent_id:
        return read_intelligence_review(db_path, search=search, filters=filters)
    if search and not parent_id:
        return read_intelligence_review(db_path, search=search)
    return read_intelligence_review(db_path, parent_id=parent_id)


def _save(db_path, **kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(db_path).submit_intelligence_review(**kwargs).result()


def _python_offset(text, qt_position):
    """Convert Qt UTF-16 cursor units to a Python Unicode offset, without splitting a surrogate pair."""
    units = 0
    for index, char in enumerate(text):
        if units == qt_position:
            return index
        units += 2 if ord(char) > 0xffff else 1
        if units > qt_position:
            raise ValueError('Selection cuts a Unicode character')
    if units == qt_position:
        return len(text)
    raise ValueError('Selection is outside the retained source')


def _display_mapping(raw, displayed):
    """Map normalized Qt display boundaries to raw character boundaries.

    CRLF is one display newline and must never be split by a source boundary.
    An unexpected transformation fails closed instead of guessing offsets.
    """
    chars, boundaries = [], [0]
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == '\r' and index + 1 < len(raw) and raw[index + 1] == '\n':
            chars.append('\n')
            index += 2
        else:
            chars.append('\n' if char in ('\r', '\u2028', '\u2029') else ' ' if char == '\u00a0' else char)
            index += 1
        boundaries.append(index)
    if ''.join(chars) != displayed:
        raise ValueError('Source text cannot be mapped exactly in this editor; grouping is unavailable.')
    return boundaries


class IntelligenceItemsDialog(QDialog):
    collectionChanged = Signal(object)
    collectionStateChanged = Signal(str)

    def __init__(self, db_path, parent=None, *, actor='', parent_id='', embedded=False):
        super().__init__(parent)
        if embedded:
            self.setWindowFlags(Qt.Widget)
        self.setAttribute(Qt.WA_DeleteOnClose,True)
        retain_widget_until_destroyed(self)
        self.db_path = str(db_path)
        self._embedded = embedded
        self._executor = DaemonSerialExecutor(thread_name_prefix='intelligence-review')
        self._write_executor = DaemonSerialExecutor(thread_name_prefix='intelligence-review-write')
        self._saving = False
        self._bridge = _Completion(self)
        self._bridge.completed.connect(self._completed, Qt.QueuedConnection)
        self._closed = False
        self._list_generation = 0
        self._detail_generation = 0
        self._save_generation = 0
        self._rows = ()
        self._visible_rows = ()
        self._included = {}
        self._included_origin = {}
        self._included_row_cache = {}
        self._excluded = {}
        self._has_more = False
        self._query_failed = False
        self._filter_catalog = {}
        self._server_filtering = False
        self._date_bounds = ()
        self._applied_filters = None
        self._requested_filters = None
        self._applied_search = ''
        self._requested_search = ''
        self._list_pending = False
        self._clear_after_save = False
        self._detail = None
        self._pending_spans = None
        self._selected_parent = ''
        self._scope_geometry_pending = False
        self._collapse_generation = None
        self._full_scope_summary = ''
        self.setWindowTitle('Review intelligence items')
        self.resize(1000, 700)
        if embedded:
            outer = QVBoxLayout(self)
        else:
            shell = QVBoxLayout(self); shell.setContentsMargins(0, 0, 0, 0)
            self._standalone_scroll = QScrollArea(self)
            self._standalone_scroll.setWidgetResizable(True)
            self._standalone_scroll.setFrameShape(QFrame.NoFrame)
            content = QWidget(); self._standalone_scroll.setWidget(content)
            shell.addWidget(self._standalone_scroll)
            outer = QVBoxLayout(content)
        self._content_layout = outer
        outer.setSpacing(compact_disclosure_spacing(self))
        self.status = QLabel('Loading intelligence items…')
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        outer.addWidget(self.status)
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('Optional keyword within the selected traffic scope')
        self.search.setAccessibleName('Search retained items')
        self.clear_search = QPushButton('Clear search')
        self.clear_search.setToolTip('Clear the keyword search; traffic filters stay selected.')
        self.clear_search.clicked.connect(self._clear_search)
        self.search.textChanged.connect(self._search_text_changed)
        self.search_button = QPushButton('Apply filters')
        self.search_button.setStyleSheet(button_style('primary', active_app_theme()))
        self.search_button.clicked.connect(self._search_retained)
        self.search.returnPressed.connect(self._search_retained)
        search_row.addWidget(self.search, 1); search_row.addWidget(self.search_button); search_row.addWidget(self.clear_search)
        outer.addLayout(search_row)
        self.scope_group = CollapsibleSection('Identity')
        scope_layout = self.scope_group.layout()
        self._scope_margins = scope_layout.contentsMargins()
        scope_layout.setContentsMargins(QMargins())
        self.scope_controls = QWidget()
        self.scope_flow = WrappingControlLayout(self.scope_controls, alignment=Qt.AlignLeft, constrain_width=True,
            spacing=max(self.style().pixelMetric(QStyle.PM_LayoutHorizontalSpacing), self.fontMetrics().horizontalAdvance('  ')))
        self.from_call_filter = QLineEdit()
        self.message_group_filter = QComboBox(); self.message_group_filter.setEditable(True)
        self.operator_group_filter = QComboBox(); self.operator_group_filter.setEditable(True)
        self.role_filter = QLineEdit()
        self.operator_state_filter = QComboBox()
        self.fema_region_filter = QComboBox()
        self.operator_grid_filter = QLineEdit()
        self.message_type_filter = QComboBox()
        self.message_status_filter = QComboBox()
        self.match_filter = QComboBox()
        self.match_filter.addItem('Match all', 'all'); self.match_filter.addItem('Match any', 'any')
        self._scope_fields = []
        for index, (label, widget) in enumerate((('From callsign', self.from_call_filter),
                ('To', self.message_group_filter), ('Operator group', self.operator_group_filter),
                ('Role', self.role_filter), ('Combine filters', self.match_filter))):
            widget.setAccessibleName(label)
            widget.setMinimumWidth(0)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            field = ContentWidthContainer()
            field_layout = QVBoxLayout(field); field_layout.setContentsMargins(0, 0, 0, 0)
            caption = QLabel(label); caption.setBuddy(widget)
            field_layout.addWidget(caption); field_layout.addWidget(widget)
            self.scope_flow.addWidget(field)
            self._scope_fields.append((field, caption, widget))
        for combo in (self.message_group_filter, self.operator_group_filter, self.match_filter, self.operator_state_filter, self.fema_region_filter):
            combo.setProperty('fio_no_auto_fit', True)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(0)
        self.from_call_filter.setToolTip('Choose a known sender or enter an exact callsign, including any portable suffix.')
        self.message_group_filter.setToolTip('Message destination or group recorded with the received traffic.')
        roster_help = ('Current roster membership and recorded role must match on the same operator, '
                       'including Match any. Role matches a substring; Hub also matches Alt-Hub.')
        self.operator_group_filter.setToolTip(roster_help)
        self.role_filter.setToolTip(roster_help)
        self.match_filter.setToolTip(roster_help + ' Dates, topics, source and locations always narrow the identity matches.')
        self.operator_state_filter.setToolTip('Sender location from the current Operators roster, not the reported event location.')
        self.fema_region_filter.setToolTip('FEMA region derived from the sender’s current roster state. It does not locate the reported event.')

        self.clear_filters = QPushButton('Clear filters')
        self.clear_filters.clicked.connect(self._clear_filters)
        self.match_filter.setAccessibleName('Match')
        if embedded:
            search_row.addWidget(self.clear_filters)
        else:
            clear_field = QWidget()
            clear_layout = QVBoxLayout(clear_field); clear_layout.setContentsMargins(0, 0, 0, 0)
            clear_layout.addStretch(1); clear_layout.addWidget(self.clear_filters)
            self.scope_flow.addWidget(clear_field)
        self.clear_refinements = QPushButton('Clear identity and location')
        self.clear_refinements.clicked.connect(self._clear_refinements)
        scope_layout.addWidget(self.scope_controls)
        scope_layout.addWidget(self.clear_refinements)
        self.clear_refinements.hide()
        self.scope_controls.setVisible(False)
        self.scope_group.toggled.connect(self._toggle_scope)
        self.scope_group.installEventFilter(self)
        self.scope_controls.installEventFilter(self)
        outer.addWidget(self.scope_group)
        for widget in (self.from_call_filter, self.role_filter): widget.textChanged.connect(self._scope_changed)
        for widget in (self.message_group_filter, self.operator_group_filter): widget.editTextChanged.connect(self._scope_changed)
        self.match_filter.currentIndexChanged.connect(self._scope_changed)
        self.details_group = CollapsibleSection('Operator location and message filters')
        details_layout = self.details_group.layout()
        self._details_margins = details_layout.contentsMargins()
        details_layout.setContentsMargins(QMargins())
        self.advanced_controls = QWidget()
        self.advanced_flow = WrappingControlLayout(self.advanced_controls, alignment=Qt.AlignLeft, constrain_width=True,
            spacing=max(self.style().pixelMetric(QStyle.PM_LayoutHorizontalSpacing), self.fontMetrics().horizontalAdvance('  ')))
        self._advanced_fields = []
        for label, control in (('Operator state', self.operator_state_filter),
                ('Operator FEMA region', self.fema_region_filter), ('Operator grid prefix', self.operator_grid_filter),
                ('Message type', self.message_type_filter), ('Message status', self.message_status_filter)):
            control.setAccessibleName(label); control.setMinimumWidth(0)
            control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            field = ContentWidthContainer()
            layout = QVBoxLayout(field); layout.setContentsMargins(0, 0, 0, 0)
            caption = QLabel(label); caption.setBuddy(control)
            layout.addWidget(caption); layout.addWidget(control)
            self.advanced_flow.addWidget(field)
            self._advanced_fields.append((field, caption, control))
            if isinstance(control, QComboBox):
                control.setProperty('fio_no_auto_fit', True)
                control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                control.setMinimumContentsLength(0)
        self.operator_grid_filter.setToolTip('Prefix of the sender’s current grid in Operators; this does not locate the reported event.')
        self.operator_grid_filter.textChanged.connect(self._scope_changed)
        details_layout.addWidget(self.advanced_controls)
        self.advanced_controls.hide()
        self.details_group.toggled.connect(self._toggle_details)
        self.details_group.installEventFilter(self); self.advanced_controls.installEventFilter(self)
        outer.addWidget(self.details_group)
        self.applied_scope_summary = QLabel()
        self.applied_scope_summary.setAccessibleName('Applied identity and location filters')
        self.applied_scope_summary.setWordWrap(False)
        self.applied_scope_summary.setTextFormat(Qt.PlainText)
        self.applied_scope_summary.setMinimumWidth(0)
        self.applied_scope_summary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.applied_scope_summary.installEventFilter(self)
        outer.addWidget(self.applied_scope_summary)
        self.query_controls = QWidget()
        self.query_flow = WrappingControlLayout(self.query_controls, alignment=Qt.AlignLeft, constrain_width=True,
            spacing=max(self.style().pixelMetric(QStyle.PM_LayoutHorizontalSpacing), self.fontMetrics().horizontalAdvance('  ')))
        self.period_filter = QComboBox()
        for label, value in (('All dates', 'all'), ('Last 24 hours', '24h'), ('Last 7 days', '7d'),
                             ('Last 30 days', '30d'), ('Custom dates', 'custom')):
            self.period_filter.addItem(label, value)
        now_utc = dt.datetime.now(dt.timezone.utc)
        today = QDate(now_utc.year, now_utc.month, now_utc.day)
        self.period_filter.setToolTip('Filter by received time in UTC; older records without a received timestamp use their stored event time.')
        self.start_date_filter = QDateEdit(today.addDays(-7))
        self.end_date_filter = QDateEdit(today)
        self._query_fields = []
        self._date_fields = []
        self.source_filter = QComboBox(); self.area_filter = QComboBox(); self.topic_filter = QComboBox(); self.context_filter = QComboBox()
        for label, control in (('Received period (UTC)', self.period_filter),
                ('From date (UTC)', self.start_date_filter), ('Through date (UTC)', self.end_date_filter),
                ('Source', self.source_filter), ('Topic', self.topic_filter),
                ('Reported area', self.area_filter), ('Traffic type', self.context_filter)):
            control.setAccessibleName(label)
            control.setMinimumWidth(0)
            control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            control.setMinimumHeight(control_height_for_font(control))
            if isinstance(control, QComboBox):
                control.setProperty('fio_no_auto_fit', True)
                control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                control.setMinimumContentsLength(0)
            else:
                control.setCalendarPopup(True)
                control.setDisplayFormat('yyyy-MM-dd')
            field = ContentWidthContainer()
            layout = QVBoxLayout(field); layout.setContentsMargins(0, 0, 0, 0)
            caption = QLabel(label); caption.setBuddy(control)
            layout.addWidget(caption); layout.addWidget(control)
            self.query_flow.addWidget(field)
            self._query_fields.append((field, caption, control))
            if isinstance(control, QDateEdit):
                self._date_fields.append(field)
                field.hide()
        self.query_group = None
        if embedded:
            outer.insertWidget(1, self.query_controls)
        else:
            self.query_group = QGroupBox('Traffic scope')
            self.query_group.setCheckable(True); self.query_group.setChecked(False)
            query_layout = QVBoxLayout(self.query_group)
            query_layout.addWidget(self.query_controls)
            self.query_controls.hide()
            self.query_group.toggled.connect(self._toggle_query)
            self.query_group.installEventFilter(self)
            outer.insertWidget(1, self.query_group)
        self.query_controls.installEventFilter(self)
        self.period_filter.currentIndexChanged.connect(self._period_changed)
        self.start_date_filter.dateChanged.connect(self._custom_dates_changed)
        self.end_date_filter.dateChanged.connect(self._custom_dates_changed)
        self.start_date_filter.setToolTip('Custom range starts at 00:00 UTC on this date.')
        self.end_date_filter.setToolTip('Custom range includes this entire UTC date.')
        self.context_help=QLabel('Choose a received period and filters, then Apply filters. Reported area describes the report; operator state/FEMA use the roster. Normal does not verify report facts.')
        self.context_help.setWordWrap(True);outer.addWidget(self.context_help)
        self.index_coverage = QLabel()
        self.index_coverage.setWordWrap(True)
        self.index_coverage.setToolTip('Overall Intelligence index coverage across retained messages, independent of the selected traffic or report scope.')
        self.index_coverage.hide()
        outer.addWidget(self.index_coverage)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(['Include', 'Source', 'Item', 'Reported area', 'Topics', 'Traffic type', 'Excerpt'])
        self.table.setItemDelegateForColumn(0, ThemedItemCheckDelegate(self.table))
        self.table.itemChanged.connect(self._include_changed)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeToContents)
        for column in (2, 5):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        table_floor = control_height_for_font(self.table, floor=28)
        if not embedded:
            table_floor = max(table_floor, self.table.horizontalHeader().sizeHint().height() + 4 * self.table.fontMetrics().height())
        self.table.setMinimumHeight(table_floor)
        outer.addWidget(self.table, 3)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        include_row=QHBoxLayout()
        self.view_full_report = QPushButton('View full report')
        self.view_full_report.setEnabled(False)
        self.view_full_report.clicked.connect(self._view_full_report)
        include_row.addWidget(self.view_full_report)
        self.include_visible=QPushButton('Include visible');self.include_visible.setToolTip('Includes only currently visible rows in the loaded result, at most 200.')
        self.include_visible.clicked.connect(self._include_visible)
        self.clear_included=QPushButton('Exclude all' if embedded else 'Clear included');self.clear_included.clicked.connect(self._clear_included)
        if embedded:
            self.include_visible.setText('Restore matching')
            self.include_visible.setToolTip('Restore all currently visible matches to the collection.')
        self.counts=QLabel();self.counts.setWordWrap(True);self.counts.setTextFormat(Qt.PlainText)
        self.counts.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        include_row.addWidget(self.include_visible);include_row.addWidget(self.clear_included);include_row.addWidget(self.counts,1)
        outer.addLayout(include_row)
        for combo in (self.source_filter,self.area_filter,self.topic_filter,self.context_filter):combo.currentIndexChanged.connect(self._facet_changed)
        for combo in (self.operator_state_filter, self.fema_region_filter, self.message_type_filter, self.message_status_filter): combo.currentIndexChanged.connect(self._scope_changed)
        self.source_disclosure = QGroupBox('Original retained source')
        self.source_disclosure.setCheckable(True)
        self.source_disclosure.setChecked(False)
        source_layout = QVBoxLayout(self.source_disclosure)
        self.source = QPlainTextEdit()
        self.source.setReadOnly(True)
        self.source.setPlaceholderText('Select an item to load its original source.')
        source_layout.addWidget(self.source)
        self.source.setVisible(False)
        self.source_disclosure.toggled.connect(self.source.setVisible)
        outer.addWidget(self.source_disclosure, 0)
        self.source_disclosure.setVisible(not embedded)
        self.review_controls = QWidget()
        review_controls_layout = QVBoxLayout(self.review_controls)
        review_controls_layout.setContentsMargins(0, 0, 0, 0)
        review = QFormLayout()
        self.actor = QLineEdit(str(actor or '').strip())
        self.actor.setPlaceholderText('Reviewer callsign or name (required)')
        self.reason = QLineEdit()
        self.reason.setPlaceholderText('Reason for correction (required)')
        self.context = QComboBox()
        self.context.addItem('Choose traffic type…', None)
        for kind, label in [('real', 'Normal'), ('exercise', 'Exercise'), ('test', 'Test'), ('unknown', 'Needs review')]:
            self.context.addItem(label, kind)
        self.context.setCurrentIndex(0)
        review.addRow('Reviewer', self.actor)
        review.addRow('Reason', self.reason)
        review.addRow('Set traffic type', self.context)
        review_controls_layout.addLayout(review)
        self.save_context = QPushButton('Save correction')
        self.keep_one = QPushButton('Keep as one report')
        self.split_selection = QPushButton('Split at selection')
        self.join_selected = QPushButton('Join included items')
        self.join_selected.setToolTip('Join checked adjacent items from one retained source. Separate messages keep their own identities.')
        self.save_grouping = QPushButton('Save grouping')
        self.refresh = QPushButton('Refresh')
        for buttons in ((self.save_context, self.keep_one, self.split_selection),
                        (self.join_selected, self.save_grouping, self.refresh)):
            actions = QHBoxLayout()
            for button in buttons:
                button.setMinimumHeight(button_height_for_font(button))
                actions.addWidget(button)
            review_controls_layout.addLayout(actions)
        outer.addWidget(self.review_controls)
        self.review_controls.setVisible(not embedded)
        for editor in (self.actor, self.reason, self.context):
            editor.setMinimumHeight(control_height_for_font(editor))
        self.save_context.clicked.connect(self._save_correction)
        self.keep_one.clicked.connect(self._preview_one)
        self.split_selection.clicked.connect(self._preview_split)
        self.join_selected.clicked.connect(self._preview_join)
        self.save_grouping.clicked.connect(self._save_grouping)
        self.refresh.clicked.connect(self.reload)
        self.save_grouping.setEnabled(False)
        self.save_context.setStyleSheet(button_style('primary',active_app_theme()))
        self.reload(parent_id=parent_id)

    def _toggle_scope(self, expanded):
        self.scope_controls.setVisible(expanded)
        self.clear_refinements.setVisible(expanded)
        self.scope_group.layout().setContentsMargins(self._scope_margins if expanded else QMargins())
        self._queue_scope_geometry()

    def _toggle_query(self, expanded):
        self.query_controls.setVisible(expanded)
        self._queue_scope_geometry()

    def _toggle_details(self, expanded):
        self.advanced_controls.setVisible(expanded)
        self.details_group.layout().setContentsMargins(self._details_margins if expanded else QMargins())
        self._queue_scope_geometry()

    def eventFilter(self, watched, event):
        if watched is getattr(self, 'applied_scope_summary', None) and event.type() in (QEvent.Resize, QEvent.FontChange, QEvent.StyleChange):
            self._display_scope_summary()
        if event.type() in (QEvent.LayoutRequest, QEvent.FontChange, QEvent.StyleChange, QEvent.Show):
            self._queue_scope_geometry()
        elif event.type() == QEvent.Resize and event.size().width() != event.oldSize().width():
            self._queue_scope_geometry()
        return super().eventFilter(watched, event)

    def _queue_scope_geometry(self):
        if self._closed or self._scope_geometry_pending:
            return
        self._scope_geometry_pending = True
        QTimer.singleShot(0, self._sync_scope_geometry)

    def _sync_scope_geometry(self):
        self._scope_geometry_pending = False
        if self._closed:
            return
        spacing = compact_disclosure_spacing(self)
        if self._content_layout.spacing() != spacing:
            self._content_layout.setSpacing(spacing)
        if not self._embedded:
            table_floor = max(control_height_for_font(self.table, floor=28), self.table.horizontalHeader().sizeHint().height() + 4 * self.table.fontMetrics().height())
            if self.table.minimumHeight() != table_floor:
                self.table.setMinimumHeight(table_floor)
        # The global font guard supplies an explicit title-only minimum while
        # collapsed. Republish the expanded content floor so Qt cannot use that
        # old title minimum to compress the field grid into a sliver.
        expanded = self.scope_group.isChecked()
        spacing = max(self.style().pixelMetric(QStyle.PM_LayoutHorizontalSpacing), self.fontMetrics().horizontalAdvance('  '))
        if self.scope_flow.spacing() != spacing:
            self.scope_flow.setSpacing(spacing)
        if self.query_flow.spacing() != spacing:
            self.query_flow.setSpacing(spacing)
        for field, caption, control in self._query_fields:
            text = control.currentText() if isinstance(control, QComboBox) else control.date().toString('yyyy-MM-dd')
            width = max(caption.sizeHint().width(), control_width_for_text(control, text),
                        control_width_for_text(control, '0' * 12))
            field.setContentWidth(width, caption.sizeHint().width())
        query_height = self.query_flow.heightForWidth(max(1, self.query_controls.width())) if self.query_group is None or self.query_group.isChecked() else 0
        if self.query_controls.minimumHeight() != query_height:
            self.query_controls.setMinimumHeight(query_height)
        if self.advanced_flow.spacing() != spacing:
            self.advanced_flow.setSpacing(spacing)
        for field, caption, control in self._advanced_fields:
            text = control.currentText() if isinstance(control, QComboBox) else control.text()
            field.setContentWidth(max(caption.sizeHint().width(), control_width_for_text(control, text),
                                      control_width_for_text(control, '0' * 10)), caption.sizeHint().width())
        advanced_height = self.advanced_flow.heightForWidth(max(1, self.advanced_controls.width())) if self.details_group.isChecked() else 0
        if self.advanced_controls.minimumHeight() != advanced_height:
            self.advanced_controls.setMinimumHeight(advanced_height)
        title_floor = font_derived_widget_height(self.details_group, vertical_padding=12, floor=32, include_size_hints=False)
        details_height = max(title_floor, self.details_group.minimumSizeHint().height()) if self.details_group.isChecked() else title_floor
        if self.details_group.minimumHeight() != details_height:
            self.details_group.setMinimumHeight(details_height)
            self.details_group.updateGeometry()
        available = max(1, self.scope_controls.width())
        for field, caption, control in self._scope_fields:
            text = control.currentText() if isinstance(control, QComboBox) else control.text()
            # Combine's two options must remain readable after either selection.
            texts = [control.itemText(i) for i in range(control.count())] if control is self.match_filter else [text]
            width = max(caption.sizeHint().width(), *(control_width_for_text(control, value) for value in texts))
            if control is not self.match_filter:
                width = max(width, control_width_for_text(control, '0' * 10))
            field.setContentWidth(width, caption.sizeHint().width())
        body_height = self.scope_flow.heightForWidth(available) if expanded else 0
        if self.scope_controls.minimumHeight() != body_height:
            self.scope_controls.setMinimumHeight(body_height)
        title_height = font_derived_widget_height(self.scope_group, vertical_padding=12, floor=32, include_size_hints=False)
        height = max(title_height, self.scope_group.minimumSizeHint().height()) if expanded else title_height
        if self.scope_group.minimumHeight() != height:
            self.scope_group.setMinimumHeight(height)
            self.scope_group.updateGeometry()

    def _submit(self, job_kind, generation, function, *args, **kwargs):
        executor = self._write_executor if job_kind == 'save' else self._executor
        submit_gui_work(self,executor,function,args,kwargs,job_kind,generation)

    def _publish_completion(self,*values):
        self._bridge.completed.emit(*values)

    def reload(self, *, parent_id='', search=None, filters=None):
        self._list_generation += 1
        self._detail_generation += 1
        self._selected_parent = ''
        self._detail = None
        self._pending_spans = None
        self.save_grouping.setEnabled(False)
        self.source.clear()
        self.status.setText('Loading intelligence items…')
        self._requested_parent = str(parent_id or '')
        self._requested_search=self._applied_search if search is None else str(search).strip()
        self._requested_filters = dict(self._applied_filters) if filters is None and self._applied_filters is not None else (dict(filters) if filters is not None else None)
        self._list_pending=True
        self._query_failed = True
        self.table.setEnabled(False);self.include_visible.setEnabled(False);self.clear_included.setEnabled(False)
        self._update_counts()
        kwargs = {}
        if self._requested_search: kwargs['search'] = self._requested_search
        if self._requested_filters is not None: kwargs['filters'] = dict(self._requested_filters)
        self._submit('list', self._list_generation, _read, self.db_path, **kwargs)

    def _view_full_report(self):
        if self._active_row() is not None:
            self.source_disclosure.setVisible(True)
            self.source_disclosure.setChecked(True)
            self.source.setFocus()

    def _selection_changed(self):
        selected = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        self.view_full_report.setEnabled(bool(selected))
        self._pending_spans = None
        self.save_grouping.setEnabled(False)
        self._detail_generation += 1
        self._detail = None
        self.source.clear()
        if not selected:
            self._selected_parent = ''
            return
        active=self._active_row()
        if active is None:return
        parent = active['parent_id']
        self._selected_parent = parent
        self.status.setText('Loading retained source…')
        self._submit('detail', self._detail_generation, _read, self.db_path, parent_id=parent)

    def _completed(self, kind, generation, value, error):
        if self._closed:
            return
        current = {'list': self._list_generation, 'detail': self._detail_generation, 'save': self._save_generation}[kind]
        if generation != current:
            return
        if kind == 'save':
            self._saving = False
            self.save_context.setEnabled(True)
            self.save_grouping.setEnabled(bool(self._pending_spans))
        if kind=='list':
            self._list_pending=False
            self.table.setEnabled(True);self.include_visible.setEnabled(True);self.clear_included.setEnabled(True)
        if error is not None:
            if kind == 'list': self._collapse_generation = None
            self.status.setText(f'Unable to {"save" if kind == "save" else "load"}: {error}')
            if kind=='save' and self._clear_after_save:
                self._clear_after_save=False;self.reload(search='')
            elif kind == 'list':
                self._update_counts()
            return
        if kind == 'list':
            self._query_failed = False
            self._applied_search=self._requested_search
            self._applied_filters = dict(self._requested_filters) if self._requested_filters is not None else None
            if generation == self._collapse_generation and not self._scope_is_pending():
                self.scope_group.setChecked(False); self.details_group.setChecked(False)
            self._collapse_generation = None
            self._has_more = bool(value.get('has_more'))
            self._filter_catalog = dict(value.get('filter_choices', {}))
            self._server_filtering = all(key in self._filter_catalog for key in ('sources', 'topics', 'areas'))
            self._set_scope_choices(self._filter_catalog)
            self.scope_group.setToolTip('Showing the first 1,000 suggestions; type a group if absent.' if value.get('filter_choices_truncated') else '')
            self._rows = tuple(value.get('rows', ()))
            current={str(row.get('item_id','')):self._fingerprint(row) for row in self._rows}
            prior=len(self._included)
            self._included={key:revision for key,revision in self._included.items()
                            if (key in current and current[key]==revision)
                            or (key not in current and self._included_origin.get(key,self._applied_search)!=self._applied_search)}
            self._included_origin={key:origin for key,origin in self._included_origin.items() if key in self._included}
            self._included_row_cache = {key: row for key, row in self._included_row_cache.items() if key in self._included}
            for row in self._rows:
                key = str(row.get('item_id', ''))
                if key in self._included:
                    self._included_row_cache[key] = dict(row)
            removed=prior-len(self._included)
            self._set_filter_choices()
            self._apply_filters()
            coverage=value.get('coverage',{})
            if all(key in coverage for key in ('visible_parents', 'indexed_visible_parents')):
                visible, indexed = coverage['visible_parents'], coverage['indexed_visible_parents']
                self.index_coverage.setText(f'Intelligence indexed {indexed:,} of {visible:,} retained messages. Apply filters to refresh.')
                self.index_coverage.show()
            else:
                self.index_coverage.clear(); self.index_coverage.hide()
            progress=f" Full sources: {coverage.get('full_parents',0)}; incomplete previews: {coverage.get('partial_parents',0)}." if coverage else ''
            if coverage.get('observation_history_pending'):progress += ' Observation history indexing pending.'
            more=' More retained matches are available; narrow the dates or filters.' if value.get('has_more') else ''
            pruning=f' {removed} included item(s) were removed because the source changed or no longer appears in its search.' if removed else ''
            detail=f'{len(self._rows)} items loaded (maximum 200). Choose filters and select Apply filters; keyword search is optional.'+more+progress+pruning
            self.status.setToolTip(detail)
            self.status.setText((f'{len(self._rows)} items loaded (maximum 200). '+('More matches available; narrow dates or filters. ' if value.get('has_more') else '')+pruning) if self._embedded else detail)
            if self._requested_parent:
                for index,row in enumerate(self._visible_rows):
                    if row.get('parent_id')==self._requested_parent:
                        self.table.selectRow(index)
                        if not self._selected_parent:self._selection_changed()
                        break
        elif kind == 'detail':
            if value.get('parent_id') != self._selected_parent:
                return
            raw = value.get('text', '')
            if not isinstance(raw, str) or len(raw.encode('utf-8')) > 1024 * 1024:
                self._detail = None
                self.status.setText('Source exceeds the 1 MiB review limit; grouping is unavailable.')
                return
            self._detail = value
            self.source.setPlainText(raw)
            row = self._active_row()
            item_id = row['item_id'] if row else ''
            item = next((item for item in value.get('items', ()) if item.get('item_id') == item_id), {})
            context = item.get('context') or {}
            if not context and row:context={'kind':row.get('context_kind','unknown'),'conflicted':row.get('conflicted',False),'reason':row.get('context_reason','')}
            reason=self._context_explanation(context.get('kind','unknown'),context.get('conflicted',False),context.get('reason',''))
            prefix='Review the retained source. Grouping changes require context review. ' if value.get('body_complete') else 'Source is incomplete; grouping is unavailable. '
            self.status.setText(prefix+reason)
        else:
            self.status.setText('Correction saved; refreshing items.')
            clear=self._clear_after_save;self._clear_after_save=False
            self.reload(parent_id=self._selected_parent,search='' if clear else None)

    @staticmethod
    def _context_label(kind, conflicted=False):
        if str(kind or 'unknown')=='unknown':return 'Needs review' if conflicted else 'Normal'
        return {'real':'Normal','exercise':'Exercise','test':'Test'}.get(str(kind), 'Needs review')

    @classmethod
    def _context_explanation(cls, kind, conflicted, reason):
        kind=str(kind or 'unknown');reason=str(reason or '').strip()
        if kind=='unknown' and not conflicted and reason in ('','unmarked'):
            return 'Normal traffic — no exercise or test marker was found.'
        if kind=='unknown' and conflicted:
            if 'incomplete' in reason.lower() or 'large' in reason.lower():
                base='Needs review: the retained source is incomplete or too large to classify fully.'
            elif 'conflict' in reason.lower() or 'mixed' in reason.lower():
                base='Needs review: the source contains conflicting traffic-context assertions.'
            else:base='Needs review: the traffic context requires a reviewer decision.'
        else:
            base=cls._context_label(kind,conflicted)+': a source or reviewer marked this traffic context.'
        known={'','unmarked','explicit context assertion','conflicting context assertions','conflicting header and item contexts','mixed or conflicting item contexts','incomplete body context','input too large to classify'}
        return base + (f' Recorded reason: {reason}' if reason not in known else '')

    @staticmethod
    def _reported_states(row):
        values=row.get('reported_states',())
        if not isinstance(values,(tuple,list)):values=()
        result=[]
        for value in values:
            state=str(value or '').strip().upper()
            if state and state not in result:result.append(state)
        if not result:
            fallback=str(row.get('state') or '').strip().upper()
            if fallback:result.append(fallback)
        return tuple(result)

    @classmethod
    def _area_keys(cls,row):
        states=cls._reported_states(row)
        if states:return states
        return (str(row.get('grid') or '').strip().upper(),)

    @classmethod
    def _area_key(cls,row):
        return cls._area_keys(row)[0]

    @staticmethod
    def _fingerprint(row):
        return (str(row.get('parent_id','')),str(row.get('parent_revision','')))

    @staticmethod
    def _topics(row):
        topics=row.get('topics',())
        if isinstance(topics,str):
            try:topics=json.loads(topics)
            except (ValueError,TypeError):topics=()
        return tuple(str(value) for value in topics) if isinstance(topics,(list,tuple)) else ()

    def _period_changed(self, *_):
        period = self.period_filter.currentData()
        for field in self._date_fields:
            field.setVisible(period == 'custom')
        if period == 'all':
            self._date_bounds = ()
        elif period == 'custom':
            self._custom_dates_changed()
            return
        else:
            now = int(dt.datetime.now(dt.timezone.utc).timestamp())
            self._date_bounds = (now - {'24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400}[period], now)
        self._scope_changed()

    def _custom_dates_changed(self, *_):
        if self.period_filter.currentData() != 'custom':
            return
        start, end = self.start_date_filter.date(), self.end_date_filter.date().addDays(1)
        self._date_bounds = tuple(int(dt.datetime(day.year(), day.month(), day.day(), tzinfo=dt.timezone.utc).timestamp())
                                  for day in (start, end))
        self._scope_changed()

    def _scope_values(self):
        values = {'from_call': self.from_call_filter.text().strip(),
                  'message_group': self.message_group_filter.currentText().strip(),
                  'operator_group': self.operator_group_filter.currentText().strip(),
                  'role': self.role_filter.text().strip(), 'match': self.match_filter.currentData()}
        if self._date_bounds:
            values.update(zip(('start_ts', 'end_ts'), self._date_bounds))
        for key, control in (('operator_state', self.operator_state_filter), ('fema_region', self.fema_region_filter),
                             ('message_type', self.message_type_filter), ('status', self.message_status_filter)):
            if control.currentData() not in (None, ''):
                values[key] = control.currentData()
        if self.operator_grid_filter.text().strip():
            values['operator_grid'] = self.operator_grid_filter.text().strip().upper()
        if self._server_filtering:
            for key, control in (('source', self.source_filter), ('topic', self.topic_filter),
                                 ('area', self.area_filter), ('traffic_type', self.context_filter)):
                if control.currentData() is not None:
                    values[key] = control.currentData()
        return values

    def _facet_changed(self, *_):
        # Legacy test/read providers without a scope catalogue retain their
        # bounded local model; the production worker always supplies catalogues.
        if self._server_filtering:
            self._scope_changed()
        else:
            self._apply_filters()

    def _scope_is_pending(self):
        defaults = {'from_call': '', 'message_group': '', 'operator_group': '', 'role': '', 'match': 'all'}
        return (self.search.text().strip() != self._applied_search or
                self._scope_values() != (self._applied_filters or defaults))

    def _refresh_scope_summary(self):
        applied = self._applied_filters or {}
        draft = self._scope_values()
        identity = ('from_call', 'message_group', 'operator_group', 'role')
        location = ('operator_state', 'fema_region', 'operator_grid')
        advanced = ('message_type', 'status')
        def changed(keys):
            return any(str(draft.get(k) or '') != str(applied.get(k) or '') for k in keys)
        self.scope_group.setSummary(sum(bool(applied.get(k)) for k in identity), changed(identity + ('match',)) if applied else changed(identity) or draft.get('match') != 'all')
        self.details_group.setSummary(sum(bool(applied.get(k)) for k in location + advanced), changed(location + advanced))
        labels = {'from_call':'From', 'message_group':'To', 'operator_group':'Group', 'role':'Role',
                  'operator_state':'Operator state', 'fema_region':'FEMA', 'operator_grid':'Grid',
                  'message_type':'Message type', 'status':'Status'}
        parts = [labels[key] + ': ' + str(applied[key]) for key in identity + location + advanced if applied.get(key)]
        if parts and applied.get('match') == 'any': parts.append('Match any identity')
        text = 'Applied: ' + (' · '.join(parts) if parts else 'No identity or location refinements')
        self._full_scope_summary = text
        self._display_scope_summary()
        tooltip_text = text if len(text) <= 1200 else text[:1199] + '…'
        lines = textwrap.wrap(tooltip_text, width=48, break_long_words=True, break_on_hyphens=False)
        self.applied_scope_summary.setToolTip('<qt>' + '<br>'.join(html.escape(line) for line in lines) + '</qt>')
        self.applied_scope_summary.setAccessibleDescription(text)

    def _display_scope_summary(self):
        if hasattr(self, 'applied_scope_summary'):
            label = self.applied_scope_summary
            label.setText(label.fontMetrics().elidedText(self._full_scope_summary, Qt.ElideRight, max(0, label.contentsRect().width())))

    def _scope_changed(self, *_):
        if self._closed: return
        self._queue_scope_geometry()
        self._refresh_scope_summary()
        if self._scope_is_pending():
            self.status.setText('Filters changed; select Apply filters to update matches.')
            self._update_counts()
        elif not self._list_pending:
            self._update_counts()

    def _search_retained(self):
        if self._saving: return
        term = self.search.text().strip(); filters = self._scope_values()
        if self._date_bounds and self._date_bounds[0] >= self._date_bounds[1]:
            self.status.setText('Choose an end date on or after the start date.'); self._update_counts(); return
        if filters == {'from_call': '', 'message_group': '', 'operator_group': '', 'role': '', 'match': 'all'} and self._applied_filters is None: filters = None
        if self._list_pending and self._requested_search == term and self._requested_filters == filters: return
        self.reload(search=term, filters=filters)
        self._collapse_generation = self._list_generation

    def _search_text_changed(self, text):
        if not str(text).strip() and not self._saving and (self._applied_search or (self._list_pending and self._requested_search)):
            self.reload(search='', filters=self._applied_filters)
        else:
            self._scope_changed()

    def _clear_search(self):
        if self.search.text(): self.search.clear()
        elif self._applied_search: self.reload(search='', filters=self._applied_filters)

    def _clear_refinements(self):
        self.from_call_filter.clear(); self.message_group_filter.setEditText('')
        self.operator_group_filter.setEditText(''); self.role_filter.clear(); self.match_filter.setCurrentIndex(0)
        self.operator_state_filter.setCurrentIndex(0); self.fema_region_filter.setCurrentIndex(0)
        self.operator_grid_filter.clear()
        self._scope_changed()

    def _clear_filters(self):
        self.search.blockSignals(True); self.search.clear(); self.search.blockSignals(False)
        self.from_call_filter.clear(); self.message_group_filter.setEditText('')
        self.operator_group_filter.setEditText(''); self.role_filter.clear(); self.match_filter.setCurrentIndex(0)
        for combo in (self.source_filter, self.area_filter, self.topic_filter, self.context_filter,
                      self.operator_state_filter, self.fema_region_filter, self.period_filter,
                      self.message_type_filter, self.message_status_filter): combo.setCurrentIndex(0)
        self.operator_grid_filter.clear()
        self._search_retained()

    def _set_scope_choices(self, choices):
        for editor, key in ((self.from_call_filter, 'from_calls'), (self.role_filter, 'roles')):
            values = [str(value) for value in choices.get(key, ()) if value]
            completer = editor.completer()
            if completer is None:
                completer = QCompleter(values, editor)
                completer.setCaseSensitivity(Qt.CaseInsensitive)
                completer.setFilterMode(Qt.MatchContains)
                editor.setCompleter(completer)
            else:
                completer.model().setStringList(values)
        for combo, key in ((self.message_group_filter, 'message_groups'), (self.operator_group_filter, 'operator_groups')):
            current = combo.currentText(); combo.blockSignals(True)
            combo.clear(); combo.addItem(''); combo.addItems([str(v) for v in choices.get(key, ()) if v])
            combo.setEditText(current); combo.blockSignals(False)

    def _set_filter_choices(self):
        if self._server_filtering:
            choices = ((self.source_filter, 'All sources', self._filter_catalog['sources']),
                       (self.area_filter, 'All reported areas', self._filter_catalog['areas']),
                       (self.topic_filter, 'All topics', self._filter_catalog['topics']),
                       (self.context_filter, 'All traffic types', self._filter_catalog.get('traffic_types', ('Normal', 'Exercise', 'Test', 'Needs review'))),
                       (self.operator_state_filter, 'All operator states', self._filter_catalog.get('operator_states', ())),
                       (self.fema_region_filter, 'All FEMA regions', self._filter_catalog.get('fema_regions', tuple(f'R{i:02}' for i in range(1, 11)))),
                       (self.message_type_filter, 'All message types', self._filter_catalog.get('message_types', ())),
                       (self.message_status_filter, 'All message statuses', self._filter_catalog.get('statuses', ())))
        else:
            choices=((self.source_filter,'All sources',sorted({str(r.get('source_family') or 'Unknown') for r in self._rows})),
                 (self.area_filter,'All areas',sorted({area for r in self._rows for area in self._area_keys(r)})),
                 (self.topic_filter,'All topics',sorted({topic for r in self._rows for topic in self._topics(r)})),
                 (self.context_filter,'All traffic types',sorted({self._context_label(r.get('context_kind'),r.get('conflicted',False)) for r in self._rows})))
        for combo,all_label,values in choices:
            old=combo.currentData();combo.blockSignals(True);combo.clear();combo.addItem(all_label,None)
            for value in values:combo.addItem('Not reported' if value == '__UNREPORTED__' else value or 'Not reported',value)
            if old is not None and combo.findData(old)<0:combo.addItem((old or 'Not reported')+(' (not in catalogue)' if self._server_filtering else ' (no loaded matches)'),old)
            combo.setCurrentIndex(max(0,combo.findData(old)));combo.blockSignals(False)

    def _apply_filters(self,*_):
        if self._closed:return
        previous=self._active_row()
        previous_id=str(previous.get('item_id','')) if previous else ''
        self._clear_preview()
        source,area,topic,context=(self.source_filter.currentData(),self.area_filter.currentData(),self.topic_filter.currentData(),self.context_filter.currentData())
        self._visible_rows=tuple(self._rows) if self._server_filtering else tuple(row for row in self._rows
            if (source is None or str(row.get('source_family') or 'Unknown')==source)
            and (area is None or area in self._area_keys(row))
            and (topic is None or topic in self._topics(row))
            and (context is None or self._context_label(row.get('context_kind'),row.get('conflicted',False))==context))
        if self._embedded:
            self._included = {str(row.get('item_id', '')): self._fingerprint(row) for row in self._visible_rows
                              if self._excluded.get(str(row.get('item_id', ''))) != self._fingerprint(row)}
            self._included_row_cache = {str(row.get('item_id', '')): dict(row) for row in self._visible_rows
                                        if str(row.get('item_id', '')) in self._included}
        self.table.blockSignals(True);self.table.setRowCount(len(self._visible_rows));active_index=None
        for index,row in enumerate(self._visible_rows):
            key=str(row.get('item_id',''));check=QTableWidgetItem()
            check.setFlags(Qt.ItemIsEnabled|Qt.ItemIsSelectable|Qt.ItemIsUserCheckable)
            check.setData(Qt.UserRole,key);check.setCheckState(Qt.Checked if key in self._included else Qt.Unchecked)
            self.table.setItem(index,0,check)
            label=' · '.join(str(row.get(k,'') or '') for k in ('from_call','subject')).strip(' ·')
            context_label=self._context_label(row.get('context_kind'),row.get('conflicted',False))
            states=self._reported_states(row);grid=str(row.get('grid') or '').strip().upper()
            area=' · '.join(part for part in (', '.join(states),grid) if part) or 'Not reported'
            for col,value in enumerate((label,row.get('ordinal',''),area,', '.join(self._topics(row)),context_label,row.get('text','')),1):
                item=QTableWidgetItem(str(value or ''))
                item.setToolTip(str(value or ''))
                if col==1:item.setToolTip(label)
                if col==5:item.setToolTip(self._context_explanation(row.get('context_kind'),row.get('conflicted',False),row.get('context_reason','')))
                if col==6 or (col in (1, 4) and (len(str(value or '')) > 80 or '<' in str(value or ''))):
                    item.setToolTip(_traffic_preview(row, area, context_label, ', '.join(self._topics(row))))
                self.table.setItem(index,col,item)
            if key==previous_id:active_index=index
        if active_index is not None:self.table.selectRow(active_index)
        self.table.blockSignals(False)
        self.view_full_report.setEnabled(bool(self.table.selectionModel().selectedRows()))
        if previous_id and active_index is None:
            self._detail_generation+=1;self._detail=None;self._selected_parent='';self.source.clear()
        self._update_counts()

    def _update_counts(self):
        self._refresh_scope_summary()
        visible={str(row.get('item_id','')) for row in self._visible_rows}
        hidden=len(set(self._included)-visible)
        query=self._applied_search
        summary=(' · search: '+(query[:60]+'…' if len(query)>60 else query)) if query else ''
        applied = self._applied_filters or {}
        identities = [f'{label}: {applied.get(key)}' for key, label in
                      (('from_call', 'From'), ('message_group', 'To'),
                       ('operator_group', 'Operator group'), ('role', 'Role')) if applied.get(key)]
        if identities: summary += ' · ' + ' / '.join(identities) + ' (' + str(applied.get('match', 'all')) + ')'
        scope_values = dict(applied)
        if scope_values.get('area') == '__UNREPORTED__': scope_values['area'] = 'Not reported'
        scope = [f'{label}: {scope_values[key]}' for key, label in (('source', 'Source'), ('topic', 'Topic'),
                 ('area', 'Reported area'), ('traffic_type', 'Traffic type'), ('operator_state', 'Operator state'),
                 ('fema_region', 'FEMA'), ('operator_grid', 'Operator grid'), ('message_type', 'Message type'),
                 ('status', 'Message status')) if key in applied]
        if applied.get('start_ts') is not None:
            start = dt.datetime.fromtimestamp(applied['start_ts'], dt.timezone.utc).strftime('%Y-%m-%d %H:%M')
            end = dt.datetime.fromtimestamp(applied['end_ts'], dt.timezone.utc).strftime('%Y-%m-%d %H:%M')
            if applied['start_ts'] % 86400 == 0 and applied['end_ts'] % 86400 == 0:
                through = dt.datetime.fromtimestamp(applied['end_ts'] - 1, dt.timezone.utc).strftime('%Y-%m-%d')
                scope.insert(0, f'Received UTC: {start[:10]} through {through}')
            else:
                scope.insert(0, f'Received UTC: {start} to {end}')
        if scope: summary += ' · ' + ' / '.join(scope)

        if self._embedded:
            excluded=len(self._visible_rows)-len(self._included)
            cap=' · more matches available; refine dates or filters to 200 or fewer' if self._has_more else ' · limit 200'
            pending=' · filters pending' if self._scope_is_pending() else ''
            self.counts.setText(f'{len(self._visible_rows)} matching · {len(self._included)} included · {excluded} excluded'+cap+pending+summary)
        else:
            self.counts.setText(f'{len(self._visible_rows)} visible / {len(self._rows)} loaded · {len(self._included)} included ({hidden} hidden) · limit 200'+summary)
        self.counts.setToolTip('Current retained-text search: '+query if query else 'Showing the latest loaded items; maximum 200.')
        blocked = self._embedded and (self._has_more or self._list_pending or self._query_failed or self._scope_is_pending())
        reason = ''
        if self._embedded:
            if self._list_pending:
                reason = 'Traffic is loading. Wait for the selected scope to finish before continuing.'
            elif self._query_failed:
                reason = 'Traffic could not be loaded. Return to Traffic and retry Apply filters.'
            elif self._scope_is_pending():
                reason = 'Traffic filters have changed. Select Apply filters before continuing.'
            elif self._has_more:
                reason = f'{len(self._visible_rows)} items are shown, with more matches available. Narrow the received dates or filters and Apply filters before continuing.'
            elif not self._included:
                reason = 'No traffic is included. Return to Traffic and adjust the filters or restore matching items.'
        self.collectionStateChanged.emit(reason)
        self.collectionChanged.emit(() if blocked else tuple(dict(self._included_row_cache[key]) for key in sorted(self._included) if key in self._included_row_cache))

    def set_collection_included(self, item_id, included):
        """Mirror an assessment decision through the existing cached checkbox path."""
        if self._closed or self._list_pending or self._query_failed or self._scope_is_pending():
            return False
        key = str(item_id)
        for index, row in enumerate(self._visible_rows):
            if str(row.get('item_id', '')) == key:
                item = self.table.item(index, 0)
                if item is None:
                    return False
                item.setCheckState(Qt.Checked if included else Qt.Unchecked)
                return True
        return False

    def _include_changed(self,item):
        if self._closed or item.column()!=0:return
        key=str(item.data(Qt.UserRole) or '')
        row=next((r for r in self._visible_rows if str(r.get('item_id',''))==key),None)
        if not row:return
        if self._embedded:
            if item.checkState() == Qt.Checked: self._excluded.pop(key, None)
            else: self._excluded[key] = self._fingerprint(row)
        if item.checkState()==Qt.Checked:
            self._included[key]=self._fingerprint(row);self._included_origin.setdefault(key,self._applied_search)
            self._included_row_cache[key]=dict(row)
        else:
            self._included.pop(key,None);self._included_origin.pop(key,None);self._included_row_cache.pop(key,None)
        self._clear_preview();self._update_counts()

    def _include_visible(self):
        if self._embedded:
            for row in self._visible_rows: self._excluded.pop(str(row.get('item_id', '')), None)
        for row in self._visible_rows:
            key=str(row['item_id']);self._included[key]=self._fingerprint(row);self._included_origin.setdefault(key,self._applied_search);self._included_row_cache[key]=dict(row)
        self._apply_filters()

    def _clear_included(self):
        if self._embedded:
            for row in self._visible_rows: self._excluded[str(row.get('item_id', ''))] = self._fingerprint(row)
        self._included.clear();self._included_origin.clear();self._included_row_cache.clear();self._apply_filters()

    def _selected_rows(self):
        return [self._visible_rows[i.row()] for i in self.table.selectionModel().selectedRows() if 0<=i.row()<len(self._visible_rows)]

    def _active_row(self):
        selected=self._selected_rows()
        current=self.table.currentRow()
        if 0<=current<len(self._visible_rows) and self._visible_rows[current] in selected:return self._visible_rows[current]
        return selected[0] if selected else None

    def _ready(self):
        if not self._detail or self._detail.get('parent_id') != self._selected_parent:
            self.status.setText('Select an item and wait for its source to load.')
            return False
        return True

    def _credentials(self):
        actor, reason = self.actor.text().strip(), self.reason.text().strip()
        if not actor or not reason:
            self.status.setText('Enter a reviewer and reason before saving.')
            return None
        return actor, reason

    def _save_correction(self):
        if not self._ready() or not (credentials := self._credentials()):
            return
        row = self._active_row()
        if not row:
            self.status.setText('Select an active item for a context correction.')
            return
        if self.context.currentData() is None:
            self.status.setText('Choose a traffic type before saving a correction.')
            return
        self._save(parent_id=self._selected_parent, expected_revision=self._detail['parent_revision'],
                   actor=credentials[0], reason=credentials[1], expected_review_version=self._detail.get('review_version','0:0'), item_id=row['item_id'], kind=self.context.currentData())

    def _clear_preview(self):
        self._pending_spans = None
        self.save_grouping.setEnabled(False)
        self.source.setExtraSelections([])

    def _preview(self, spans):
        self._clear_preview()
        if not self._ready():
            return
        if not self._detail.get('body_complete'):
            self.status.setText('Grouping requires the complete retained source.')
            return
        raw = self._detail['text']
        displayed = self.source.toPlainText()
        try:
            display_to_raw = _display_mapping(raw, displayed)
            raw_to_display = {offset: index for index, offset in enumerate(display_to_raw)}
            if any(start not in raw_to_display or end not in raw_to_display for start, end in spans):
                raise ValueError('Grouping would split a source newline; choose another boundary.')
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        selections = []
        for index, (start, end) in enumerate(spans):
            if index % 2:
                continue
            cursor = QTextCursor(self.source.document())
            cursor.setPosition(len(displayed[:raw_to_display[start]].encode('utf-16-le')) // 2)
            cursor.setPosition(len(displayed[:raw_to_display[end]].encode('utf-16-le')) // 2, QTextCursor.KeepAnchor)
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format.setBackground(self.source.palette().alternateBase())
            selections.append(selection)
        self.source.setExtraSelections(selections)
        self._pending_spans = spans
        self.save_grouping.setEnabled(True)
        self.source_disclosure.setChecked(True)
        self.status.setText(f'Preview: {len(spans)} group(s). Grouped contexts require review. Choose Save grouping to apply.')

    def _preview_one(self):
        self._clear_preview()
        if self._ready():
            self._preview([(0, len(self._detail['text']))])

    def _preview_split(self):
        self._clear_preview()
        if not self._ready():
            return
        raw = self._detail['text']
        displayed = self.source.toPlainText()
        cursor = self.source.textCursor()
        try:
            mapping = _display_mapping(raw, displayed)
            start = mapping[_python_offset(displayed, cursor.selectionStart())]
            end = mapping[_python_offset(displayed, cursor.selectionEnd())]
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        if start == end or not raw[start:end].strip():
            self.status.setText('Select a nonempty passage in the original source.')
            return
        boundaries = [0, start, end, len(raw)]
        spans = [(a, b) for a, b in zip(boundaries, boundaries[1:]) if a < b and raw[a:b].strip()]
        if len(spans) < 2:
            self.status.setText('Select a passage that separates the source into at least two groups.')
            return
        self._preview(spans)

    def _preview_join(self):
        self._clear_preview()
        if self._included:
            visible_ids={str(row.get('item_id','')) for row in self._visible_rows}
            if set(self._included)-visible_ids:
                self.status.setText('Included items are hidden by filters; show them or clear inclusion before joining.')
                return
        if not self._ready():
            return
        if self._included:
            rows=[row for row in self._visible_rows if str(row.get('item_id','')) in self._included]
        else:
            rows=self._selected_rows()
        if len(rows) < 2 or any(r['parent_id'] != self._selected_parent for r in rows):
            self.status.setText('Include at least two adjacent items from the same source.')
            return
        items = sorted(self._detail.get('items', ()), key=lambda item: item['start'])
        selected = {row['item_id'] for row in rows}
        indexes = [index for index, item in enumerate(items) if item['item_id'] in selected]
        if len(indexes) != len(selected) or indexes != list(range(min(indexes, default=0), max(indexes, default=-1) + 1)):
            self.status.setText('Select adjacent items from the same source.')
            return
        # Include inter-item headers/whitespace in adjacent segments; preserve all source content.
        raw = self._detail['text']
        ends = [item['end'] for item in items[:-1]] + [len(raw)]
        spans = [(0 if i == 0 else ends[i-1], end) for i, end in enumerate(ends)]
        first, last = indexes[0], indexes[-1]
        spans[first:last+1] = [(spans[first][0], spans[last][1])]
        self._preview(spans)

    def _save_grouping(self):
        if not self._ready() or not self._pending_spans or not (credentials := self._credentials()):
            return
        self._save(parent_id=self._selected_parent, expected_revision=self._detail['parent_revision'],
                   actor=credentials[0], reason=credentials[1], expected_review_version=self._detail.get('review_version','0:0'), spans=list(self._pending_spans))

    def _save(self, **kwargs):
        if self._saving:
            return
        self._saving = True
        self.save_context.setEnabled(False)
        self._save_generation += 1
        self.save_grouping.setEnabled(False)
        self.status.setText('Saving correction…')
        self._submit('save', self._save_generation, _save, self.db_path, **kwargs)

    def closeEvent(self, event):
        cancel_gui_completions(self)
        self._closed = True
        self._list_generation += 1
        self._detail_generation += 1
        self._save_generation += 1
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._write_executor.shutdown(wait=False, cancel_futures=False)
        super().closeEvent(event)
