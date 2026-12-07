"""Bounded Net Directory workspace for Tools & Resources."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
import uuid

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QScrollArea,
)

from freqinout.core.frequency_discovery import load_net_discovery_snapshot, safe_publisher_url
from freqinout.core.resource_catalog_models import (
    CatalogValidationError, FrequencyResource, NetDirectoryEntry, NetDirectorySession, PublisherReference,
    ReadOnlyResourceError, ReferencedResourceError,
)
from freqinout.core.resource_catalog_store import (
    MAX_RESULTS,
    STATION_MANUAL_SOURCE_KEY,
    ResourceCatalogStore,
)
from freqinout.gui.resource_catalog_snapshot import (
    ResourceCatalogSnapshot,
    ResourceCatalogSnapshotService,
    filter_entries,
    source_label,
)
from freqinout.gui.resource_picker import frequency_caption_text, frequency_where_text
from freqinout.gui.resource_record_rows import ResourceRecord, ResourceRecordRows
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.theme import (
    active_app_theme,
    button_height_for_font,
    button_style,
    control_height_for_font,
    label_style,
    style_splitter_handles,
)


_BUNDLED_ENTRY_PREFIX = "discovery-net:"
_BUNDLED_SESSION_PREFIX = "discovery-session:"
_BUNDLED_FREQUENCY_PREFIX = "discovery-net-frequency:"


def new_net_entry_key() -> str:
    return f"net_{uuid.uuid4()}"


def new_net_session_key() -> str:
    return f"session_{uuid.uuid4()}"


class NetDirectoryView(QWidget):
    """Directory identities and published sessions; never a station scheduler."""

    add_to_hf_nets_requested = Signal(object)
    open_hf_schedule_requested = Signal(object)

    def __init__(self, store: ResourceCatalogStore, parent: QWidget | None = None, *, snapshot_service: ResourceCatalogSnapshotService | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self._handoff_epoch = 0
        self._handoff_worker = SourceSaveWorker(self, isolated=True)
        self.destroyed.connect(self._handoff_worker.close)
        self._selected_entry: NetDirectoryEntry | None = None
        self._selected_session: NetDirectorySession | None = None
        self._meeting_entry_key: str | None = None
        self._editing_entry: NetDirectoryEntry | None = None
        self._editing_session: NetDirectorySession | None = None
        self._session_parent_key: str | None = None
        self._session_template: NetDirectorySession | None = None
        self._using_default_duration = False
        self._reviewed_sessions: tuple[str, ...] = ()
        self._publisher_url = QUrl()
        self._selected_publisher: PublisherReference | None = None
        self._directory_offset = self._published_offset = 0
        self._applied_filters = {"active": True}
        self._compact: bool | None = None
        self._show_compact_details = False
        self._snapshot: ResourceCatalogSnapshot | None = None
        self._frequencies_by_key: dict[str, FrequencyResource] = {}
        self._snapshot_service = snapshot_service or ResourceCatalogSnapshotService(store)
        self._use_directory_loader = snapshot_service is None
        close_snapshot = getattr(self._snapshot_service, "close", None)
        if close_snapshot is not None:
            self.destroyed.connect(close_snapshot)
        self._snapshot_timer = QTimer(self)
        self._snapshot_timer.setInterval(10)
        self._snapshot_timer.timeout.connect(self._take_snapshot)
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(120)
        self._detail_timer.timeout.connect(self._request_selected_detail)
        self._meeting_geometry_timer = QTimer(self)
        self._meeting_geometry_timer.setSingleShot(True)
        self._meeting_geometry_timer.timeout.connect(self._size_meeting_rows)
        self._detail_error_key: str | None = None
        self._pending_detail_key: str | None = None
        self._build_ui()
        self.refresh_results()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        toolbar = QHBoxLayout()
        self.title_label = QLabel("Net Directory")
        toolbar.addWidget(self.title_label, 1)
        self.new_entry_btn = QPushButton("New Net")
        self.new_entry_btn.clicked.connect(self.begin_new_entry)
        toolbar.addWidget(self.new_entry_btn)
        self.more_entry_btn = QPushButton("More")
        self.more_entry_btn.setAccessibleName("Net directory actions")
        entry_menu = QMenu(self.more_entry_btn)
        self.edit_entry_action = entry_menu.addAction("Edit net…", self.begin_edit_entry)
        self.clone_entry_action = entry_menu.addAction("Clone net…", self.begin_clone_entry)
        entry_menu.addSeparator()
        self.retire_entry_action = entry_menu.addAction("Retire net", self.retire_entry)
        self.delete_entry_action = entry_menu.addAction("Delete net…", self.delete_entry)
        self.more_entry_btn.setMenu(entry_menu)
        toolbar.addWidget(self.more_entry_btn)
        layout.addLayout(toolbar)

        search_row = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search net name, organization or purpose")
        self.search_edit.setAccessibleName("Net directory search")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.returnPressed.connect(self.apply_filters)
        search_row.addWidget(self.search_edit, 1)
        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self.apply_filters)
        search_row.addWidget(self.search_btn)
        self.filters_btn = QPushButton("Filters")
        self.filters_btn.setCheckable(True)
        self.filters_btn.toggled.connect(self._show_filters)
        search_row.addWidget(self.filters_btn)
        layout.addLayout(search_row)
        self.filter_summary = QLabel("United States · All states · National nets included")
        self.filter_summary.setWordWrap(True)
        layout.addWidget(self.filter_summary)

        self.workspace_layout = QGridLayout()
        self.workspace_layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self.workspace_layout, 1)
        self.filter_panel = self._build_filters()
        self.workspace = QStackedWidget()
        self.workspace_layout.addWidget(self.workspace, 1, 1)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.compact_tabs = QTabWidget()
        self.compact_tabs.currentChanged.connect(self._on_compact_page_changed)
        self.workspace.addWidget(self.splitter)
        self.workspace.addWidget(self.compact_tabs)

        self.result_panel = QWidget()
        results = QVBoxLayout(self.result_panel)
        results.setContentsMargins(0, 0, 0, 0)
        self.result_count_label = QLabel("Loading directory results…")
        self.result_count_label.setWordWrap(True)
        results.addWidget(self.result_count_label)
        self.entry_rows = ResourceRecordRows(
            ("Net", "Where", "When", "Region", "Publisher", "Listing"), stretch_columns=(0, 1, 2, 3, 4),
        )
        self.entry_rows.setAccessibleName("Directory results")
        self.entry_rows.header_label(1).setToolTip("Frequency of the first listed meeting")
        self.entry_rows.header_label(2).setToolTip("Timing of the first listed meeting")
        self.entry_rows.currentChanged.connect(self._entry_selection_changed)
        self.entry_rows.activated.connect(self._open_selected_details)
        results.addWidget(self.entry_rows, 1)
        paging = QHBoxLayout()
        self.previous_page_btn = QPushButton("Previous")
        self.previous_page_btn.clicked.connect(lambda: self._change_page(-MAX_RESULTS))
        self.next_page_btn = QPushButton("Next")
        self.next_page_btn.clicked.connect(lambda: self._change_page(MAX_RESULTS))
        paging.addWidget(self.previous_page_btn)
        paging.addWidget(self.next_page_btn)
        paging.addStretch()
        self.publisher_list_btn = QPushButton("Publisher directories")
        self.publisher_list_btn.setMenu(QMenu(self.publisher_list_btn))
        self.publisher_list_btn.hide()
        paging.addWidget(self.publisher_list_btn)
        results.addLayout(paging)
        self.splitter.addWidget(self.result_panel)

        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.detail_scroll.setFrameShape(QFrame.NoFrame)
        self.splitter.addWidget(self.detail_scroll)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self._build_inspector()

        footer = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh_results)
        footer.addWidget(self.refresh_btn)
        layout.addLayout(footer)
        self.apply_theme()
        self._update_paging()
        self._set_action_state()

    def _build_filters(self) -> QWidget:
        panel = QWidget()
        form = QFormLayout(panel)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.state_filter = QPushButton("All states")
        self.state_actions = {}
        self.state_filter.setAccessibleName("State or territory")
        self.state_filter.setEnabled(False)
        self.band_filter = QPushButton("All bands")
        bands = ("HF", "160 m", "80 m", "60 m", "40 m", "30 m", "20 m", "17 m", "15 m", "12 m", "10 m",
                 "VHF", "6 m", "2 m", "1.25 m", "UHF", "70 cm")
        self.band_actions = self._set_filter_menu(
            self.band_filter, [(band, band.replace(" ", "")) for band in bands], "All bands", "Band",
        )
        self.mode_filter = QPushButton("All modes")
        self.mode_actions = self._set_filter_menu(
            self.mode_filter, [(mode, mode) for mode in ("FM", "SSB", "USB", "LSB", "CW", "JS8", "VarAC", "FLDIGI")],
            "All modes", "Mode or application",
        )
        self.purpose_filter = QComboBox()
        for name, value in (("All purposes", ""), ("ARES", "ares"), ("Club", "club"), ("Traffic", "traffic"), ("Emergency", "emergency"), ("Maritime", "maritime")):
            self.purpose_filter.addItem(name, value)
        self.purpose_filter.setAccessibleName("Purpose")
        purpose_help = "Matches the selected whole word in the published purpose or description."
        self.purpose_filter.setToolTip(purpose_help)
        self.purpose_filter.setAccessibleDescription(purpose_help)
        self.status_filter = QComboBox()
        self.status_filter.addItem("Listing: Listed", True)
        self.status_filter.addItem("Retired", False)
        self.status_filter.addItem("All listings", None)
        self.status_filter.setAccessibleName("Listing")
        self.national_filter = QCheckBox("Include national nets")
        self.national_filter.setChecked(True)
        form.addRow("State / territory", self.state_filter)
        form.addRow("Band", self.band_filter)
        form.addRow("Mode / application", self.mode_filter)
        form.addRow("Purpose", self.purpose_filter)
        form.addRow("Listing", self.status_filter)
        form.addRow(self.national_filter)
        actions = QHBoxLayout()
        self.apply_filters_btn = QPushButton("Apply filters")
        self.apply_filters_btn.clicked.connect(self.apply_filters)
        self.clear_filters_btn = QPushButton("Clear")
        self.clear_filters_btn.clicked.connect(self._clear_filters)
        actions.addWidget(self.apply_filters_btn)
        actions.addWidget(self.clear_filters_btn)
        form.addRow(actions)
        return panel

    def _set_filter_menu(self, button, options, empty_text, accessible_name):
        menu = QMenu(button)
        actions = {}
        for label, value in options:
            action = menu.addAction(label)
            action.setCheckable(True)
            actions[value] = action
        for action in actions.values():
            action.toggled.connect(
                lambda: self._update_filter_button(button, actions, empty_text, accessible_name)
            )
        button.setAccessibleName(accessible_name)
        button.setMenu(menu)
        return actions

    @staticmethod
    def _update_filter_button(button, actions, empty_text, accessible_name):
        selected = [action.text() for action in actions.values() if action.isChecked()]
        summary = selected[0] if len(selected) == 1 else f"{len(selected)} selected" if selected else empty_text
        button.setText(summary)
        button.setToolTip(", ".join(selected) or empty_text)
        button.setAccessibleName(f"{accessible_name}: {', '.join(selected) or empty_text}")

    def _build_inspector(self) -> None:
        right = QWidget()
        self.detail_scroll.setWidget(right)
        self.detail_layout = QVBoxLayout(right)
        self.detail_layout.setContentsMargins(6, 4, 6, 4)

        self.detail_label = QLabel("Select a net to inspect its published meetings and station use.")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextFormat(Qt.PlainText)
        self.detail_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.detail_layout.addWidget(self.detail_label)
        self.entry_usage_label = QLabel("")
        self.entry_usage_label.setWordWrap(True)
        self.detail_layout.addWidget(self.entry_usage_label)

        self.review_meeting_btn = QPushButton("Review published meeting…")
        self.review_meeting_btn.clicked.connect(self.review_published_meeting)
        self.detail_layout.addWidget(self.review_meeting_btn, 0, Qt.AlignLeft)
        self.open_publisher_btn = QPushButton("Open publisher")
        self.open_publisher_btn.clicked.connect(self._open_publisher)
        self.detail_layout.addWidget(self.open_publisher_btn, 0, Qt.AlignLeft)
        self.meeting_count_label = QLabel("")
        self.meeting_count_label.setWordWrap(True)
        self.detail_layout.addWidget(self.meeting_count_label)
        self.meeting_rows = ResourceRecordRows(
            ("When", "Service", "Frequency", "Listing"), stretch_columns=(0, 2), selection_mode="extended",
        )
        self.meeting_rows.setAccessibleName("Published meetings")
        self.meeting_rows.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.meeting_rows.currentChanged.connect(self._session_selection_changed)
        self.meeting_rows.selectionChanged.connect(self._session_selection_changed)
        self.meeting_rows.activated.connect(self.review_published_meeting)
        self.meeting_rows.geometryChanged.connect(lambda: self._meeting_geometry_timer.start(0))
        self.detail_layout.addWidget(self.meeting_rows)

        self.meeting_detail_label = QLabel("")
        self.meeting_detail_label.setWordWrap(True)
        self.meeting_detail_label.setTextFormat(Qt.PlainText)
        self.detail_layout.addWidget(self.meeting_detail_label)

        self.add_hf_net_btn = QPushButton("Add to HF Nets")
        self.add_hf_net_btn.clicked.connect(self.request_add_to_hf_nets)
        self.detail_layout.addWidget(self.add_hf_net_btn, 0, Qt.AlignLeft)
        self.more_session_btn = QPushButton("Meeting actions")
        session_menu = QMenu(self.more_session_btn)
        self.new_session_action = session_menu.addAction("Add meeting…", self.begin_new_session)
        self.edit_session_action = session_menu.addAction("Edit meeting…", self.begin_edit_session)
        self.clone_session_action = session_menu.addAction("Clone meeting…", self.begin_clone_session)
        session_menu.addSeparator()
        self.retire_session_action = session_menu.addAction("Retire meeting", self.retire_session)
        self.delete_session_action = session_menu.addAction("Delete meeting…", self.delete_session)
        self.more_session_btn.setMenu(session_menu)
        self.detail_layout.addWidget(self.more_session_btn, 0, Qt.AlignLeft)
        self.entry_editor = self._build_entry_editor(right)
        self.session_editor = self._build_session_editor(right)
        self.detail_layout.addWidget(self.entry_editor)
        self.detail_layout.addWidget(self.session_editor)
        self.detail_layout.addStretch(1)
        self.entry_editor.setVisible(False)
        self.session_editor.setVisible(False)

    def apply_theme(self) -> None:
        theme = active_app_theme()
        self.title_label.setStyleSheet(label_style("text", theme, weight=700))
        for label in (self.entry_usage_label, self.result_count_label, self.filter_summary, self.status_label, self.meeting_count_label):
            label.setStyleSheet(label_style("muted", theme))
        for button in self.findChildren(QPushButton):
            if self.entry_rows.isAncestorOf(button) or self.meeting_rows.isAncestorOf(button):
                continue
            button.setMinimumHeight(button_height_for_font(button))
            role = "primary" if button in (self.review_meeting_btn, self.open_publisher_btn, self.add_hf_net_btn) else "secondary"
            button.setStyleSheet(button_style(role, theme))
        for control in self.findChildren(QComboBox) + self.findChildren(QLineEdit):
            control.setMinimumHeight(control_height_for_font(control))
        self.entry_rows.apply_theme(theme)
        self.meeting_rows.apply_theme(theme)
        for rows, column, widest_text in (
            (self.entry_rows, 5, "Unlisted"),
            (self.meeting_rows, 1, "AMATEUR"),
            (self.meeting_rows, 3, "Unlisted"),
        ):
            metrics = rows.fontMetrics()
            rows.set_column_width(column, max(rows.preferred_column_width(column),
                metrics.horizontalAdvance(widest_text) + metrics.averageCharWidth() * 3))
        style_splitter_handles(self.splitter, theme, width=12)
        self._meeting_geometry_timer.start(0)
        self._apply_responsive_layout()

    def _show_filters(self, expanded: bool) -> None:
        if self._compact:
            self.filter_panel.setVisible(expanded)

    def _apply_responsive_layout(self) -> None:
        compact = self.width() < max(1130, self.fontMetrics().averageCharWidth() * 145)
        if compact == self._compact:
            return
        self._compact = compact
        focus = self.focusWidget()
        focus_in_details = focus is not None and self.detail_scroll.isAncestorOf(focus)
        if compact:
            self.compact_tabs.addTab(self.result_panel, "Results")
            self.compact_tabs.addTab(self.detail_scroll, self._detail_tab_text())
            self.compact_tabs.setCurrentWidget(
                self.detail_scroll if focus_in_details or self._show_compact_details else self.result_panel
            )
            self.workspace.setCurrentWidget(self.compact_tabs)
            self.workspace_layout.addWidget(self.filter_panel, 0, 1)
            self.workspace_layout.setColumnStretch(0, 0)
        else:
            if self.compact_tabs.count():
                self._show_compact_details = self.compact_tabs.currentWidget() is self.detail_scroll
                self.compact_tabs.removeTab(self.compact_tabs.indexOf(self.result_panel))
                self.compact_tabs.removeTab(self.compact_tabs.indexOf(self.detail_scroll))
            self.splitter.addWidget(self.result_panel)
            self.splitter.addWidget(self.detail_scroll)
            self.result_panel.show()
            self.detail_scroll.show()
            self.splitter.setStretchFactor(0, 3)
            self.splitter.setStretchFactor(1, 2)
            self.workspace.setCurrentWidget(self.splitter)
            self.workspace_layout.addWidget(self.filter_panel, 1, 0, Qt.AlignTop)
        self.workspace_layout.setColumnStretch(1, 1)
        self.filters_btn.setVisible(compact)
        self.filter_panel.setVisible(not compact or self.filters_btn.isChecked())
        if focus is not None and focus.isVisible():
            focus.setFocus(Qt.OtherFocusReason)

    def _detail_tab_text(self) -> str:
        has_draft = not self.entry_editor.isHidden() or not self.session_editor.isHidden()
        return "Selected details (draft)" if has_draft else "Selected details"

    def _update_detail_tab_text(self) -> None:
        index = self.compact_tabs.indexOf(self.detail_scroll)
        if index >= 0:
            self.compact_tabs.setTabText(index, self._detail_tab_text())

    def _open_selected_details(self, *_: object) -> None:
        if self._compact:
            self.compact_tabs.setCurrentWidget(self.detail_scroll)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self.apply_theme()
        elif event.type() == QEvent.StyleChange:
            self._meeting_geometry_timer.start(0)

    def _build_entry_editor(self, parent: QWidget) -> QFrame:
        frame = QFrame(parent)
        frame.setFrameShape(QFrame.StyledPanel)
        form = QFormLayout(frame)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.entry_key_edit = QLineEdit(frame)
        self.entry_source_edit = QComboBox(frame)
        self.entry_source_edit.setAccessibleName("Catalog source")
        self.entry_name_edit = QLineEdit(frame)
        self.entry_scope_edit = QLineEdit(frame)
        self.entry_description_edit = QLineEdit(frame)
        self.entry_key_edit.setVisible(False)
        for label, widget in (("Catalog source", self.entry_source_edit), ("Name", self.entry_name_edit), ("Source region", self.entry_scope_edit), ("Purpose", self.entry_description_edit)):
            form.addRow(label, widget)
        actions = QHBoxLayout()
        save = QPushButton("Save Net", frame)
        cancel = QPushButton("Cancel", frame)
        save.clicked.connect(self.save_entry)
        cancel.clicked.connect(partial(self._dismiss_editor, frame))
        actions.addWidget(save); actions.addWidget(cancel)
        form.addRow(actions)
        return frame

    def _build_session_editor(self, parent: QWidget) -> QFrame:
        frame = QFrame(parent)
        frame.setFrameShape(QFrame.StyledPanel)
        form = QFormLayout(frame)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.session_key_edit = QLineEdit(frame)
        self.session_source_edit = QComboBox(frame)
        self.session_source_edit.setAccessibleName("Catalog source")
        # Keep the canonical key as hidden internal state; the operator chooses
        # the same resource through its readable label and decimal-MHz value.
        self.session_frequency_edit = QLineEdit(frame)
        self.session_frequency_edit.setVisible(False)
        self.session_frequency_combo = QComboBox(frame)
        self.session_frequency_combo.setAccessibleName("Frequency")
        self.session_frequency_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.session_frequency_combo.setMinimumContentsLength(14)
        self.session_service_edit = QComboBox(frame)
        self.session_service_edit.addItems(["AMATEUR", "GMRS"])
        self.session_recurrence_edit = QLineEdit(frame)
        self.session_day_edit = QLineEdit(frame)
        self.session_start_edit = QLineEdit(frame)
        self.session_timezone_edit = QLineEdit(frame)
        self.session_duration_edit = QLineEdit(frame)
        self.session_duration_edit.textEdited.connect(self._clear_default_duration)
        self.default_duration_label = QLabel("CommsPlan default (1 hour)", frame)
        self.default_duration_label.setWordWrap(True)
        self.session_editor_context = QLabel("", frame)
        self.session_editor_context.setWordWrap(True)
        self.session_editor_context.setTextFormat(Qt.PlainText)
        form.addRow(self.session_editor_context)
        self.session_day_edit.setPlaceholderText("Monday, Tuesday, or ALL")
        self.session_key_edit.setVisible(False)
        for label, widget in (("Catalog source", self.session_source_edit), ("Frequency", self.session_frequency_combo), ("Service", self.session_service_edit), ("Recurrence", self.session_recurrence_edit), ("Day (UTC)", self.session_day_edit), ("Local start", self.session_start_edit), ("Timezone", self.session_timezone_edit), ("Duration minutes", self.session_duration_edit)):
            form.addRow(label, widget)
        form.addRow(self.default_duration_label)
        actions = QHBoxLayout()
        save = QPushButton("Save Net Meeting", frame)
        cancel = QPushButton("Cancel", frame)
        save.clicked.connect(self.save_session)
        cancel.clicked.connect(partial(self._dismiss_editor, frame))
        actions.addWidget(save); actions.addWidget(cancel)
        form.addRow(actions)
        return frame

    def apply_filters(self) -> None:
        self._directory_offset = 0
        self._applied_filters = {
            "search": self.search_edit.text().strip(),
            "active": self.status_filter.currentData(),
            "states": tuple(value for value, action in self.state_actions.items() if action.isChecked()),
            "bands": tuple(value.upper() for value, action in self.band_actions.items() if action.isChecked()),
            "modes": tuple(value.upper() for value, action in self.mode_actions.items() if action.isChecked()),
            "purpose": self.purpose_filter.currentData(),
            "include_national": self.national_filter.isChecked(),
        }
        parts = ["United States", ", ".join(self._applied_filters["states"]) or "All states",
                 "National nets included" if self.national_filter.isChecked() else "National nets excluded"]
        for actions in (self.band_actions, self.mode_actions):
            choices = ", ".join(action.text() for action in actions.values() if action.isChecked())
            if choices:
                parts.append(choices)
        if self.purpose_filter.currentData():
            parts.append(self.purpose_filter.currentText())
        if self.status_filter.currentIndex():
            parts.append(self.status_filter.currentText())
        self.filter_summary.setText(" · ".join(parts))
        if self._compact and self.filters_btn.isChecked():
            self.filters_btn.setChecked(False)
            self.search_edit.setFocus(Qt.OtherFocusReason)
        self.refresh_results()

    def _clear_filters(self) -> None:
        self.search_edit.clear()
        for actions in (self.state_actions, self.band_actions, self.mode_actions):
            for action in actions.values():
                action.setChecked(False)
        self.purpose_filter.setCurrentIndex(0)
        self.status_filter.setCurrentIndex(0)
        self.national_filter.setChecked(True)
        self.apply_filters()

    def _change_page(self, step: int) -> None:
        self._directory_offset = max(0, self._directory_offset + step)
        self.refresh_results()

    def refresh_results(self) -> None:
        self._invalidate_handoff()
        self._detail_timer.stop()
        self._detail_error_key = None
        self._pending_detail_key = self._selected_entry.net_entry_key if self._selected_entry else None
        if self._use_directory_loader:
            loader = partial(load_net_discovery_snapshot, **self._applied_filters, offset=self._directory_offset,
                             selected_entry_key=self._pending_detail_key)
            self._snapshot_service.request(loader=loader)
        else:
            self._snapshot_service.request()
        self.status_label.setText("Refreshing directory…")
        self._update_paging(pending=True)
        self._snapshot_timer.start()

    def _take_snapshot(self) -> None:
        completion = self._snapshot_service.take_latest()
        if completion is None:
            if not self._snapshot_service.has_pending():
                self._snapshot_timer.stop()
            return
        pending_detail_key = self._pending_detail_key
        self._pending_detail_key = None
        if completion.snapshot is not None:
            total = completion.snapshot.directory_total
            if total is not None and self._directory_offset and self._directory_offset >= total:
                self._directory_offset = max(0, (total - 1) // MAX_RESULTS * MAX_RESULTS)
                self.refresh_results()
                return
            self._published_offset = self._directory_offset
            self._snapshot = completion.snapshot
            if self.status_label.text() == "Refreshing directory…":
                self.status_label.clear()
            self._render_cached_results()
        elif completion.error is not None:
            self._directory_offset = self._published_offset
            self._detail_error_key = pending_detail_key
            self._refresh_sessions()
            context = " Showing the last loaded results." if self._snapshot is not None else ""
            self.status_label.setText(f"Directory refresh unavailable.{context} {completion.error}")
            if self._snapshot is None:
                self.result_count_label.setText("Directory results unavailable.")
        self._update_paging()
        if not self._snapshot_service.has_pending():
            self._snapshot_timer.stop()

    def _update_paging(self, *, pending=False) -> None:
        total = self._snapshot.directory_total if self._snapshot is not None else None
        self.previous_page_btn.setEnabled(not pending and self._directory_offset > 0)
        self.next_page_btn.setEnabled(
            not pending and total is not None and self._directory_offset + len(self.entry_rows.rows) < total
        )
        visible = self._directory_offset > 0 or (total is not None and total > MAX_RESULTS)
        self.previous_page_btn.setVisible(visible)
        self.next_page_btn.setVisible(visible)

    def _render_cached_results(self) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        if snapshot.discovery_states and not self.state_actions:
            states = [(name, code) for code, name in snapshot.discovery_states]
            self.state_actions = self._set_filter_menu(self.state_filter, states, "All states", "State or territory")
            self.state_filter.setEnabled(True)
        self._frequencies_by_key = {frequency.frequency_resource_key: frequency for frequency in snapshot.frequencies}
        selected_key = self._selected_entry.net_entry_key if self._selected_entry else None
        rows = snapshot.entries if self._use_directory_loader else filter_entries(
            snapshot, search=self._applied_filters.get("search", ""), active=self._applied_filters["active"],
        )
        records = []
        for entry in rows:
            meetings = snapshot.sessions_by_entry.get(entry.net_entry_key, ())
            first = next((meeting for meeting in meetings if meeting.active and not meeting.retired), None)
            where = self._meeting_frequency_text(first) if first else "—"
            when = self._meeting_when_text(first) if first else "No listed meeting"
            records.append(ResourceRecord(entry.net_entry_key, (
                entry.name, where, when, self._region_text(entry), source_label(snapshot, entry.source_key),
                self._listing_text(entry.retired, entry.active),
            ), entry))
        active_key = None
        if records and self._selected_publisher is None:
            active_key = selected_key if any(record.key == selected_key for record in records) else records[0].key
        with QSignalBlocker(self.entry_rows):
            self.entry_rows.set_rows(records, current_key=active_key)
        if active_key != selected_key:
            self.entry_rows.verticalScrollBar().setValue(0)
        total = snapshot.directory_total
        if not rows:
            count = "No nets match these filters."
        elif total is not None and total > len(rows):
            count = f"{self._directory_offset + 1}–{self._directory_offset + len(rows)} of {total} nets"
        else:
            count = f"{len(rows)} net{'s' if len(rows) != 1 else ''}"
        self.result_count_label.setText(count)
        self._refresh_publisher_links()
        if self._selected_publisher is not None:
            self._show_publisher_details(self._selected_publisher, reveal=False)
        else:
            self._entry_selection_changed()

    def _refresh_publisher_links(self) -> None:
        menu = self.publisher_list_btn.menu()
        menu.clear()
        selected_key = self._selected_publisher.key if self._selected_publisher is not None else None
        self._selected_publisher = None
        for reference in self._snapshot.publisher_references:
            if reference.kind != "net_directory":
                continue
            menu.addAction(reference.label, partial(self._show_publisher_details, reference))
            if reference.key == selected_key:
                self._selected_publisher = reference
        self.publisher_list_btn.setVisible(bool(menu.actions()))
        if selected_key and self._selected_publisher is None and self.entry_rows.rows:
            with QSignalBlocker(self.entry_rows):
                self.entry_rows.set_current_key(self.entry_rows.rows[0].key)

    def _show_publisher_details(self, reference: PublisherReference, *, reveal=True) -> None:
        self._invalidate_handoff()
        with QSignalBlocker(self.entry_rows):
            self.entry_rows.set_current_key(None, reveal=False)
        self._selected_publisher = reference
        self._selected_entry = None
        self._publisher_url = self._web_url(reference.url)
        self.detail_label.setText("\n".join((
            reference.label, "Publisher directory",
            reference.coverage or "Coverage unknown",
            f"Source checked {reference.checked}" if reference.checked else "Source check date unknown",
            f"Published revision {reference.revision}" if reference.revision else "Published revision unknown",
            reference.notes or "",
        )).strip())
        self.entry_usage_label.clear()
        self._refresh_sessions()
        self._set_action_state()
        if reveal:
            self._open_selected_details()

    @staticmethod
    def _web_url(value) -> QUrl:
        try:
            return QUrl(safe_publisher_url(str(value or "")))
        except ValueError:
            return QUrl()

    def _open_publisher(self) -> None:
        if self._publisher_url.isValid() and not QDesktopServices.openUrl(self._publisher_url):
            self.status_label.setText("Could not open the publisher link.")

    def _entry_selection_changed(self, *_: object) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        record = self.entry_rows.record(self.entry_rows.current_key())
        entry = record.payload if record is not None else None
        self._selected_publisher = None
        self._selected_entry = entry if isinstance(entry, NetDirectoryEntry) else None
        self._publisher_url = QUrl()
        if self._selected_entry is None:
            self.detail_label.setText("Select a net to inspect its published meetings and station use.")
            self.entry_usage_label.clear()
        else:
            metadata = snapshot.entry_metadata.get(entry.net_entry_key)
            source = snapshot.sources.get(entry.source_key)
            publisher = (metadata.publisher if metadata else "") or source_label(snapshot, entry.source_key)
            source_uri = (metadata.url if metadata else "") or getattr(source, "source_uri", None)
            checked = (metadata.checked if metadata else None) or entry.last_verified_utc or getattr(source, "last_verified_utc", None)
            revision = (metadata.revision if metadata else None) or getattr(source, "effective_date", None)
            self._publisher_url = self._web_url(source_uri)
            parts = [f"{entry.name} · {self._listing_text(entry.retired, entry.active)}",
                     f"Publisher: {publisher}", f"Region: {self._region_text(entry)}"]
            if entry.description:
                parts.append(f"Purpose: {entry.description}")
            if entry.contact_info:
                parts.append(f"Public contact: {entry.contact_info}")
            if checked or self._publisher_url.isValid():
                parts.append(f"Source checked {checked[:10]}" if checked else "Source check date unknown")
            if revision or self._publisher_url.isValid():
                parts.append(f"Published revision {revision}" if revision else "Published revision unknown")
            self.detail_label.setText("\n".join(parts))
            usage = snapshot.entry_usage.get(entry.net_entry_key)
            self.entry_usage_label.setText(f"Used by: {usage.total_references}" if usage is not None else "")
        self._refresh_sessions()
        self._queue_selected_detail()

    def _detail_missing(self) -> bool:
        snapshot = self._snapshot
        entry = self._selected_entry
        return bool(
            self._use_directory_loader and snapshot is not None and entry is not None
            and snapshot.session_counts.get(entry.net_entry_key, 0)
            and snapshot.directory_detail_key != entry.net_entry_key
        )

    def _queue_selected_detail(self) -> None:
        self._detail_timer.stop()
        if (
            self._detail_missing()
            and self._selected_entry.net_entry_key != self._pending_detail_key
            and self._selected_entry.net_entry_key != self._detail_error_key
            and self.entry_editor.isHidden()
            and self.session_editor.isHidden()
        ):
            self._detail_timer.start()

    def _request_selected_detail(self) -> None:
        if self._detail_missing() and self.entry_editor.isHidden() and self.session_editor.isHidden():
            self.refresh_results()

    def _region_text(self, entry: NetDirectoryEntry) -> str:
        scope = entry.scope or ""
        action = self.state_actions.get(scope.removeprefix("US-"))
        if action is not None:
            return action.text()
        return {"US": "United States", "international": "International", "unknown": "Not published",
                "regional": "Regional — see source"}.get(scope, scope or "Not published")

    @staticmethod
    def _meeting_when_text(session: NetDirectorySession) -> str:
        # The published local recurrence and any stored UTC day are distinct facts.
        local_parts = [session.local_start_time, session.recurrence, session.timezone]
        if session.day_utc:
            local_parts.append(f"{session.day_utc} (UTC day)")
        return " · ".join(part for part in local_parts if part) or "Timing not published"

    def _meeting_frequency_text(self, session: NetDirectorySession, *, include_label=False) -> str:
        frequency = self._frequencies_by_key.get(session.frequency_resource_key or "")
        if frequency is None:
            return "Frequency unavailable"
        parts = [frequency_caption_text(frequency) if include_label else frequency_where_text(frequency)]
        mode = session.mode or frequency.mode
        if mode:
            parts.append(mode)
        return " · ".join(parts)

    def _size_meeting_rows(self) -> None:
        rows = self.meeting_rows
        visible_count = max(1, min(4, len(rows.rows)))
        margins = rows.contentsMargins()
        rows.setFixedHeight(rows.header_height() + visible_count * rows.row_height()
                            + margins.top() + margins.bottom())

    def _refresh_sessions(self) -> None:
        snapshot = self._snapshot
        entry = self._selected_entry
        entry_key = entry.net_entry_key if entry is not None else None
        detail_missing = self._detail_missing()
        rows = snapshot.sessions_by_entry.get(entry.net_entry_key, ()) if snapshot is not None and entry is not None and not detail_missing else ()
        count = ""
        if detail_missing:
            if entry.net_entry_key == self._detail_error_key:
                count = "Meeting details unavailable. Refresh to try again."
            elif self.entry_editor.isHidden() and self.session_editor.isHidden():
                count = "Loading published meetings…"
            else:
                count = "Meeting details will load when the open editor closes."
        elif entry is not None and snapshot is not None:
            total = snapshot.session_counts.get(entry.net_entry_key, len(rows))
            if total > len(rows):
                count = f"Showing {len(rows)} of {total} published meetings."
            elif not rows:
                count = "No published meetings."
        self.meeting_count_label.setText(count)
        self.meeting_count_label.setVisible(bool(count))
        with QSignalBlocker(self.meeting_rows):
            self.meeting_rows.set_rows(
                ResourceRecord(session.net_session_key, (
                    self._meeting_when_text(session), session.service, self._meeting_frequency_text(session),
                    self._listing_text(session.retired, session.active),
                ), session)
                for session in rows
            )
        if entry_key != self._meeting_entry_key:
            self._meeting_entry_key = entry_key
            self.meeting_rows.verticalScrollBar().setValue(0)
        self.meeting_rows.setVisible(bool(rows))
        self._meeting_geometry_timer.start(0)
        self._session_selection_changed()

    def _session_selection_changed(self, *_: object) -> None:
        self._invalidate_handoff()
        record = self.meeting_rows.record(self.meeting_rows.current_key())
        self._selected_session = record.payload if record is not None else None
        keys = self._selected_session_keys()
        if not keys or set(keys) != set(self._reviewed_sessions):
            self._reviewed_sessions = ()
        self._render_meeting_review()
        self._set_action_state()

    def _selected_session_keys(self) -> tuple[str, ...]:
        selected = self.meeting_rows.selected_keys()
        return tuple(record.key for record in self.meeting_rows.rows if record.key in selected)

    def review_published_meeting(self, *_: object) -> None:
        if not self._selected_session_keys() and self.meeting_rows.rows:
            key = self.meeting_rows.current_key() or self.meeting_rows.rows[0].key
            self.meeting_rows.set_current_key(key)
            self.meeting_rows.set_selected_keys((key,))
        self._reviewed_sessions = self._selected_session_keys()
        self._render_meeting_review()
        self._set_action_state()
        if self._reviewed_sessions:
            self.detail_scroll.ensureWidgetVisible(self.meeting_detail_label)
            self.add_hf_net_btn.setFocus(Qt.OtherFocusReason)

    def _render_meeting_review(self) -> None:
        if not self._reviewed_sessions or self._snapshot is None or self._selected_entry is None:
            self.meeting_detail_label.hide()
            return
        texts = []
        for session in self._snapshot.sessions_by_entry.get(self._selected_entry.net_entry_key, ()):
            if session.net_session_key not in self._reviewed_sessions:
                continue
            duration = f"{session.duration_minutes} minute duration" if session.duration_minutes is not None else "Duration not published"
            usage = self._snapshot.session_usage.get(session.net_session_key)
            hf_count = usage.by_kind.get("hf_schedules", 0) if usage is not None else 0
            entry_text = "entry" if hf_count == 1 else "entries"
            eligible = self._is_hf_handoff_eligible(session.net_session_key)
            usage_text = (
                f"Scheduled · {hf_count} HF schedule {entry_text} linked in the loaded catalog"
                if hf_count else "Review the HF schedule destination before adding."
            )
            if not eligible:
                usage_text = "Choose this published meeting in Plans > Local Nets to prepare a reminder."
            fields = [self._meeting_when_text(session), self._meeting_frequency_text(session, include_label=True),
                      f"{duration} · {session.service} · {self._listing_text(session.retired, session.active)}",
                      f"Publisher: {source_label(self._snapshot, session.source_key)}", usage_text]
            if session.net_session_key.startswith(_BUNDLED_SESSION_PREFIX):
                if session.mode_details:
                    fields.append(session.mode_details)
                if eligible and not hf_count:
                    fields.append("Add to HF Nets saves this published reference to the station catalog and opens schedule review.")
            texts.append("\n".join(fields))
        self.meeting_detail_label.setText("\n\n".join(texts))
        self.meeting_detail_label.setVisible(bool(texts))

    def request_add_to_hf_nets(self) -> None:
        """Resolve bundled selections before the existing HF review handoff."""
        if self._handoff_worker.busy:
            return
        keys = self._selected_session_keys()
        if not keys or set(keys) != set(self._reviewed_sessions):
            self.status_label.setText("Review the selected meetings before adding to HF Nets.")
            return
        if not all(self._is_hf_handoff_eligible(key) for key in keys):
            self.status_label.setText("Choose local published meetings in Plans > Local Nets.")
            return
        if len(keys) == 1 and self._session_is_scheduled(keys[0]):
            self.open_hf_schedule_requested.emit(keys[0])
            return
        if any(key.startswith(_BUNDLED_SESSION_PREFIX) for key in keys):
            self._prepare_hf_handoff(keys)
        else:
            self.add_to_hf_nets_requested.emit(keys)

    def _prepare_hf_handoff(self, keys: tuple[str, ...]) -> None:
        from freqinout.core.bundled_net_discovery import adopt_bundled_meetings

        if not self.isVisible():
            return
        snapshot = self._snapshot
        if snapshot is None or snapshot.profile_identity is None:
            self.status_label.setText("Refresh the Net Directory for this station profile before adding.")
            return
        callback = partial(self._finish_hf_handoff, self._handoff_epoch)
        if self._handoff_worker.submit(adopt_bundled_meetings, (self.store, snapshot, keys), callback):
            self.status_label.setText("Preparing meeting…")
            self._set_action_state()

    def _finish_hf_handoff(self, epoch: int, canonical_keys, error: Exception | None) -> None:
        self._set_action_state()
        if epoch != self._handoff_epoch or not self.isVisible():
            return
        if error is not None:
            self.status_label.setText(f"Could not prepare the selected meeting: {error}")
            return
        self.status_label.clear()
        self.add_to_hf_nets_requested.emit(canonical_keys)

    def _invalidate_handoff(self) -> None:
        self._handoff_epoch += 1
        if self._handoff_worker.busy and self.status_label.text() == "Preparing meeting…":
            self.status_label.clear()

    def _on_compact_page_changed(self, _index: int) -> None:
        if self._compact and self.workspace.currentWidget() is self.compact_tabs:
            self._invalidate_handoff()

    def hideEvent(self, event) -> None:
        self._invalidate_handoff()
        super().hideEvent(event)

    def _is_hf_handoff_eligible(self, key: str) -> bool:
        if not key.startswith(_BUNDLED_SESSION_PREFIX):
            return True
        row = self.meeting_rows.record(key)
        session = row.payload if row is not None else None
        frequency = self._frequencies_by_key.get(session.frequency_resource_key) if session is not None else None
        from freqinout.core.hf_net_subscription import published_hf_supported
        return published_hf_supported(session, frequency)

    def _entry_is_editable(self) -> bool:
        entry = self._selected_entry
        return entry is not None and not entry.net_entry_key.startswith(_BUNDLED_ENTRY_PREFIX)

    def _session_is_editable(self) -> bool:
        session = self._selected_session
        return session is not None and not session.net_session_key.startswith(_BUNDLED_SESSION_PREFIX) and self._entry_is_editable()

    def _set_action_state(self) -> None:
        entry = self._entry_is_editable()
        session = self._session_is_editable()
        self.more_entry_btn.setEnabled(entry)
        for action in (self.edit_entry_action, self.clone_entry_action, self.retire_entry_action, self.delete_entry_action, self.new_session_action):
            action.setEnabled(entry)
        self.more_session_btn.setVisible(entry)
        for action in (self.edit_session_action, self.clone_session_action, self.retire_session_action, self.delete_session_action):
            action.setEnabled(session)
        self.review_meeting_btn.setVisible(bool(self.meeting_rows.rows) and not self._reviewed_sessions)
        self.open_publisher_btn.setVisible(self._publisher_url.isValid())
        role = "secondary" if self.meeting_rows.rows else "primary"
        self.open_publisher_btn.setStyleSheet(button_style(role, active_app_theme()))
        keys = self._reviewed_sessions
        scheduled = len(keys) == 1 and self._session_is_scheduled(keys[0])
        self.add_hf_net_btn.setText("Open Schedule" if scheduled else "Add to HF Nets")
        eligible = bool(keys) and all(self._is_hf_handoff_eligible(key) for key in keys)
        self.add_hf_net_btn.setVisible(eligible)
        self.add_hf_net_btn.setEnabled(eligible and not self._handoff_worker.busy)

    def _session_is_scheduled(self, session_key: str) -> bool:
        snapshot = self._snapshot
        usage = snapshot.session_usage.get(session_key) if snapshot is not None else None
        return bool(usage and usage.by_kind.get("hf_schedules", 0))

    def _populate_source_combo(self, combo: QComboBox, selected_key: str | None = None) -> None:
        """Use the already loaded catalog metadata when editing a selected item."""
        key = str(selected_key or STATION_MANUAL_SOURCE_KEY).strip()
        sources = () if self._snapshot is None else tuple(
            source for source in self._snapshot.sources.values()
            if source.source_kind == "station" and not source.read_only
        )
        choices = [(source.label, source.source_key) for source in sources]
        known = {choice_key for _label, choice_key in choices}
        if selected_key and key not in known:
            choices.append((source_label(self._snapshot, key) if self._snapshot else "Catalog source unavailable", key))
        if key == STATION_MANUAL_SOURCE_KEY and key not in known:
            choices.append(("Station Resources", key))
        prior = combo.blockSignals(True)
        try:
            combo.clear()
            for label, source_key in sorted(choices, key=lambda choice: (choice[0].casefold(), choice[1])):
                combo.addItem(label, source_key)
            combo.setCurrentIndex(combo.findData(key))
        finally:
            combo.blockSignals(prior)

    def _populate_frequency_combo(self, selected_key: str | None = None) -> None:
        key = str(selected_key or "").strip()
        rows = () if self._snapshot is None else self._snapshot.frequencies
        prior = self.session_frequency_combo.blockSignals(True)
        try:
            self.session_frequency_combo.clear()
            self.session_frequency_combo.addItem("Choose a frequency", None)
            for resource in rows:
                resource_key = resource.frequency_resource_key
                if resource_key.startswith(_BUNDLED_FREQUENCY_PREFIX) and resource_key != key:
                    continue
                self.session_frequency_combo.addItem(
                    frequency_caption_text(resource), resource.frequency_resource_key
                )
            if key:
                index = self.session_frequency_combo.findData(key)
                if index < 0:
                    self.session_frequency_combo.addItem("Frequency unavailable", key)
                    index = self.session_frequency_combo.count() - 1
                self.session_frequency_combo.setCurrentIndex(index)
        finally:
            self.session_frequency_combo.blockSignals(prior)

    def _show_editor(self, editor: QWidget, focus: QWidget) -> None:
        self._open_selected_details()
        self.detail_layout.insertWidget(0, editor)
        editor.show()
        self._update_detail_tab_text()
        self.detail_layout.activate()
        focus.setFocus(Qt.OtherFocusReason)
        self.detail_scroll.ensureWidgetVisible(focus)

    def _dismiss_editor(self, editor: QWidget) -> None:
        editor.hide()
        self._update_detail_tab_text()
        self._refresh_sessions()
        self._queue_selected_detail()

    def begin_new_entry(self) -> None:
        self._editing_entry = None
        self.entry_key_edit.setReadOnly(False)
        for field in (self.entry_name_edit, self.entry_scope_edit, self.entry_description_edit):
            field.clear()
        self._populate_source_combo(self.entry_source_edit)
        self.entry_key_edit.setText(new_net_entry_key())
        self._show_editor(self.entry_editor, self.entry_name_edit)

    def begin_edit_entry(self) -> None:
        if not self._entry_is_editable():
            return
        entry = self._selected_entry
        self._editing_entry = entry
        self.entry_key_edit.setText(entry.net_entry_key)
        self.entry_key_edit.setReadOnly(True)
        self._populate_source_combo(self.entry_source_edit, entry.source_key)
        self.entry_name_edit.setText(entry.name)
        self.entry_scope_edit.setText(entry.scope or "")
        self.entry_description_edit.setText(entry.description or "")
        self._show_editor(self.entry_editor, self.entry_name_edit)

    def begin_clone_entry(self) -> None:
        if not self._entry_is_editable():
            return
        self._editing_entry = None
        self.entry_key_edit.setText(new_net_entry_key())
        self.entry_key_edit.setReadOnly(False)
        self._populate_source_combo(self.entry_source_edit)
        self.entry_name_edit.setText(f"{self._selected_entry.name} copy")
        self.entry_scope_edit.setText(self._selected_entry.scope or "")
        self.entry_description_edit.setText(self._selected_entry.description or "")
        self._show_editor(self.entry_editor, self.entry_name_edit)

    def save_entry(self) -> None:
        source_key = str(self.entry_source_edit.currentData() or "")
        fields = {
            "source_key": source_key,
            "name": self.entry_name_edit.text(),
            "description": self.entry_description_edit.text().strip() or None,
            "scope": self.entry_scope_edit.text().strip() or None,
        }
        try:
            if self._editing_entry is not None:
                entry = replace(self._editing_entry, **fields)
            else:
                entry = NetDirectoryEntry(self.entry_key_edit.text(), **fields)
            if source_key == STATION_MANUAL_SOURCE_KEY:
                self.store.ensure_station_source()
            if self._editing_entry is not None:
                self.store.update_net_entry(entry)
            else:
                self.store.create_net_entry(entry)
        except (CatalogValidationError, ReadOnlyResourceError, ValueError) as exc:
            self.status_label.setText(f"Cannot save directory entry: {exc}")
            return
        self._selected_entry = entry
        self._selected_publisher = None
        self._dismiss_editor(self.entry_editor)
        self.refresh_results()
        self.status_label.setText("Directory entry saved.")

    def retire_entry(self) -> None:
        if not self._entry_is_editable():
            return
        try:
            self.store.retire_net_entry(self._selected_entry.net_entry_key)
        except (CatalogValidationError, ReadOnlyResourceError) as exc:
            self.status_label.setText(f"Cannot retire directory entry: {exc}")
            return
        self.refresh_results()
        self.status_label.setText("Directory entry retired. Historical meeting references remain available.")

    def delete_entry(self) -> None:
        if not self._entry_is_editable():
            return
        entry = self._selected_entry
        usage = self._snapshot.entry_usage.get(entry.net_entry_key) if self._snapshot else None
        if usage and usage.is_referenced:
            self.status_label.setText(f"Used by {usage.total_references} record(s). Retire the directory entry to keep its references.")
            return
        if QMessageBox.question(self, "Delete directory entry", f"Delete '{entry.name}'? This cannot be undone.") != QMessageBox.Yes:
            return
        try:
            self.store.delete_net_entry_if_unreferenced(entry.net_entry_key)
        except (ReferencedResourceError, ReadOnlyResourceError) as exc:
            self.status_label.setText(f"Cannot delete directory entry: {exc}")
            return
        self._selected_entry = None
        self.refresh_results()
        self.status_label.setText("Directory entry deleted.")

    def _clear_default_duration(self) -> None:
        self._using_default_duration = False
        self.default_duration_label.hide()

    def begin_new_session(self) -> None:
        if not self._entry_is_editable():
            return
        self._editing_session = None
        self._session_template = None
        self._session_parent_key = self._selected_entry.net_entry_key
        self.session_editor_context.setText(f"New meeting for {self._selected_entry.name}")
        self.session_key_edit.setReadOnly(False)
        self.session_key_edit.setText(new_net_session_key())
        for field in (self.session_recurrence_edit, self.session_day_edit, self.session_start_edit, self.session_timezone_edit):
            field.clear()
        self._using_default_duration = True
        self.session_duration_edit.setText("60")
        self.default_duration_label.show()
        self._populate_source_combo(self.session_source_edit)
        self.session_service_edit.setCurrentText("AMATEUR")
        self.session_frequency_edit.clear()
        self._populate_frequency_combo()
        self._show_editor(self.session_editor, self.session_recurrence_edit)

    def begin_edit_session(self) -> None:
        session = self._selected_session
        if not self._session_is_editable():
            return
        self._editing_session = session
        self._session_template = None
        self._session_parent_key = session.net_entry_key
        self.session_editor_context.setText(f"Edit meeting for {self._selected_entry.name}")
        self.session_key_edit.setText(session.net_session_key)
        self.session_key_edit.setReadOnly(True)
        self._populate_source_combo(self.session_source_edit, session.source_key)
        self.session_frequency_edit.setText(session.frequency_resource_key or "")
        self._populate_frequency_combo(session.frequency_resource_key)
        if self.session_service_edit.findText(session.service) < 0:
            self.session_service_edit.addItem(session.service)
        self.session_service_edit.setCurrentText(session.service)
        self.session_recurrence_edit.setText(session.recurrence or "")
        self.session_day_edit.setText(session.day_utc or "")
        self.session_start_edit.setText(session.local_start_time or "")
        self.session_timezone_edit.setText(session.timezone or "")
        self.session_duration_edit.setText(str(session.duration_minutes) if session.duration_minutes is not None else "")
        self._clear_default_duration()
        self._show_editor(self.session_editor, self.session_recurrence_edit)

    def begin_clone_session(self) -> None:
        if not self._session_is_editable():
            return
        self.begin_edit_session()
        self._session_template = self._editing_session
        self._editing_session = None
        self.session_editor_context.setText(f"New copy of meeting for {self._selected_entry.name}")
        self.session_key_edit.setReadOnly(False)
        self.session_key_edit.setText(new_net_session_key())
        self._populate_source_combo(self.session_source_edit)

    def save_session(self) -> None:
        if self._session_parent_key is None:
            return
        source_key = str(self.session_source_edit.currentData() or "")
        frequency_key = str(self.session_frequency_combo.currentData() or "") or None
        local_start = self.session_start_edit.text().strip() or None
        duration_text = self.session_duration_edit.text().strip()
        try:
            use_default = self._using_default_duration and duration_text == "60"
            duration = int(duration_text) if duration_text and (local_start or not use_default) else None
            fields = {
                "net_session_key": self.session_key_edit.text(),
                "net_entry_key": self._session_parent_key,
                "source_key": source_key,
                "service": self.session_service_edit.currentText(),
                "frequency_resource_key": frequency_key,
                "recurrence": self.session_recurrence_edit.text().strip() or None,
                "day_utc": self.session_day_edit.text().strip() or None,
                "local_start_time": local_start,
                "timezone": self.session_timezone_edit.text().strip() or None,
                "duration_minutes": duration,
            }
            if self._editing_session is not None:
                session = replace(self._editing_session, **fields)
            elif self._session_template is not None:
                session = replace(
                    self._session_template, **fields, active=True, retired=False,
                    replacement_net_session_key=None, content_hash=None, version_hash=None,
                    created_utc=None, updated_utc=None,
                )
            else:
                session = NetDirectorySession(**fields)
            if source_key == STATION_MANUAL_SOURCE_KEY:
                self.store.ensure_station_source()
            if self._editing_session is not None:
                self.store.update_session(session)
            else:
                self.store.create_session(session)
        except (CatalogValidationError, ReadOnlyResourceError, ValueError) as exc:
            self.status_label.setText(f"Cannot save net meeting: {exc}")
            return
        self._dismiss_editor(self.session_editor)
        self.refresh_results()
        self.status_label.setText("Published net meeting saved.")

    def retire_session(self) -> None:
        if not self._session_is_editable():
            return
        try:
            self.store.retire_session(self._selected_session.net_session_key)
        except (CatalogValidationError, ReadOnlyResourceError) as exc:
            self.status_label.setText(f"Cannot retire net meeting: {exc}")
            return
        self.refresh_results()
        self.status_label.setText("Published net meeting retired. Existing schedules remain reviewable.")

    def delete_session(self) -> None:
        if not self._session_is_editable():
            return
        session = self._selected_session
        usage = self._snapshot.session_usage.get(session.net_session_key) if self._snapshot else None
        if usage and usage.is_referenced:
            self.status_label.setText(f"Used by {usage.total_references} record(s). Retire the meeting to keep its references.")
            return
        if QMessageBox.question(self, "Delete published net meeting", "Delete this unreferenced net meeting? This cannot be undone.") != QMessageBox.Yes:
            return
        try:
            self.store.delete_session_if_unreferenced(session.net_session_key)
        except (ReferencedResourceError, ReadOnlyResourceError) as exc:
            self.status_label.setText(f"Cannot delete net meeting: {exc}")
            return
        self._selected_session = None
        self.refresh_results()
        self.status_label.setText("Published net meeting deleted.")

    @staticmethod
    def _listing_text(retired: bool, active: bool) -> str:
        if retired:
            return "Retired"
        return "Listed" if active else "Unlisted"


__all__ = ["NetDirectoryView", "new_net_entry_key", "new_net_session_key"]
