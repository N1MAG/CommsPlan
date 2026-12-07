"""Bounded Frequency Catalog workspace for Tools & Resources."""

from __future__ import annotations

from functools import partial
import uuid

from PySide6.QtCore import Qt, QTimer, Signal, QEvent, QSignalBlocker, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QTabBar,
)

from freqinout.core.frequency_discovery import load_frequency_discovery_snapshot, safe_publisher_url
from freqinout.core.resource_catalog_models import (
    CatalogValidationError,
    CatalogSource,
    FrequencyReferenceDetails,
    FrequencyResource,
    PublisherReference,
    ReadOnlyResourceError,
    ReferencedResourceError,
)
from freqinout.core.resource_catalog_store import (
    MAX_RESULTS,
    STATION_MANUAL_SOURCE_KEY,
    ResourceCatalogStore,
)
from freqinout.gui.resource_catalog_snapshot import (
    ResourceCatalogSnapshot,
    ResourceCatalogSnapshotService,
    filter_frequencies,
    source_label,
    load_resource_catalog_snapshot,
)
from freqinout.gui.resource_picker import frequency_where_text, frequency_programming_text, resource_status_text
from freqinout.gui.resource_record_rows import ResourceRecord, ResourceRecordRows
from freqinout.gui.theme import (
    active_app_theme,
    button_height_for_font,
    button_style,
    control_height_for_font,
    control_width_for_text,
    label_style,
    ThemedItemCheckDelegate,
)


def new_frequency_resource_key() -> str:
    return f"frequency_{uuid.uuid4()}"


def hz_from_text(value: str) -> int | None:
    """Parse an editor Hz field without accepting display-MHz comparison keys."""
    text = str(value or "").strip().replace(",", "")
    return int(text) if text else None


class _MultiChoiceFilter(QPushButton):
    changed = Signal()

    def __init__(self, caption: str, all_label: str, parent: QWidget) -> None:
        super().__init__(all_label, parent)
        self.caption = caption
        self.all_label = all_label
        self.setAccessibleName(caption)
        self.setMenu(QMenu(self))
        self._choices: tuple[tuple[str, str], ...] = ()
        self.setEnabled(False)

    def set_choices(self, choices: tuple[tuple[str, str], ...]) -> None:
        if choices == self._choices:
            return
        checked = set(self.values())
        self._choices = choices
        self.setEnabled(bool(choices))
        self.menu().clear()
        self.menu().addAction(self.all_label, lambda: self.clear_values(notify=True))
        self.menu().addSeparator()
        for value, label in choices:
            action = self.menu().addAction(label)
            action.setData(value)
            action.setCheckable(True)
            action.setChecked(value in checked)
            action.triggered.connect(self._changed)
        self._update_caption()

    def _changed(self) -> None:
        self._update_caption()
        self.changed.emit()

    def _update_caption(self) -> None:
        labels = self.labels()
        self.setText(labels[0] if len(labels) == 1 else f"{len(labels)} selected" if labels else self.all_label)
        self.setAccessibleDescription(", ".join(labels) or self.all_label)
        self.setToolTip(self.accessibleDescription())

    def clear_values(self, *, notify: bool = False) -> None:
        for action in self.menu().actions():
            action.setChecked(False)
        self._update_caption()
        if notify:
            self.changed.emit()

    def values(self) -> tuple[str, ...]:
        return tuple(action.data() for action in self.menu().actions() if action.isChecked())

    def labels(self) -> tuple[str, ...]:
        return tuple(action.text() for action in self.menu().actions() if action.isChecked())


class FrequencyCatalogView(QWidget):
    """Frequency catalog browser/editor. All reads are bounded store calls."""

    review_export_requested = Signal(object)

    def __init__(self, store: ResourceCatalogStore, parent: QWidget | None = None, *,
                 snapshot_service: ResourceCatalogSnapshotService | None = None,
                 discovery_enabled: bool = False) -> None:
        super().__init__(parent)
        self.store = store
        self._selected: FrequencyResource | None = None
        self._editing_key: str | None = None
        self._editor_original: FrequencyResource | None = None
        self._export_selected_keys: set[str] = set()
        self._populating_results = False
        self._snapshot: ResourceCatalogSnapshot | None = None
        self._frequency_offset = 0
        self._discovery_enabled = discovery_enabled
        self._published_collection = self._requested_collection = "all"
        self._published_offset = self._requested_offset = 0
        self._show_regional_publishers = False
        self._shown_publisher_references: tuple[bool, bool, tuple[PublisherReference, ...]] | None = None
        self._wide_discovery = None
        self._count_in_pager = False
        self._default_snapshot_service = snapshot_service is None
        self._snapshot_service = snapshot_service or ResourceCatalogSnapshotService(store)
        close_service = getattr(self._snapshot_service, "close", None)
        if callable(close_service):
            self.destroyed.connect(lambda *_: close_service())
        self._snapshot_timer = QTimer(self)
        self._snapshot_timer.setInterval(10)
        self._snapshot_timer.timeout.connect(self._take_snapshot)
        self._column_timer = QTimer(self)
        self._column_timer.setSingleShot(True)
        self._column_timer.timeout.connect(self._fit_columns)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(self._search_catalog)
        self._build_ui()
        self.refresh_results()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        self.title_label = QLabel("Frequency Catalog", self)
        self.title_label.hide()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search label, channel, frequency, locality, or coverage")
        self.search_edit.setAccessibleName("Frequency catalog search")
        if self._discovery_enabled:
            self.search_edit.textChanged.connect(self._schedule_search)
        else:
            self.search_edit.textChanged.connect(self._render_cached_results)
        self.search_edit.returnPressed.connect(self._search_catalog)
        if not self._discovery_enabled:
            self.search_edit.setToolTip("Typing filters the loaded page. Press Enter to search the full catalog. Reference guidance is advisory and does not assess transmit authorization.")
            layout.addWidget(self.search_edit)
        filters = QHBoxLayout()
        self.filters_row = filters
        self.service_filter = QComboBox(self)
        self.service_filter.addItem("Service: All", None)
        self.service_filter.addItem("Amateur", "AMATEUR")
        self.service_filter.addItem("GMRS", "GMRS")
        for service in ("FRS", "MURS", "OTHER"):
            self.service_filter.addItem(service, service)
        if not self._discovery_enabled:
            self.service_filter.currentIndexChanged.connect(self._render_cached_results)
        self.service_filter.currentIndexChanged.connect(self._search_catalog)
        if not self._discovery_enabled:
            filters.addWidget(self.service_filter)
        self.status_filter = QComboBox(self)
        self.status_filter.addItem("Listing: Listed", True)
        self.status_filter.addItem("Retired", False)
        self.status_filter.addItem("All listings", None)
        if not self._discovery_enabled:
            self.status_filter.currentIndexChanged.connect(self._render_cached_results)
        self.status_filter.currentIndexChanged.connect(self._search_catalog)
        if not self._discovery_enabled:
            filters.addWidget(self.status_filter)
        filters.addStretch(1)
        self.new_btn = QPushButton("New", self)
        self.details_btn = QPushButton("Details", self)
        self.import_radio_btn = QPushButton("Import radio files…", self)
        self.import_radio_btn.clicked.connect(self.import_radio_files)
        self.more_btn = QPushButton("More", self)
        self.more_menu = QMenu(self.more_btn)
        self.more_btn.setMenu(self.more_menu)
        if not self._discovery_enabled:
            for button in (self.new_btn, self.details_btn, self.import_radio_btn, self.more_btn):
                filters.addWidget(button)
            layout.addLayout(filters)
            self._build_legacy_results(layout)
        footer = QHBoxLayout()
        self.previous_page_btn = QPushButton("Previous", self)
        self.next_page_btn = QPushButton("Next", self)
        self.previous_page_btn.clicked.connect(lambda: self._change_frequency_page(-1))
        self.next_page_btn.clicked.connect(lambda: self._change_frequency_page(1))
        footer.addWidget(self.previous_page_btn)
        footer.addWidget(self.next_page_btn)
        self.export_selection_label = QLabel("No frequencies selected for export.", self)
        self.export_selection_label.setAccessibleName("Frequency export selection summary")
        if not self._discovery_enabled:
            footer.addWidget(self.export_selection_label, 1)
        self.clear_export_selection_btn = QPushButton("Clear selection", self)
        self.clear_export_selection_btn.setAccessibleName("Clear selected frequencies for export")
        self.clear_export_selection_btn.clicked.connect(self.clear_export_selection)
        self.review_export_btn = QPushButton("Review export…", self)
        self.review_export_btn.setAccessibleName("Review selected frequencies for export")
        self.review_export_btn.setToolTip("Preview selected frequencies and included catalog dependencies before choosing a file.")
        self.review_export_btn.clicked.connect(self.request_export_review)
        if not self._discovery_enabled:
            footer.addWidget(self.clear_export_selection_btn)
            footer.addWidget(self.review_export_btn)
            layout.addLayout(footer)
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        if not self._discovery_enabled:
            layout.addWidget(self.status_label)

        self.details_dialog = QDialog(self)
        self.details_dialog.setWindowTitle("Frequency details")
        details_layout = QVBoxLayout(self.details_dialog)
        self.details_scroll = QScrollArea(self.details_dialog)
        self.details_scroll.setWidgetResizable(True)
        self.details_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        details_body = QWidget(self.details_scroll)
        self.details_scroll.setWidget(details_body)
        details_body_layout = QVBoxLayout(details_body)
        self.detail_label = QLabel("Select a frequency resource to review its catalog source and station impact.", self.details_dialog)
        self.detail_label.setTextFormat(Qt.PlainText)
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details_body_layout.addWidget(self.detail_label)
        self.usage_label = QLabel("Used by: —", self.details_dialog)
        self.usage_label.setWordWrap(True)
        details_body_layout.addWidget(self.usage_label)
        details_body_layout.addStretch(1)
        details_layout.addWidget(self.details_scroll, 1)
        self.copy_details_btn = QPushButton("Copy details", self.details_dialog)
        self.copy_details_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.detail_label.text() + "\n" + self.usage_label.text()))
        details_layout.addWidget(self.copy_details_btn)
        self.details_btn.clicked.connect(self.show_details)

        self.edit_btn = QPushButton("Edit", self)
        self.clone_btn = QPushButton("Clone", self)
        self.retire_btn = QPushButton("Retire", self)
        self.delete_btn = QPushButton("Delete", self)
        for button in (self.edit_btn, self.clone_btn, self.retire_btn, self.delete_btn):
            button.hide()
            action = self.more_menu.addAction(button.text())
            action.triggered.connect(button.click)
            button._menu_action = action
        self.more_menu.addSeparator()
        refresh_action = self.more_menu.addAction("Refresh")
        refresh_action.triggered.connect(self.refresh_results)

        self.editor_dialog = QDialog(self)
        self.editor_dialog.setWindowModality(Qt.WindowModal)
        self.editor_dialog.setWindowTitle("Frequency resource")
        editor_dialog_layout = QVBoxLayout(self.editor_dialog)
        self.detail_scroll = QScrollArea(self.editor_dialog)
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        editor_dialog_layout.addWidget(self.detail_scroll)
        detail = QWidget(self.detail_scroll)
        self.detail_scroll.setWidget(detail)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        editor_frame = QFrame(detail)
        editor_frame.setFrameShape(QFrame.StyledPanel)
        editor_layout = QFormLayout(editor_frame)
        editor_layout.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        editor_layout.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.key_edit = QLineEdit(editor_frame)
        self.source_edit = QComboBox(editor_frame)
        self.source_edit.setAccessibleName("Catalog source")
        self.label_edit = QLineEdit(editor_frame)
        self.kind_edit = QComboBox(editor_frame)
        self.kind_edit.addItems(["simplex", "repeater", "channel", "band_range"])
        self.editor_service = QComboBox(editor_frame)
        self.editor_service.addItems(["AMATEUR", "GMRS", "FRS", "MURS", "OTHER"])
        self.center_hz_edit = QLineEdit(editor_frame)
        self.lower_hz_edit = QLineEdit(editor_frame)
        self.upper_hz_edit = QLineEdit(editor_frame)
        self.receive_hz_edit = QLineEdit(editor_frame)
        self.transmit_hz_edit = QLineEdit(editor_frame)
        self.band_edit = QLineEdit(editor_frame)
        self.channel_edit = QLineEdit(editor_frame)
        self.mode_edit = QLineEdit(editor_frame)
        self.notes_edit = QLineEdit(editor_frame)
        self.key_edit.setVisible(False)
        for label, widget in (("Catalog source", self.source_edit), ("Label", self.label_edit), ("Kind", self.kind_edit), ("Service", self.editor_service), ("Center frequency (Hz)", self.center_hz_edit), ("Lower frequency (Hz)", self.lower_hz_edit), ("Upper frequency (Hz)", self.upper_hz_edit), ("Receive frequency (Hz)", self.receive_hz_edit), ("Transmit frequency (Hz)", self.transmit_hz_edit), ("Band", self.band_edit), ("Channel", self.channel_edit), ("Mode", self.mode_edit), ("Notes", self.notes_edit)):
            editor_layout.addRow(label, widget)
        editor_actions = QHBoxLayout()
        self.save_btn = QPushButton("Save", self.editor_dialog)
        self.cancel_btn = QPushButton("Cancel", self.editor_dialog)
        editor_actions.addWidget(self.save_btn)
        editor_actions.addWidget(self.cancel_btn)
        detail_layout.addWidget(editor_frame)
        self.editor_frame = editor_frame
        self.editor_status_label = QLabel("", self.editor_dialog)
        self.editor_status_label.setTextFormat(Qt.PlainText)
        self.editor_status_label.setWordWrap(True)
        self.editor_status_label.hide()
        editor_dialog_layout.addWidget(self.editor_status_label)
        editor_dialog_layout.addLayout(editor_actions)
        detail_layout.addStretch(1)
        self.new_btn.clicked.connect(self.begin_new)
        self.edit_btn.clicked.connect(self.begin_edit)
        self.clone_btn.clicked.connect(self.begin_clone)
        self.retire_btn.clicked.connect(self.retire_selected)
        self.delete_btn.clicked.connect(self.delete_selected)
        self.save_btn.clicked.connect(self.save_editor)
        self.cancel_btn.clicked.connect(self.cancel_editor)
        self.editor_frame.setVisible(False)
        if self._discovery_enabled:
            self._build_discovery(layout, footer)
        self.apply_theme()
        self._set_action_state()

    def _build_legacy_results(self, layout: QVBoxLayout) -> None:
        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(["Export", "Label", "Service", "Frequency", "Catalog source", "Listing"])
        self.table.setAccessibleName("Frequency catalog results")
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.itemChanged.connect(self._export_item_changed)
        self.table.installEventFilter(self)
        self.table.itemDoubleClicked.connect(lambda _item: self.show_details())
        self.table.setItemDelegateForColumn(0, ThemedItemCheckDelegate(self.table))
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        for column in (0, 2, 3, 5):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, 1)

    def _build_discovery(self, layout: QVBoxLayout, pager: QHBoxLayout) -> None:
        self._discovery_headings = []
        self._discovery_muted = []
        self._discovery_toolbar = QHBoxLayout()
        self._browse_group = QWidget(self)
        self._browse_layout = QBoxLayout(QBoxLayout.TopToBottom, self._browse_group)
        self._browse_layout.setContentsMargins(0, 0, 0, 0)
        self.collection_filter = QComboBox(self._browse_group)
        for label, key in (
            ("All frequencies", "all"), ("Known HF Groups", "groups"), ("Calling & mode frequencies", "calling"),
            ("Regional band plans", "regional"), ("My frequencies", "mine"),
        ):
            self.collection_filter.addItem(label, key)
        self._add_filter(self._browse_layout, "Browse", self.collection_filter)
        self._browse_layout.setStretchFactor(self.collection_filter, 1)
        self.collection_filter.currentIndexChanged.connect(self._search_catalog)
        self.filters_btn = QPushButton("Filters", self)
        self.filters_btn.setCheckable(True)
        self.filters_btn.toggled.connect(self._update_discovery_panels)
        self._discovery_toolbar.addWidget(self.filters_btn)
        self.more_btn.setAccessibleName("Frequency catalog actions")
        self._discovery_toolbar.addWidget(self.more_btn)
        layout.addLayout(self._discovery_toolbar)

        self.filter_summary = self._discovery_label("", muted=True)
        layout.addWidget(self.filter_summary)
        self._discovery_actions = controls = QHBoxLayout()
        self.title_label.show()
        controls.addWidget(self.title_label, 1)
        controls.addWidget(self.new_btn)
        controls.addWidget(self.import_radio_btn)
        layout.addLayout(controls)
        self.details_btn.hide()
        self.search_edit.setPlaceholderText("Search references")
        self.search_edit.setClearButtonEnabled(True)
        layout.addWidget(self.search_edit)

        self._compact_nav = QTabBar(self)
        self._compact_nav.addTab("Results")
        self._compact_nav.addTab("Selected details")
        self._compact_nav.setExpanding(False)
        self._compact_nav.setAccessibleName("Frequency catalog view")
        self._compact_nav.currentChanged.connect(self._update_discovery_panels)
        layout.addWidget(self._compact_nav)

        self._discovery_body = QBoxLayout(QBoxLayout.LeftToRight)
        self._discovery_body.setSpacing(12)
        layout.addLayout(self._discovery_body, 1)
        self._filter_scroll, self._filter_layout = self._discovery_scroll("Frequency filters")
        self._filter_layout.addWidget(self._browse_group)
        self.country_filter = QComboBox(self)
        self.country_filter.addItem("United States", "US")
        self._add_filter(self._filter_layout, "Country", self.country_filter)
        self.state_filter = _MultiChoiceFilter("State / territory", "All states", self)
        self.band_filter = _MultiChoiceFilter("Band", "All bands", self)
        self.mode_filter = _MultiChoiceFilter("Mode / application", "All modes", self)
        self.band_filter.set_choices(tuple((key, key) for key in (
            "HF", "160 m", "80 m", "60 m", "40 m", "30 m", "20 m", "17 m", "15 m", "12 m", "10 m",
            "6 m", "2 m", "1.25 m", "70 cm", "33 cm", "23 cm",
        )))
        self.mode_filter.set_choices(tuple((key, key) for key in ("FM", "SSB", "USB", "LSB", "CW", "JS8", "VarAC", "Digi", "AM")))
        for choice in (self.state_filter, self.band_filter, self.mode_filter):
            self._add_filter(self._filter_layout, choice.caption, choice)
            choice.changed.connect(self._search_catalog)
        self.purpose_filter = QComboBox(self)
        self.purpose_filter.addItem("All purposes", "")
        for label, key in (("Calling", "calling"), ("Activity", "activity"), ("Group", "group"),
                           ("Regional guidance", "regional guidance")):
            self.purpose_filter.addItem(label, key)
        self._add_filter(self._filter_layout, "Purpose", self.purpose_filter)
        self.include_national = QCheckBox("Include national references", self)
        self.include_national.setChecked(True)
        self.include_national.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._filter_layout.addWidget(self.include_national)
        self._regional_filter_note = self._discovery_label(
            "Regional frequencies cover selected areas and bands. Publisher links use the area and text search.",
            muted=True,
        )
        self._filter_layout.addWidget(self._regional_filter_note)
        self.refinements_btn = QPushButton("More refinements", self)
        self.refinements_btn.setCheckable(True)
        self.refinements_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._filter_layout.addWidget(self.refinements_btn)
        self.refinements_panel = QWidget(self)
        refinements = QVBoxLayout(self.refinements_panel)
        refinements.setContentsMargins(0, 0, 0, 0)
        self.source_filter = QComboBox(self)
        self.source_filter.addItem("All sources", "")
        self._add_filter(refinements, "Service", self.service_filter)
        self._add_filter(refinements, "Source", self.source_filter)
        self._add_filter(refinements, "Listing", self.status_filter)
        self.refinements_panel.hide()
        self.refinements_btn.toggled.connect(self.refinements_panel.setVisible)
        self._filter_layout.addWidget(self.refinements_panel)
        self.clear_filters_btn = QPushButton("Clear filters", self)
        self.clear_filters_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.clear_filters_btn.clicked.connect(self._clear_discovery_filters)
        self._filter_layout.addStretch(1)
        self._filter_layout.addWidget(self.clear_filters_btn)
        self._discovery_body.addWidget(self._filter_scroll)
        for combo in (self.purpose_filter, self.source_filter):
            combo.currentIndexChanged.connect(self._search_catalog)
        self.include_national.toggled.connect(self._search_catalog)

        self._result_stack = QStackedWidget(self)
        self._result_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self._results_panel = QWidget(self)
        self._frequency_results_layout = results = QVBoxLayout(self._results_panel)
        self._frequency_pager = pager
        results.setContentsMargins(0, 0, 0, 0)
        self.result_count_label = self._discovery_label("", muted=True)
        results.addWidget(self.result_count_label)
        self.result_rows = ResourceRecordRows(
            ("Reference", "Frequency", "Mode", "Area"), self._results_panel, check_header="Export",
        )
        self.result_rows.setAccessibleName("Frequency catalog results")
        self.result_rows.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.result_rows.currentChanged.connect(self._discovery_selection_changed)
        self.result_rows.activated.connect(self._activate_selected_details)
        self.result_rows.checkToggled.connect(self._set_export_selected)
        self.result_rows.viewportResized.connect(lambda _: self._column_timer.start(0))
        self._export_column_visible = False
        self.result_rows.set_checks_visible(False)
        results.addWidget(self.result_rows, 1)
        self.page_label = self._discovery_label("", muted=True)
        self.page_label.setAlignment(Qt.AlignCenter)
        pager.insertWidget(1, self.page_label, 1)
        results.addLayout(pager)
        self._result_stack.addWidget(self._results_panel)
        self._regional_panel, self._regional_layout = self._discovery_scroll("Regional publisher references")
        self._result_stack.addWidget(self._regional_panel)
        self._discovery_body.addWidget(self._result_stack, 3)

        self._inspector, detail = self._discovery_scroll("Selected frequency details")
        self.inspector_title = self._discovery_label("Selected details", heading=True)
        self.inspector_frequency = self._discovery_label("", heading=True)
        self.inspector_context = self._discovery_label("")
        self.inspector_provenance = self._discovery_label("", muted=True)
        self.inspector_notes = self._discovery_label("")
        self.inspector_usage = self._discovery_label("", muted=True)
        for label in (
            self.inspector_title, self.inspector_frequency, self.inspector_context,
            self.inspector_notes, self.inspector_provenance,
        ):
            detail.addWidget(label)
        self.inspector_notes.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.publisher_btn = QPushButton("Open publisher", self)
        self.publisher_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.publisher_btn.clicked.connect(self._open_selected_publisher)
        detail.addWidget(self.publisher_btn)
        detail.addWidget(self.inspector_usage)
        self.save_reference_btn = QPushButton("Save as my frequency…", self)
        self.save_reference_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.save_reference_btn.clicked.connect(self.begin_clone)
        detail.addWidget(self.save_reference_btn)
        detail.addStretch(1)
        self._discovery_body.addWidget(self._inspector, 2)

        self._new_menu_action = self.more_menu.addAction("New frequency…", self.begin_new)
        self._import_menu_action = self.more_menu.addAction("Import radio files…", self.import_radio_files)
        for action in (self._new_menu_action, self._import_menu_action):
            self.more_menu.removeAction(action)
            self.more_menu.insertAction(self.edit_btn._menu_action, action)
        self._regional_publishers_action = self.more_menu.addAction("Publisher references…", self._toggle_regional_publishers)
        self._regional_publishers_action.setVisible(False)
        self._programming_details_action = self.more_menu.addAction("View programming details…", self.show_details)
        self._export_selection_action = self.more_menu.addAction("Select frequencies for export")
        self._export_selection_action.setCheckable(True)
        self._export_selection_action.toggled.connect(self._toggle_export_column)
        self._review_export_action = self.more_menu.addAction("Review export…", self.request_export_review)
        self.more_menu.addAction("Clear export selection", self.clear_export_selection)
        export_row = QHBoxLayout()
        export_row.addWidget(self.export_selection_label, 1)
        export_row.addWidget(self.clear_export_selection_btn)
        export_row.addWidget(self.review_export_btn)
        self._export_summary = QWidget(self)
        self._export_summary.setLayout(export_row)
        layout.addWidget(self._export_summary)
        self._export_summary.hide()
        self._export_selection_action.setEnabled(False)
        self._review_export_action.setEnabled(False)
        self.status_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status_label)
        self.status_label.hide()
        self._update_filter_summary()
        self._update_inspector(None)

    def _add_filter(self, layout: QBoxLayout, caption: str, widget: QWidget) -> None:
        label = self._discovery_label(caption, muted=True)
        label.setBuddy(widget)
        widget.setAccessibleName(caption)
        if isinstance(widget, QComboBox):
            widget.setProperty("fio_no_auto_fit", True)
            widget.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(8)
            widget.setToolTip(widget.currentText())
            widget.currentTextChanged.connect(widget.setToolTip)
        widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        layout.addWidget(label)
        layout.addWidget(widget)

    def _discovery_label(self, text: str, *, heading: bool = False, muted: bool = False) -> QLabel:
        label = QLabel(text, self)
        label.setWordWrap(True)
        label.setTextFormat(Qt.PlainText)
        if heading:
            self._discovery_headings.append(label)
        if muted:
            self._discovery_muted.append(label)
        return label

    def _discovery_scroll(self, name: str) -> tuple[QScrollArea, QVBoxLayout]:
        scroll = QScrollArea(self)
        scroll.setAccessibleName(name)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        body = QWidget(scroll)
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 4, 0)
        return scroll, layout

    def _clear_discovery_filters(self) -> None:
        self._search_timer.stop()
        controls = (self.search_edit, self.service_filter, self.status_filter, self.purpose_filter,
                    self.source_filter, self.include_national)
        previous = [widget.blockSignals(True) for widget in controls]
        try:
            self.search_edit.clear()
            for combo in controls[1:-1]:
                combo.setCurrentIndex(0)
            self.include_national.setChecked(True)
            for choice in (self.state_filter, self.band_filter, self.mode_filter):
                choice.clear_values()
        finally:
            for widget, prior in zip(controls, previous):
                widget.blockSignals(prior)
        self._search_catalog()

    def _update_filter_summary(self) -> None:
        states = self.state_filter.labels()
        location = ", ".join(states) if len(states) < 3 else f"{len(states)} states / territories"
        national = "National references included" if self.include_national.isChecked() else "National references excluded"
        details = [self.country_filter.currentText(), location or "All states", national]
        regional = self.collection_filter.currentData() == "regional"
        self._regional_filter_note.setVisible(regional)
        active = int(bool(states)) + int(not self.include_national.isChecked())
        active += sum(bool(choice.values()) for choice in (self.band_filter, self.mode_filter))
        active += sum(box.currentIndex() != 0 for box in (
            self.purpose_filter, self.service_filter, self.source_filter, self.status_filter,
        ))
        self.filters_btn.setText(f"Filters · {active} active" if active else "Filters")
        self.filter_summary.setText(" · ".join(details))

    def _fit_discovery(self) -> None:
        metrics = self.fontMetrics()
        sidebar = max(
            self.include_national.sizeHint().width(),
            control_width_for_text(self.collection_filter, "Calling & mode frequencies"),
        ) + self.style().pixelMetric(QStyle.PM_ScrollBarExtent) + metrics.horizontalAdvance("MM")
        inspector = metrics.horizontalAdvance("M" * 24)
        results = metrics.horizontalAdvance("M" * 56)
        wide = self.contentsRect().width() >= sidebar + inspector + results + self._discovery_body.spacing() * 4
        self._filter_scroll.setMinimumWidth(sidebar if wide else 0)
        self._filter_scroll.setMaximumWidth(sidebar if wide else 16777215)
        self._inspector.setMinimumWidth(inspector if wide else 0)
        self._inspector.setMaximumWidth(metrics.horizontalAdvance("M" * 30) if wide else 16777215)
        compact_height = max(28 * metrics.lineSpacing(), 15 * self.result_rows.row_height())
        count_in_pager = not wide and self.contentsRect().height() < compact_height
        if count_in_pager != self._count_in_pager:
            self._count_in_pager = count_in_pager
            # Give the table two more lines in a short embedded Resources view.
            self._browse_layout.setDirection(QBoxLayout.LeftToRight if count_in_pager else QBoxLayout.TopToBottom)
            if count_in_pager:
                self._frequency_pager.insertWidget(1, self.result_count_label, 1)
            else:
                self._frequency_results_layout.insertWidget(0, self.result_count_label)
        if wide != self._wide_discovery:
            self._wide_discovery = wide
            self._discovery_body.setDirection(QBoxLayout.LeftToRight if wide else QBoxLayout.TopToBottom)
            if wide:
                self._filter_scroll.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
                self._filter_layout.insertWidget(0, self._browse_group)
                self._discovery_actions.addWidget(self.more_btn)
            else:
                self._filter_scroll.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
                self._discovery_toolbar.insertWidget(0, self._browse_group, 1)
                self._discovery_toolbar.addWidget(self.more_btn)
            for button in (self.new_btn, self.import_radio_btn):
                button.setVisible(wide)
            for action in (self._new_menu_action, self._import_menu_action):
                action.setVisible(not wide)
            self.title_label.setVisible(wide)
            self.filters_btn.setVisible(not wide)
            self.filter_summary.setVisible(not wide)
            self._update_discovery_panels()

    def _update_discovery_panels(self, *_: object) -> None:
        wide = bool(self._wide_discovery)
        regional = self._published_collection == "regional"
        has_frequencies = self._snapshot is not None and bool(self._snapshot.frequencies)
        show_publishers = regional and (self._show_regional_publishers or not has_frequencies)
        filtering = self.filters_btn.isChecked() and not wide
        details = not show_publishers and self._compact_nav.currentIndex() == 1
        self._result_stack.setCurrentWidget(self._regional_panel if show_publishers else self._results_panel)
        self._compact_nav.setVisible(not wide and not show_publishers and not filtering)
        self._filter_scroll.setVisible(wide or filtering)
        self._result_stack.setVisible(not filtering and (wide or not details))
        self._inspector.setVisible(not show_publishers and not filtering and (wide or details))
        self._regional_publishers_action.setVisible(regional)
        self._regional_publishers_action.setEnabled(regional and has_frequencies)
        self._regional_publishers_action.setText("Show regional frequencies" if show_publishers else "Publisher references…")

    def _toggle_regional_publishers(self) -> None:
        self._show_regional_publishers = not self._show_regional_publishers
        self._update_discovery_panels()

    def _activate_selected_details(self, _key: str) -> None:
        if not self._wide_discovery:
            self._compact_nav.setCurrentIndex(1)
        else:
            self._inspector.setFocus()

    def _toggle_export_column(self, visible: bool) -> None:
        self._export_column_visible = visible
        self.result_rows.set_checks_visible(visible)
        self._update_export_selection_state()
        self._column_timer.start(0)

    def apply_theme(self) -> None:
        theme = active_app_theme()
        self.title_label.setStyleSheet(label_style("text", theme, weight=700))
        self.detail_label.setStyleSheet(label_style("text", theme))
        self.usage_label.setStyleSheet(label_style("muted", theme))
        self.status_label.setStyleSheet(label_style("muted", theme))
        for button in (
            self.copy_details_btn,
            self.details_btn,
            self.more_btn,
            self.import_radio_btn,
            self.previous_page_btn,
            self.next_page_btn,
            self.clear_export_selection_btn,
            self.review_export_btn,
            self.new_btn,
            self.edit_btn,
            self.clone_btn,
            self.retire_btn,
            self.delete_btn,
            self.save_btn,
            self.cancel_btn,
        ):
            button.setMinimumHeight(button_height_for_font(button))
        for button, role in (
            (self.copy_details_btn, "secondary"),
            (self.previous_page_btn, "secondary"),
            (self.next_page_btn, "secondary"),
            (self.import_radio_btn, "secondary"),
            (self.details_btn, "secondary"),
            (self.more_btn, "secondary"),
            (self.clear_export_selection_btn, "muted"),
            (self.review_export_btn, "primary"),
            (self.new_btn, "secondary"),
            (self.edit_btn, "secondary"),
            (self.clone_btn, "secondary"),
            (self.retire_btn, "eligible_warning"),
            (self.delete_btn, "eligible_danger"),
            (self.save_btn, "primary"),
            (self.cancel_btn, "muted"),
        ):
            button.setStyleSheet(button_style(role, theme))
        self.search_edit.setMinimumHeight(control_height_for_font(self.search_edit))
        for combo in (self.service_filter, self.status_filter, self.source_edit, self.kind_edit, self.editor_service):
            combo.setMinimumHeight(control_height_for_font(combo))
        for field in (
            self.label_edit,
            self.center_hz_edit,
            self.lower_hz_edit,
            self.upper_hz_edit,
            self.receive_hz_edit,
            self.transmit_hz_edit,
            self.band_edit,
            self.channel_edit,
            self.mode_edit,
            self.notes_edit,
        ):
            field.setMinimumHeight(control_height_for_font(field))
        if self._discovery_enabled:
            self.result_rows.apply_theme(theme)
            for label in self._discovery_headings:
                label.setStyleSheet(label_style("text", theme, weight=700))
            for label in self._discovery_muted:
                label.setStyleSheet(label_style("muted", theme))
            self._style_discovery_buttons(theme, (
                self.filters_btn, self.state_filter, self.band_filter, self.mode_filter, self.refinements_btn,
                self.clear_filters_btn, self.publisher_btn, self.save_reference_btn,
                *self._regional_panel.findChildren(QPushButton),
            ))
            for combo in (self.collection_filter, self.country_filter, self.purpose_filter, self.source_filter):
                combo.setMinimumHeight(control_height_for_font(combo))
            self._compact_nav.setMinimumHeight(control_height_for_font(self._compact_nav))
        else:
            self.table.setStyleSheet(f"QTableWidget {{ gridline-color: {theme['border']}; }}")
            self.table.verticalHeader().setDefaultSectionSize(
                control_height_for_font(self.table, vertical_padding=10, floor=1)
            )
            header = self.table.horizontalHeader()
            header.setMinimumHeight(control_height_for_font(header, vertical_padding=10, floor=1))
        self._column_timer.start(0)

    def _style_discovery_buttons(self, theme, buttons) -> None:
        for button in buttons:
            button.setMinimumHeight(button_height_for_font(button))
            button.setStyleSheet(button_style("primary" if button is self.save_reference_btn else "muted", theme))

    def _fit_columns(self) -> None:
        """Keep names and complete frequencies ahead of secondary listing metadata."""
        if self._discovery_enabled:
            self._fit_discovery()
            metrics = self.result_rows.fontMetrics()
            padding = metrics.horizontalAdvance("MM")
            primary = sum(self.result_rows.preferred_column_width(column) for column in (1, 2))
            primary += metrics.horizontalAdvance("Reference description") + padding
            if self._export_column_visible:
                primary += metrics.horizontalAdvance("Export") + padding
            area = metrics.horizontalAdvance("United States") + padding
            self.result_rows.set_column_width(3, area)
            self.result_rows.set_column_hidden(3, primary + area > self.result_rows.viewport().width())
            return
        header = self.table.horizontalHeader()
        metrics = self.table.fontMetrics()
        padding = metrics.horizontalAdvance("MM")
        primary = sum(header.sectionSize(column) for column in (0, 2, 3))
        primary += metrics.horizontalAdvance("Frequency name and locality") + padding
        secondary = metrics.horizontalAdvance("Catalog source") + metrics.horizontalAdvance("Listing") + 2 * padding
        compact = primary + secondary > self.table.viewport().width()
        for column in (4, 5):
            self.table.setColumnHidden(column, compact)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_column_timer"):
            self._column_timer.start(0)

    def eventFilter(self, watched, event):
        if watched is getattr(self, "table", None) and event.type() == QEvent.KeyPress and event.modifiers() == Qt.NoModifier:
            if event.key() in (Qt.Key_Space, Qt.Key_Select):
                item = self.table.item(self.table.currentRow(), 0)
                if (self.table.isEnabled() and not self.table.isColumnHidden(0)
                        and item is not None and item.flags() & Qt.ItemIsUserCheckable):
                    item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)
                    return True
        return super().eventFilter(watched, event)


    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.FontChange and hasattr(self, "save_btn"):
            self.apply_theme()

    def refresh_results(self) -> None:
        """Request an off-thread snapshot; existing rows stay visible until it arrives."""
        self._search_timer.stop()
        if self._discovery_enabled:
            self._requested_collection = self.collection_filter.currentData()
            self._requested_offset = self._frequency_offset
            self._update_filter_summary()
            self._set_status("Refreshing catalog…")
            self.previous_page_btn.setEnabled(False)
            self.next_page_btn.setEnabled(False)
        if self._default_snapshot_service:
            arguments = dict(
                frequency_search=self.search_edit.text(), frequency_service=self.service_filter.currentData(),
                frequency_active=self.status_filter.currentData(), frequency_offset=self._frequency_offset,
            )
            if self._discovery_enabled:
                loader = partial(
                    load_frequency_discovery_snapshot, **arguments,
                    collection=self._requested_collection, states=self.state_filter.values(),
                    bands=self.band_filter.values(), modes=self.mode_filter.values(),
                    purpose=self.purpose_filter.currentData(), source=self.source_filter.currentData(),
                    include_national=self.include_national.isChecked(),
                )
            else:
                loader = partial(load_resource_catalog_snapshot, **arguments)
            self._snapshot_service.request(loader=loader)
        else:
            self._snapshot_service.request()
        self._snapshot_timer.start()

    def _search_catalog(self) -> None:
        self._frequency_offset = 0
        self.refresh_results()

    def _schedule_search(self) -> None:
        self._search_timer.start()
        self.previous_page_btn.setEnabled(False)
        self.next_page_btn.setEnabled(False)

    def _change_frequency_page(self, direction: int) -> None:
        offset = self._published_offset if self._discovery_enabled else self._frequency_offset
        self._frequency_offset = max(0, offset + direction * MAX_RESULTS)
        self.refresh_results()

    def _take_snapshot(self) -> None:
        completion = self._snapshot_service.take_latest()
        if completion is None:
            if not self._snapshot_service.has_pending():
                self._snapshot_timer.stop()
            return
        if self._search_timer.isActive():
            # The debounce owns the next query even if a previous query finishes
            # before the next worker generation has been requested.
            pass
        elif completion.snapshot is not None:
            self._snapshot = completion.snapshot
            if self._discovery_enabled:
                if self._published_collection != self._requested_collection:
                    self._show_regional_publishers = False
                    if self._requested_collection == "regional":
                        with QSignalBlocker(self._compact_nav):
                            self._compact_nav.setCurrentIndex(0)
                self._published_collection = self._requested_collection
                self._published_offset = self._requested_offset
                self._publish_discovery_filters()
                self._set_status("")
                self._publish_regional_references(completion.snapshot.publisher_references)
                self._update_discovery_panels()
            self._render_cached_results()
        elif completion.error is not None:
            message = "Catalog refresh unavailable"
            if self._snapshot is not None:
                message += " (showing previous results)"
            self._set_status(f"{message}. {completion.error}")
            if self._discovery_enabled and self._snapshot is not None:
                self._update_paging(len(self._snapshot.frequencies), self._snapshot.frequency_total)
        if not self._snapshot_service.has_pending():
            self._snapshot_timer.stop()

    def _render_cached_results(self, *_: object) -> None:
        snapshot = self._snapshot
        if snapshot is None:
            return
        if self._discovery_enabled:
            self._render_discovery_results(snapshot)
            return
        selected_key = self._selected.frequency_resource_key if self._selected else None
        rows = filter_frequencies(
            snapshot, search=self.search_edit.text(), service=self.service_filter.currentData(),
            active=self.status_filter.currentData(),
        )
        scroll = self.table.verticalScrollBar().value()
        self._populating_results = True
        try:
            self.table.setUpdatesEnabled(False)
            self.table.setRowCount(len(rows))
            for row_index, resource in enumerate(rows):
                details = snapshot.discovery_details.get(resource.frequency_resource_key)
                reference_only = bool(details and details.reference_only)
                export_item = QTableWidgetItem()
                export_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                export_item.setData(Qt.UserRole, resource.frequency_resource_key)
                if not reference_only:
                    export_item.setFlags(export_item.flags() | Qt.ItemIsUserCheckable)
                    export_item.setCheckState(
                        Qt.Checked if resource.frequency_resource_key in self._export_selected_keys else Qt.Unchecked
                    )
                else:
                    export_item.setToolTip("Save a station copy to select this frequency for export.")
                self.table.setItem(row_index, 0, export_item)
                values = (
                    resource.label,
                    resource.service,
                    frequency_where_text(resource),
                    source_label(snapshot, resource.source_key),
                    resource_status_text(resource),
                )
                for column, value in enumerate(values, start=1):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 1:
                        item.setData(Qt.UserRole, resource)
                    self.table.setItem(row_index, column, item)
            if rows:
                selected_index = next((index for index, row in enumerate(rows) if row.frequency_resource_key == selected_key), None)
                self.table.setCurrentCell(selected_index if selected_index is not None else 0, 1)
                if selected_index is not None:
                    self.table.verticalScrollBar().setValue(scroll)
        finally:
            self.table.setUpdatesEnabled(True)
            self._populating_results = False
        self._set_status(
            f"Showing {len(rows)} frequenc{'y' if len(rows) == 1 else 'ies'} · Page {self._frequency_offset // MAX_RESULTS + 1}"
            if rows else "No matching frequencies. Change the filters, import a file, or create a frequency.")
        self.previous_page_btn.setEnabled(self._frequency_offset > 0)
        self.next_page_btn.setEnabled(len(snapshot.frequencies) == MAX_RESULTS)
        self._update_export_selection_state()
        self._column_timer.start(0)
        if rows:
            self._selection_changed()
        else:
            self._display_resource(None)

    def _render_discovery_results(self, snapshot: ResourceCatalogSnapshot) -> None:
        records = []
        for resource in snapshot.frequencies:
            key = resource.frequency_resource_key
            details = snapshot.discovery_details.get(key)
            modes = " · ".join(filter(None, (resource.mode, details.application if details else "")))
            records.append(ResourceRecord(
                key, (resource.label, frequency_where_text(resource), modes or "—",
                      self._coverage_text(resource, details, compact=True)),
                payload=resource, checkable=not (details and details.reference_only),
            ))
        selected_key = self._selected.frequency_resource_key if self._selected else None
        retain_selection = any(record.key == selected_key for record in records)
        if not retain_selection:
            selected_key = records[0].key if records else None
        with QSignalBlocker(self.result_rows):
            self.result_rows.set_rows(records, current_key=selected_key, checked_keys=self._export_selected_keys)
        if not retain_selection:
            self.result_rows.verticalScrollBar().setValue(0)
        self._discovery_selection_changed(selected_key)
        total = snapshot.frequency_total
        shown = total if total is not None else len(records)
        if self._published_collection == "regional":
            self.result_count_label.setText(f"{shown} matching reference{'s' if shown != 1 else ''}")
        else:
            self.result_count_label.setText(
                f"{shown} matching frequenc{'y' if shown == 1 else 'ies'}" if shown
                else "No matching frequencies. Change filters, import a file, or create a frequency."
            )
        self.title_label.setText(self.collection_filter.itemText(self.collection_filter.findData(self._published_collection)))
        self._export_selection_action.setEnabled(self._published_collection != "regional")
        if not self._search_timer.isActive():
            self._update_paging(len(records), total)
        self._update_export_selection_state()
        self._column_timer.start(0)

    def _update_paging(self, loaded: int, total: int | None) -> None:
        page = self._published_offset // MAX_RESULTS + 1
        pages = max(1, (total + MAX_RESULTS - 1) // MAX_RESULTS) if total is not None else None
        self.page_label.setText(f"Page {page} of {pages}" if pages is not None else f"Page {page}")
        self.previous_page_btn.setEnabled(page > 1)
        self.next_page_btn.setEnabled(page < pages if pages is not None else loaded == MAX_RESULTS)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        if self._discovery_enabled:
            self.status_label.setVisible(bool(message))

    def _publish_discovery_filters(self) -> None:
        self.state_filter.set_choices(self._snapshot.discovery_states)
        sources = sorted(self._snapshot.sources.values(), key=lambda item: (item.label.casefold(), item.source_key))
        key = self.source_filter.currentData()
        label = self.source_filter.currentText()
        choices = [("All sources", "")] + [(source.label, source.source_key) for source in sources]
        if key and not any(choice_key == key for _, choice_key in choices):
            choices.append((label, key))
        current_choices = [(self.source_filter.itemText(i), self.source_filter.itemData(i))
                           for i in range(self.source_filter.count())]
        if choices != current_choices:
            with QSignalBlocker(self.source_filter):
                self.source_filter.clear()
                for name, source_key in choices:
                    self.source_filter.addItem(name, source_key)
                self.source_filter.setCurrentIndex(self.source_filter.findData(key or ""))
                self.source_filter.setToolTip(self.source_filter.currentText())
        self._update_filter_summary()

    def _coverage_text(self, resource: FrequencyResource, details: FrequencyReferenceDetails | None, *,
                       compact: bool = False) -> str:
        if details and details.collection == "regional" and resource.coverage:
            return resource.coverage
        if details and details.states:
            names = dict(self._snapshot.discovery_states)
            return ", ".join(names.get(code, code) for code in details.states)
        if details and details.country == "US" and (details.reference_only or resource.coverage == "US"):
            return "United States" if compact else "United States · National reference"
        return resource.coverage or resource.locality or "Unknown"

    def _selection_changed(self) -> None:
        if self._populating_results:
            return
        selected = self.table.selectedItems()
        if not selected:
            return
        resource_item = self.table.item(selected[0].row(), 1)
        resource = resource_item.data(Qt.UserRole) if resource_item is not None else None
        if isinstance(resource, FrequencyResource):
            self._display_resource(resource)

    def _discovery_selection_changed(self, key: str | None) -> None:
        record = self.result_rows.record(key)
        self._display_resource(record.payload if record else None)

    def _display_resource(self, resource: FrequencyResource | None) -> None:
        self._selected = resource
        if resource is None:
            self.detail_label.setText("No matching frequency resources. Create a station-owned resource when a new local reference is needed.")
            self.usage_label.setText("Used by: —")
            if self._discovery_enabled:
                self._update_inspector(None)
            self._set_action_state()
            return
        snapshot = self._snapshot
        if snapshot is None:
            return
        usage = snapshot.frequency_usage.get(resource.frequency_resource_key)
        details = snapshot.discovery_details.get(resource.frequency_resource_key)
        source = snapshot.sources.get(resource.source_key)
        fields = [
            f"{resource.label} · {resource.service} · {resource.resource_kind}",
            frequency_where_text(resource) if resource.resource_kind == "band_range" else frequency_programming_text(resource),
            f"Catalog source: {source_label(snapshot, resource.source_key)} · {resource_status_text(resource)}",
        ]
        if details:
            fields.extend(filter(None, (
                self._coverage_text(resource, details), details.meaning, details.notes,
                self._publisher_metadata(
                    details.publisher, details.checked, details.revision,
                    original=self._has_original_publisher(source, details),
                ),
                details.url,
            )))
        self.detail_label.setText("\n".join(fields))
        if usage is None:
            self.usage_label.setText("Used by: —")
        else:
            impacts = ", ".join(f"{name.replace('_', ' ')} {count}" for name, count in usage.by_kind.items()) or "none"
            self.usage_label.setText(f"Used by: {usage.total_references} ({impacts})")
        if self._discovery_enabled:
            self._update_inspector(resource, details)
        self._set_action_state()

    @staticmethod
    def _publisher_metadata(publisher: str, checked: str | None, revision: str | None, *, original: bool = False) -> str:
        source_label = "Original source" if original else "Source"
        revision_label = "Original publisher revision" if original else "Publisher revision"
        return "\n".join(filter(None, (
            publisher,
            f"{source_label} checked {checked}" if checked else f"{source_label} check date unknown",
            f"{revision_label} {revision or 'unknown'}",
        )))

    @staticmethod
    def _has_original_publisher(source: CatalogSource | None, details: FrequencyReferenceDetails) -> bool:
        return bool(source and source.source_kind == "station" and details.publisher and details.publisher != source.label)

    def _update_inspector(self, resource: FrequencyResource | None,
                          details: FrequencyReferenceDetails | None = None) -> None:
        self.inspector_title.setText(resource.label if resource else "Selected details")
        self.inspector_title.setToolTip(resource.label if resource else "")
        self.inspector_frequency.setText(frequency_where_text(resource) if resource else "")
        self.inspector_usage.setText(self.usage_label.text() if resource else "")
        if resource is None:
            self.inspector_context.setText("Select a frequency to review its source and use.")
            self.inspector_provenance.clear()
            self.inspector_notes.clear()
            self.publisher_btn.hide()
            self.save_reference_btn.hide()
        else:
            source = self._snapshot.sources.get(resource.source_key)
            kind = resource.resource_kind.replace("_", " ").capitalize()
            service = "Amateur" if resource.service == "AMATEUR" else resource.service
            top = " · ".join(filter(None, (service, resource.mode, kind, details.application if details else "")))
            context = [top, self._coverage_text(resource, details)]
            if details:
                context.append(" · ".join(filter(None, (details.purpose, details.meaning))))
                if details.collection == "groups":
                    context.append("Known HF Group")
            self.inspector_context.setText("\n".join(filter(None, context)))
            provenance = [
                f"{source_label(self._snapshot, resource.source_key)} · {resource_status_text(resource)}",
            ]
            url = self._selected_publisher_url()
            if details and (details.publisher or details.checked or details.revision or not url.isEmpty()):
                publisher = details.publisher if not source or details.publisher != source.label else ""
                provenance.append(self._publisher_metadata(
                    publisher, details.checked, details.revision,
                    original=self._has_original_publisher(source, details),
                ))
            elif source and not url.isEmpty():
                provenance.append(self._publisher_metadata("", source.last_verified_utc, source.effective_date))
            self.inspector_provenance.setText("\n".join(provenance))
            if details and details.reference_only:
                self.inspector_provenance.setText(self.inspector_provenance.text() + "\nPublished guidance · Current activity unverified")
            self.inspector_notes.setText((details.notes if details else "") or resource.notes or "")
            self.publisher_btn.setVisible(not url.isEmpty())
            self.save_reference_btn.setVisible(
                not self._is_published_range()
                and bool((details and details.reference_only) or (source and source.read_only)),
            )
        for label in (self.inspector_frequency, self.inspector_provenance, self.inspector_notes, self.inspector_usage):
            label.setVisible(bool(label.text()))

    @staticmethod
    def _publisher_url(value: str | None) -> QUrl:
        safe_url = safe_publisher_url(value)
        url = QUrl(safe_url, QUrl.StrictMode)
        return url if url.isValid() else QUrl()

    def _selected_publisher_url(self) -> QUrl:
        if not self._snapshot or not self._selected:
            return QUrl()
        details = self._selected_reference_details()
        source = self._snapshot.sources.get(self._selected.source_key)
        return self._publisher_url(details.url if details and details.url else source.source_uri if source else None)

    def _open_selected_publisher(self) -> None:
        self._open_publisher(self._selected_publisher_url())

    def _open_publisher(self, url: QUrl) -> None:
        if not url.isEmpty() and not QDesktopServices.openUrl(url):
            self._set_status("Could not open the publisher in your browser.")

    def _publish_regional_references(self, references: tuple[PublisherReference, ...]) -> None:
        has_area_filter = bool(self.state_filter.values())
        has_frequencies = self._snapshot is not None and bool(self._snapshot.frequencies)
        publication = (has_area_filter, has_frequencies, references)
        if self._published_collection != "regional" or publication == self._shown_publisher_references:
            return
        self._shown_publisher_references = publication
        self._discovery_headings = [label for label in self._discovery_headings if label.parentWidget() is not self._regional_panel.widget()]
        self._discovery_muted = [label for label in self._discovery_muted if label.parentWidget() is not self._regional_panel.widget()]
        layout = self._regional_layout
        scroll = self._regional_panel.verticalScrollBar().value()
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        if not has_frequencies:
            layout.addWidget(self._discovery_label("No regional frequencies match these filters.", heading=True))
        if not references:
            layout.addWidget(self._discovery_label("No matching regional publisher references", heading=True))
            layout.addWidget(self._discovery_label(
                "Change your area or clear the filters. National calling and mode references are also available."
            ))
            national = QPushButton("Browse national references", self)
            national.clicked.connect(self._browse_national_references)
            layout.addWidget(national, 0, Qt.AlignLeft)
        elif has_area_filter and not any(reference.kind == "band_plan" and reference.states for reference in references):
            layout.addWidget(self._discovery_label("No reviewed state band-plan table matches the selected area.", heading=True))
        kinds = {
            "band_plan": ("Publisher band plan", "Open publisher band plan"),
            "publisher_band_plan": ("Publisher band plan", "Open publisher band plan"),
            "coordinator": ("Frequency coordinator", "Open coordinator contact"),
            "coordinator_contact": ("Frequency coordinator", "Open coordinator contact"),
            "discovery": ("Directory lead · frequency details unverified", "Open directory lead"),
            "lead": ("Directory lead · frequency details unverified", "Open directory lead"),
            "net_directory": ("Published net directory", "Open net directory"),
            "gateway_directory": ("Gateway directory", "Open gateway directory"),
        }
        ordered_references = sorted(references, key=lambda reference: (not reference.states, reference.kind != "band_plan")) if has_area_filter else references
        for reference in ordered_references:
            kind, action = kinds.get(reference.kind, ("Publisher reference", "Open publisher"))
            layout.addWidget(self._discovery_label(reference.label, heading=True))
            layout.addWidget(self._discovery_label(f"{kind} · {reference.coverage or 'Coverage unknown'}"))
            if reference.notes:
                layout.addWidget(self._discovery_label(reference.notes))
            layout.addWidget(self._discovery_label(
                self._publisher_metadata("", reference.checked, reference.revision), muted=True
            ))
            url = self._publisher_url(reference.url)
            if not url.isEmpty():
                button = QPushButton(action, self)
                button.setAccessibleName(f"{action} for {reference.label}")
                button.clicked.connect(partial(self._open_publisher, url))
                layout.addWidget(button, 0, Qt.AlignLeft)
            line = QFrame(self)
            line.setFrameShape(QFrame.HLine)
            layout.addWidget(line)
        layout.addStretch(1)
        self._regional_panel.verticalScrollBar().setValue(scroll)
        self.apply_theme()

    def _browse_national_references(self) -> None:
        prior = self.collection_filter.blockSignals(True)
        try:
            self.collection_filter.setCurrentIndex(self.collection_filter.findData("calling"))
        finally:
            self.collection_filter.blockSignals(prior)
        self._clear_discovery_filters()

    def import_radio_files(self) -> None:
        from freqinout.gui.radio_import_dialog import RadioImportDialog
        dialog = RadioImportDialog(self.store, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._search_catalog()

    def _export_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_results or item.column() != 0 or not item.flags() & Qt.ItemIsUserCheckable:
            return
        key = str(item.data(Qt.UserRole) or "").strip()
        if not key:
            return
        self._set_export_selected(key, item.checkState() == Qt.Checked)

    def _set_export_selected(self, key: str, checked: bool) -> None:
        if checked:
            self._export_selected_keys.add(key)
        else:
            self._export_selected_keys.discard(key)
        self._update_export_selection_state()

    def _update_export_selection_state(self) -> None:
        count = len(self._export_selected_keys)
        self.export_selection_label.setText(
            "No frequencies selected for export."
            if count == 0
            else f"{count} frequenc{'y' if count == 1 else 'ies'} selected for export."
        )
        self.review_export_btn.setEnabled(count > 0)
        self.clear_export_selection_btn.setEnabled(count > 0)
        if self._discovery_enabled:
            self._review_export_action.setEnabled(count > 0)
            self._export_summary.setVisible(self._export_column_visible or count > 0)

    def clear_export_selection(self) -> None:
        if not self._export_selected_keys:
            return
        self._export_selected_keys.clear()
        if self._discovery_enabled:
            self.result_rows.set_checked_keys(())
        else:
            self._populating_results = True
            try:
                for row in range(self.table.rowCount()):
                    item = self.table.item(row, 0)
                    if item is not None and item.flags() & Qt.ItemIsUserCheckable:
                        item.setCheckState(Qt.Unchecked)
            finally:
                self._populating_results = False
        self._update_export_selection_state()

    def request_export_review(self) -> None:
        if self._export_selected_keys:
            self.review_export_requested.emit(tuple(sorted(self._export_selected_keys)))

    def _set_action_state(self) -> None:
        has_selection = self._selected is not None
        self.details_btn.setEnabled(has_selection)
        can_clone = has_selection and not self._is_published_range()
        self.clone_btn.setEnabled(can_clone)
        self.clone_btn._menu_action.setEnabled(can_clone)
        can_manage = has_selection and not self._is_reference_only()
        for button in (self.edit_btn, self.retire_btn, self.delete_btn):
            button.setEnabled(can_manage)
            button._menu_action.setEnabled(can_manage)
        if self._discovery_enabled:
            self._programming_details_action.setEnabled(has_selection)
            self._programming_details_action.setText(
                "View reference details…" if self._is_published_range() else "View programming details…"
            )
            self._compact_nav.setTabEnabled(1, has_selection)
            self._update_discovery_panels()

    def _selected_reference_details(self) -> FrequencyReferenceDetails | None:
        if self._snapshot is None or self._selected is None:
            return None
        return self._snapshot.discovery_details.get(self._selected.frequency_resource_key)

    def _is_reference_only(self) -> bool:
        details = self._selected_reference_details()
        return bool(details and details.reference_only)

    def _is_published_range(self) -> bool:
        return bool(self._selected and self._selected.resource_kind == "band_range" and self._is_reference_only())

    def show_details(self) -> None:
        if self._selected:
            available = self.screen().availableGeometry()
            metrics = self.fontMetrics()
            self.details_dialog.resize(min(metrics.horizontalAdvance("M" * 54), int(available.width() * .9)),
                                       min(metrics.lineSpacing() * 18, int(available.height() * .85)))
            self.details_dialog.show()
            self.details_dialog.raise_()

    def _show_editor(self, title: str) -> None:
        self.editor_status_label.clear()
        self.editor_status_label.hide()
        self.editor_dialog.setWindowTitle(title)
        self.editor_frame.setVisible(True)
        screen = self.screen()
        available = screen.availableGeometry() if screen else None
        width = max(self.editor_dialog.sizeHint().width(), 480)
        self.editor_dialog.resize(min(width, available.width()) if available else width,
                                  min(600, int(available.height() * 0.85)) if available else 600)
        self.editor_dialog.show()
        self.editor_dialog.raise_()
        self.label_edit.setFocus()
        self.label_edit.setCursorPosition(0)
        self.notes_edit.setCursorPosition(0)

    def begin_new(self) -> None:
        self._editing_key = None
        self._fill_editor(None)
        self.key_edit.setText(new_frequency_resource_key())
        self._show_editor("New frequency")

    def begin_edit(self) -> None:
        if not self._selected or self._is_reference_only():
            return
        self._editing_key = self._selected.frequency_resource_key
        self._fill_editor(self._selected)
        self._show_editor("Edit frequency")

    def begin_clone(self) -> None:
        if not self._selected or self._is_published_range():
            return
        self._editing_key = None
        self._fill_editor(self._selected)
        self.key_edit.setText(new_frequency_resource_key())
        self._populate_source_combo()
        self._show_editor("Save as my frequency" if self._is_reference_only() else "Clone frequency")
        self.editor_status_label.setText("Review the details and save to create a station-owned frequency.")
        self.editor_status_label.show()

    def _fill_editor(self, resource: FrequencyResource | None) -> None:
        self._editor_original = resource
        self.key_edit.setReadOnly(False)
        if resource is None:
            for field in (self.key_edit, self.label_edit, self.center_hz_edit, self.lower_hz_edit, self.upper_hz_edit, self.receive_hz_edit, self.transmit_hz_edit, self.band_edit, self.channel_edit, self.mode_edit, self.notes_edit):
                field.clear()
            self._populate_source_combo()
            self.kind_edit.setCurrentText("simplex")
            self.editor_service.setCurrentText("AMATEUR")
            return
        self.key_edit.setText(resource.frequency_resource_key)
        self.key_edit.setReadOnly(self._editing_key is not None)
        self._populate_source_combo(resource.source_key)
        self.label_edit.setText(resource.label)
        self.kind_edit.setCurrentText(resource.resource_kind)
        self.editor_service.setCurrentText(resource.service)
        self.center_hz_edit.setText(str(resource.center_hz or ""))
        self.lower_hz_edit.setText(str(resource.lower_hz or ""))
        self.upper_hz_edit.setText(str(resource.upper_hz or ""))
        self.receive_hz_edit.setText(str(resource.receive_hz or ""))
        self.transmit_hz_edit.setText(str(resource.transmit_hz or ""))
        self.band_edit.setText(resource.band or "")
        self.channel_edit.setText(resource.channel or "")
        self.mode_edit.setText(resource.mode or "")
        self.notes_edit.setText(resource.notes or "")

    def _populate_source_combo(self, selected_key: str | None = None) -> None:
        """Populate the editor from the current snapshot; opening an editor never reads SQLite."""
        key = str(selected_key or STATION_MANUAL_SOURCE_KEY).strip()
        sources = () if self._snapshot is None else tuple(
            source for source in self._snapshot.sources.values()
            if source.source_kind == "station" and not source.read_only
        )
        choices = [(source.label, source.source_key) for source in sources]
        if selected_key and key not in {choice_key for _label, choice_key in choices}:
            choices.append((source_label(self._snapshot, key) if self._snapshot else "Catalog source unavailable", key))
        if key == STATION_MANUAL_SOURCE_KEY and key not in {choice_key for _label, choice_key in choices}:
            choices.append(("Station Resources", key))
        prior = self.source_edit.blockSignals(True)
        try:
            self.source_edit.clear()
            for label, source_key in sorted(choices, key=lambda choice: (choice[0].casefold(), choice[1])):
                self.source_edit.addItem(label, source_key)
            self.source_edit.setCurrentIndex(self.source_edit.findData(key))
        finally:
            self.source_edit.blockSignals(prior)

    def _editor_resource(self) -> FrequencyResource:
        existing = self._editor_original if self._editing_key else None
        original = self._editor_original
        receive = hz_from_text(self.receive_hz_edit.text()) or hz_from_text(self.center_hz_edit.text())
        transmit = hz_from_text(self.transmit_hz_edit.text())
        return FrequencyResource(
            frequency_resource_key=self.key_edit.text(), source_key=str(self.source_edit.currentData() or ""), resource_kind=self.kind_edit.currentText(),
            service=self.editor_service.currentText(), label=self.label_edit.text(), center_hz=hz_from_text(self.center_hz_edit.text()),
            lower_hz=hz_from_text(self.lower_hz_edit.text()), upper_hz=hz_from_text(self.upper_hz_edit.text()),
            receive_hz=hz_from_text(self.receive_hz_edit.text()), transmit_hz=hz_from_text(self.transmit_hz_edit.text()),
            band=self.band_edit.text().strip() or None, channel=self.channel_edit.text().strip() or None,
            mode=self.mode_edit.text().strip() or None, notes=self.notes_edit.text().strip() or None,
            offset_hz=abs(transmit - receive) if transmit is not None and receive is not None and transmit != receive else None,
            bandwidth_hz=original.bandwidth_hz if original else None,
            jurisdiction=original.jurisdiction if original else None,
            tone=original.tone if original else None,
            locality=original.locality if original else None,
            grid=original.grid if original else None,
            coverage=original.coverage if original else None,
            provenance=original.provenance if original else None,
            active=existing.active if existing else True, retired=existing.retired if existing else False,
            replacement_frequency_resource_key=existing.replacement_frequency_resource_key if existing else None,
        )

    def save_editor(self) -> None:
        try:
            if self.source_edit.currentData() == STATION_MANUAL_SOURCE_KEY:
                self.store.ensure_station_source()
            resource = self._editor_resource()
            saved = self.store.update_frequency(resource) if self._editing_key else self.store.create_frequency(resource)
        except (CatalogValidationError, ReadOnlyResourceError, ValueError) as exc:
            self.editor_status_label.setText(f"Cannot save frequency resource: {exc}")
            self.editor_status_label.show()
            self._set_status(f"Cannot save frequency resource: {exc}")
            return
        self.editor_frame.setVisible(False)
        self.editor_dialog.hide()
        self._selected = saved
        self._set_status("Frequency resource saved.")
        self.refresh_results()

    def cancel_editor(self) -> None:
        self.editor_frame.setVisible(False)
        self.editor_dialog.hide()
        self._editing_key = None

    def retire_selected(self) -> None:
        if not self._selected or self._is_reference_only():
            return
        try:
            retired = self.store.retire_frequency(self._selected.frequency_resource_key)
        except (CatalogValidationError, ReadOnlyResourceError) as exc:
            self._set_status(f"Cannot retire frequency resource: {exc}")
            return
        self._set_status(f"Retired {retired.label}; existing references remain intact.")
        self.refresh_results()

    def delete_selected(self) -> None:
        if not self._selected or self._is_reference_only():
            return
        usage = self.store.frequency_usage(self._selected.frequency_resource_key)
        if usage.is_referenced:
            self._set_status(f"Cannot delete: used by {usage.total_references} record(s). Retire it instead.")
            return
        answer = QMessageBox.question(self, "Delete frequency resource", f"Delete '{self._selected.label}'? This cannot be undone.")
        if answer != QMessageBox.Yes:
            return
        try:
            self.store.delete_frequency_if_unreferenced(self._selected.frequency_resource_key)
        except (ReferencedResourceError, ReadOnlyResourceError) as exc:
            self._set_status(f"Cannot delete frequency resource: {exc}")
            return
        self._selected = None
        self._set_status("Frequency resource deleted.")
        self.refresh_results()


__all__ = ["FrequencyCatalogView", "hz_from_text", "new_frequency_resource_key"]
