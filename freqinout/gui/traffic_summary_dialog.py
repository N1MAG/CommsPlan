"""Offline review dialog for station traffic summaries.

The dialog deliberately treats the traffic-summary core as an immutable,
worker-owned boundary.  The GUI receives a snapshot and a rendered narrative;
it never opens the database, reads a report file, or renders a snapshot on the
GUI thread.
"""

from __future__ import annotations

from copy import deepcopy
import datetime as _dt
import importlib
import hashlib
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from PySide6.QtCore import QCoreApplication, QDateTime, QEvent, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QToolButton,
)

from freqinout.gui.dropdown_checklist import DropdownChecklist
from freqinout.gui.worker_completions import (retain_widget_until_destroyed, submit_gui_work, cancel_gui_completions)
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.core.traffic_airtime import estimate_airtime_seconds

from freqinout.gui.theme import (
    active_app_theme,
    apply_text_size_accessibility_guards,
    button_height_for_font,
    button_style,
    control_height_for_font,
    fit_child_combo_boxes,
    fit_text_action_button,
    item_view_height_for_rows,
    multiline_height_for_font,
    horizontal_layout_breakpoint,
    label_style,
)


_UTC = _dt.timezone.utc
_MAX_RECORDS = 50_000
_EVIDENCE_PAGE_SIZE = 200
def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_UTC).replace(microsecond=0)


def _normal_values(value: str) -> tuple[str, ...]:
    """Normalize the small explicit group/source entry fields."""

    result: list[str] = []
    seen: set[str] = set()
    for piece in str(value or "").replace(";", ",").split(","):
        item = " ".join(piece.strip().split())
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            result.append(item)
    return tuple(result)


def _qdatetime_to_utc(value: QDateTime) -> _dt.datetime:
    try:
        py_value = value.toUTC().toPython()
    except Exception:
        py_value = None
    if isinstance(py_value, _dt.datetime):
        if py_value.tzinfo is None:
            return py_value.replace(tzinfo=_UTC)
        return py_value.astimezone(_UTC).replace(microsecond=0)
    text = value.toUTC().toString("yyyy-MM-dd HH:mm:ss")
    try:
        return _dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_UTC)
    except ValueError:
        return _now_utc()


def _as_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=_UTC)
        return value.astimezone(_UTC).strftime("%Y-%m-%d %H:%MZ")
    return str(value)


def _timestamp_text(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return _dt.datetime.fromtimestamp(float(value), _UTC).strftime("%Y-%m-%d %H:%MZ")
        except (OverflowError, OSError, ValueError):
            pass
    return _as_text(value)


def _api(module_name: str):
    return importlib.import_module(module_name)


def _summary_api() -> Any:
    return _api("freqinout.core.traffic_summary")


def _store_api() -> Any:
    return _api("freqinout.core.traffic_summary_store")


def _verify_product(db_path, snapshot):
    if int(getattr(snapshot,'schema_version',1) or 1)==7:
        from freqinout.core.traffic_summary_products_v1 import verify_product_current
        verify_product_current(db_path,snapshot)


@dataclass
class _JobHandle:
    job_id: int
    generation: int
    cancel: threading.Event
    kind: str
    requested_scope: object | None = None


class TrafficSummaryDialog(QDialog):
    """Generate, review, save and stage one frozen traffic-summary snapshot."""

    stageRequested = Signal(object, str)

    _COL_INCLUDE = 0
    _COL_ID = 1
    _COL_SOURCE = 2
    _COL_FROM = 3
    _COL_GROUP = 4
    _COL_STATE = 5
    _COL_GRID = 6
    _COL_RECEIVED = 7
    _COL_SEVERITY = 8
    _COL_ORIGIN = 9
    _COL_EXCERPT = 10

    def __init__(
        self,
        db_path: str,
        report_root: Path,
        parent: QWidget | None = None,
        *,
        station_callsign: str = "",
        reference_root: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        retain_widget_until_destroyed(self)
        self.db_path = str(db_path)
        self.report_root = Path(report_root)
        self.reference_root = Path(reference_root) if reference_root is not None else None
        self._configured_callsign = self._normalize_callsign(station_callsign)
        self._collection = None
        self._collection_notes = ""
        self._extended_acceptance = ""
        self._snapshot: object | None = None
        self._excluded_ids: set[str] = set()
        self._draft_texts: dict[str, str] = {"rf": "", "detailed": "", "legacy": ""}
        self._review_baselines: dict[str, str] = {}
        self.editorial_review_hash = ''
        self._draft_dirty: dict[str, bool] = {"rf": False, "detailed": False, "legacy": False}
        self._active_report_kind = "rf"
        self._target_minutes = 1.5
        self._snapshot_target_minutes = 1.5
        self._coverage_mode = "complete"
        self._snapshot_coverage_mode = "complete"
        self._snapshot_operator_notes = ''
        self._snapshot_rf_style = 'standard'
        self._upgrade_in_progress = False
        self._render_failed = False
        self._narrative_dirty = False
        self._applying_narrative = False
        self._generation = 0
        self._render_generation = 0
        self._closing = False
        self._close_requested = False
        self._scope_dirty = False
        self.legacy_context_review_hash = ""
        self._suppress_scope_invalidation = False
        self._jobs: list[_JobHandle] = []
        self._job_sequence = 0
        self._work_executor = DaemonSerialExecutor(thread_name_prefix='summary-work')
        self._catalog_executor = DaemonSerialExecutor(thread_name_prefix='summary-catalog')
        self._row_checks: dict[str, QTableWidgetItem] = {}
        self._previous_excluded: set[str] = set()
        self._evidence_entries: tuple[object, ...] = ()
        self._evidence_page = 0
        self._filter_catalog = {"groups": (), "sources": ()}
        self._filter_values: dict[str, tuple[str, ...] | None] = {"groups": None, "sources": None}
        self._catalog_generation = 0
        self._catalog_loading = False
        self._last_saved_path: object | None = None
        self._count_snapshot: object | None = None
        self._count_total = 0
        self._count_raw: object = 0
        self._count_core_exclusions = 0
        self._estimate_timer = QTimer(self)
        self._estimate_timer.setSingleShot(True)
        self._estimate_timer.setInterval(150)
        self._estimate_timer.timeout.connect(self._update_narrative_bytes)

        self.setWindowTitle("Station Traffic Summary — offline review")
        self.setModal(False)
        self.resize(1040, 760)
        self._build_ui()
        self._apply_theme()
        self._set_default_window()
        self._set_busy(False)
        QTimer.singleShot(0, self._load_filter_options)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._cancel_background_jobs)

    @property
    def snapshot(self) -> object | None:
        """Current immutable core snapshot, for the parent staging workflow."""

        return self._snapshot

    @property
    def excluded_ids(self) -> tuple[str, ...]:
        """Stable excluded-ID view used by save/stage hosts."""

        return tuple(sorted(self._excluded_ids))

    @property
    def report_kind(self) -> str:
        if hasattr(self, "report_kind_combo"):
            return str(self.report_kind_combo.currentData() or self._active_report_kind)
        return self._active_report_kind

    @property
    def companion_text(self) -> str:
        kind = self.report_kind
        return self._draft_texts.get("rf" if kind == "detailed" else "detailed", "")

    @property
    def target_minutes(self) -> float:
        return self._snapshot_target_minutes if self._snapshot is not None else self._target_minutes

    @property
    def rf_style(self) -> str:
        return self._snapshot_rf_style

    @property
    def coverage_mode(self) -> str:
        return self._snapshot_coverage_mode

    @property
    def operator_notes(self) -> str:
        return self._snapshot_operator_notes

    @property
    def continuations(self) -> tuple[str, ...]:
        return tuple(self.narrative_edit.toPlainText() if self.report_kind == k else self._draft_texts[k] for k in sorted((k for k in self._draft_texts if k.startswith('continuation:')), key=lambda k:int(k.split(':')[1])))

    @property
    def rf_text(self) -> str:
        return self.narrative_edit.toPlainText() if self.report_kind == 'rf' else self._draft_texts.get('rf','')

    def _any_draft_dirty(self) -> bool:
        active = self.report_kind
        return self._narrative_dirty or any(
            dirty for kind, dirty in self._draft_dirty.items() if kind != active
        )

    @staticmethod
    def _normalize_callsign(value: object) -> str:
        return str(value or "").strip().upper()

    @classmethod
    def _callsign_error(cls, value: object) -> str | None:
        callsign = cls._normalize_callsign(value)
        if not callsign:
            return None
        if not re.fullmatch(r"(?=[A-Z0-9/]*[A-Z])(?=[A-Z0-9/]*[0-9])[A-Z0-9/]{3,32}", callsign):
            return "Enter a valid station callsign with letters and a number; portable prefixes/suffixes may use /."
        return None

    @classmethod
    def _has_actual_callsign(cls, value: object) -> bool:
        callsign = cls._normalize_callsign(value)
        return bool(callsign and cls._callsign_error(callsign) is None)

    # ----- UI ---------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        self._page = QWidget(self)
        page_layout = QVBoxLayout(self._page)

        heading = QHBoxLayout()
        self.title_label = QLabel("Station Traffic Summary")
        self.title_label.setObjectName("trafficSummaryTitle")
        self.title_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        heading.addWidget(self.title_label)
        heading.addStretch(1)
        self.status_label = QLabel("Ready to generate an offline review.")
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumWidth(0)
        self.status_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        heading.addWidget(self.status_label, stretch=1)
        page_layout.addLayout(heading)

        scope_box = QGroupBox("Scope")
        scope_box.setCheckable(True)
        scope_box.setChecked(True)
        self.scope_box = scope_box
        scope_outer = QVBoxLayout(scope_box)
        self._scope_content = QWidget()
        scope_layout = QGridLayout(self._scope_content)
        scope_outer.addWidget(self._scope_content)
        scope_box.toggled.connect(self._scope_content.setVisible)
        self.basis_combo = QComboBox()
        self.basis_combo.addItem('Receipt-period summary', 'receipt')
        self.basis_combo.addItem('Current incident brief', 'current')
        self.basis_combo.addItem('Changes since accepted brief', 'changes')
        for label,key in [('Shift brief','shift'),('Topic brief','topic'),('Incident update','incident'),('Research packet','research')]:
            self.basis_combo.addItem(label,'product:'+key)
        from freqinout.core.message_intelligence import TOPIC_TAXONOMY
        self.product_topic=QComboBox();self.product_topic.addItem('Select a topic','')
        for topic in TOPIC_TAXONOMY:self.product_topic.addItem(topic,topic)
        self.product_incident=QComboBox();self.product_incident.addItem('Select a reviewed incident','')
        self._product_label=QLabel('Product scope')
        self._product_hint=QLabel('Products include public-handling material only; analyst judgments remain labeled.')
        self._product_hint.setWordWrap(True)
        for widget in (self._product_label,self.product_topic,self.product_incident,self._product_hint):widget.hide()
        self._basis_label = QLabel('Report basis')
        self.preset_combo = QComboBox()
        self.preset_combo.addItem("Last 24 hours", "24h")
        self.preset_combo.addItem("Last 7 days", "7d")
        self.preset_combo.addItem("Custom UTC window", "custom")
        self.preset_combo.addItem("Latest stored data (worker)", "latest")
        self.context_combo = QComboBox()
        self.context_combo.addItem("Normal reports", "normal")
        self.context_combo.addItem("Exercise reports", "exercise")
        self.context_combo.addItem("All contexts — review only", "all")
        self.context_combo.setAccessibleName("Traffic context")
        self._context_label = QLabel("Traffic context")
        self.start_edit = QDateTimeEdit()
        self.end_edit = QDateTimeEdit()
        for editor in (self.start_edit, self.end_edit):
            editor.setCalendarPopup(True)
            editor.setDisplayFormat("yyyy-MM-dd HH:mm:ss 'UTC'")
            editor.setTimeSpec(Qt.UTC)
        self.group_filter = DropdownChecklist("")
        self.source_filter = DropdownChecklist("")
        self.group_filter.setAccessibleName("Groups filter")
        self.source_filter.setAccessibleName("Source families filter")
        self._filter_summary = QLabel()
        self._filter_summary.setWordWrap(True)
        self._catalog_status = QLabel("Loading filter choices…")
        self._catalog_status.setWordWrap(True)
        scope_box.toggled.connect(lambda expanded: self._catalog_status.setVisible(expanded and self._catalog_loading))
        self.callsign_edit = QLineEdit(self._configured_callsign)
        self.callsign_edit.setPlaceholderText("Station callsign (optional for draft)")
        self._period_label = QLabel("Period")
        self._start_label = QLabel("Start")
        self._end_label = QLabel("End")
        self._groups_label = QLabel("Groups")
        self._sources_label = QLabel("Source families")
        self._station_label = QLabel("Station")
        self._filters_row = QWidget()
        self._filters_layout = QBoxLayout(QBoxLayout.LeftToRight, self._filters_row)
        self._filters_layout.setContentsMargins(0, 0, 0, 0)
        for label, control in ((self._groups_label, self.group_filter), (self._sources_label, self.source_filter)):
            field = QWidget()
            field_layout = QVBoxLayout(field)
            field_layout.setContentsMargins(0, 0, 0, 0)
            field_layout.addWidget(label)
            field_layout.addWidget(control)
            self._filters_layout.addWidget(field, 1)
        self._scope_layout = scope_layout
        self._scope_compact: bool | None = None
        self._layout_scope_controls(compact=False)
        page_layout.addWidget(scope_box)
        page_layout.addWidget(self._filter_summary)
        page_layout.addWidget(self._catalog_status)
        self._refresh_filter_display()

        self.coverage_label = QLabel(
            "Stored time may be authored/event time or file mtime, not actual receipt. "
            "Review source paths and reported locations before distribution."
        )
        self.coverage_label.setWordWrap(True)
        page_layout.addWidget(self.coverage_label)

        self.counts_label = QLabel("Traffic entries: —   Stored entries: —   Excluded: —")
        self.counts_label.setWordWrap(True)
        page_layout.addWidget(self.counts_label)

        self.evidence_box = QWidget()
        evidence_box = self.evidence_box
        evidence_layout = QVBoxLayout(evidence_box)
        evidence_layout.setContentsMargins(0, 0, 0, 0)
        self.evidence_toggle = QToolButton()
        self.evidence_toggle.setCheckable(True)
        self.evidence_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.evidence_toggle.setAccessibleName("Review source reports")
        self.evidence_toggle.setToolTip("Show received reports and choose which reports to include in both outputs.")
        evidence_layout.addWidget(self.evidence_toggle, 0, Qt.AlignLeft)
        self.evidence_table = QTableWidget(0, 11)
        self.evidence_table.setHorizontalHeaderLabels(
            [
                "Include", "Report ID", "Source", "From", "Group", "State", "Grid",
                "Received UTC", "Severity", "Sender origin / event places", "Evidence",
            ]
        )
        self.evidence_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.evidence_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.evidence_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.evidence_table.setAlternatingRowColors(True)
        self.evidence_table.setWordWrap(False)
        self.evidence_table.verticalHeader().setVisible(False)
        header = self.evidence_table.horizontalHeader()
        for column in range(self._COL_ID, self._COL_EXCERPT):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self._COL_EXCERPT, QHeaderView.Stretch)
        self._evidence_content = QWidget()
        evidence_content_layout = QVBoxLayout(self._evidence_content)
        evidence_content_layout.setContentsMargins(0, 0, 0, 0)
        self.evidence_help = evidence_help = QLabel("Clear Include to exclude a source report from both outputs. Changing inclusion regenerates both drafts.")
        evidence_help.setWordWrap(True)
        evidence_content_layout.addWidget(evidence_help)
        evidence_content_layout.addWidget(self.evidence_table)
        evidence_nav = QHBoxLayout()
        self.evidence_previous_button = QPushButton("Previous")
        self.evidence_next_button = QPushButton("Next")
        self.evidence_page_label = QLabel("No evidence rows")
        evidence_nav.addWidget(self.evidence_previous_button)
        evidence_nav.addWidget(self.evidence_page_label)
        evidence_nav.addWidget(self.evidence_next_button)
        evidence_nav.addStretch(1)
        evidence_content_layout.addLayout(evidence_nav)
        evidence_layout.addWidget(self._evidence_content)
        self.evidence_toggle.toggled.connect(self._set_evidence_visibility)
        self._set_evidence_visibility(False)
        page_layout.addWidget(evidence_box)

        preview_box = QGroupBox("Report — review and edit the narrative")
        preview_layout = QVBoxLayout(preview_box)
        self._selector_layout = selector_layout = QGridLayout()
        self._selector_compact = None
        self._report_label = QLabel('Report')
        self._length_label = QLabel('RF length')
        selector_layout.addWidget(self._report_label,0,0)
        self.report_kind_combo = QComboBox()
        self.report_kind_combo.addItem("RF Brief", "rf")
        self.report_kind_combo.addItem("Detailed Report", "detailed")
        self.report_kind_combo.setToolTip("Switch cached report drafts without regenerating or reading files.")
        selector_layout.addWidget(self.report_kind_combo,0,1)
        selector_layout.addWidget(self._length_label,0,2)
        self.target_minutes_combo = QComboBox()
        for minutes, label in ((1.5, "Quick — 90 seconds"), (3, "3 minutes"), (5, "5 minutes"), (10, "10 minutes")):
            self.target_minutes_combo.addItem(label, minutes)
        self.target_minutes_combo.setCurrentIndex(0)
        self.target_minutes_combo.setToolTip('Change the RF length and select Generate reports to apply it. Airtime is guidance, not a guarantee.')
        selector_layout.addWidget(self.target_minutes_combo,0,3)
        self.coverage_caption = QLabel("Coverage")
        selector_layout.addWidget(self.coverage_caption,1,0)
        self.coverage_mode_combo = QComboBox()
        self.coverage_mode_combo.addItem("Complete — extend as needed", "complete")
        self.coverage_mode_combo.addItem("Overview with continuations", "overview")
        selector_layout.addWidget(self.coverage_mode_combo,1,1,1,2)
        self.informative_hint = QLabel('Source detail retained')
        self.informative_hint.setWordWrap(True)
        selector_layout.addWidget(self.informative_hint,1,2)
        self.rf_style_caption = QLabel('Report style')
        selector_layout.addWidget(self.rf_style_caption, 1, 0)
        self.rf_style_combo = QComboBox()
        self.rf_style_combo.setAccessibleName('RF report style')
        self.rf_style_combo.setToolTip('Applies when you Generate reports. Concise keeps substantive findings and source attribution, with counts and full evidence in Detailed. Standard remains the default for new reports.')
        self.rf_style_combo.addItem('Standard', 'standard')
        self.rf_style_combo.addItem('Concise — event-focused', 'concise-v2')
        selector_layout.addWidget(self.rf_style_combo, 1, 1)
        self.coverage_caption.hide()
        self.coverage_mode_combo.hide()
        self.informative_hint.hide()
        self.copy_export_button = QToolButton()
        self.copy_export_button.setText("Copy / export")
        self.copy_export_button.setToolTip("Copy or export the selected report draft.")
        self.copy_export_button.setPopupMode(QToolButton.InstantPopup)
        self.copy_export_menu = QMenu(self.copy_export_button)
        self.copy_action = QAction("Copy report", self.copy_export_menu)
        self.export_action = QAction("Export report…", self.copy_export_menu)
        self.copy_export_menu.addAction(self.copy_action)
        self.copy_export_menu.addAction(self.export_action)
        self.accept_baseline_action = QAction('Accept as baseline…', self.copy_export_menu)
        self.accept_baseline_action.setVisible(False)
        self.copy_export_menu.addAction(self.accept_baseline_action)
        self.copy_export_button.setMenu(self.copy_export_menu)
        selector_layout.addWidget(self.copy_export_button,1,3)
        preview_layout.addLayout(selector_layout)
        self.report_legend = QLabel("Events, impacts and uncertainty first; counts follow. Label operator notes.")
        self.report_legend.setWordWrap(True)
        preview_layout.addWidget(self.report_legend)
        self.narrative_edit = QPlainTextEdit()
        self.narrative_edit.setPlaceholderText("The generated offline narrative will appear here for operator review.")
        self.narrative_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.narrative_bytes_label = QLabel("Narrative size: 0 bytes")
        self.narrative_bytes_label.setWordWrap(True)
        preview_layout.addWidget(self.narrative_bytes_label)
        self.narrative_bytes_label.hide()
        self.delivery_estimate_label = QLabel("MFSK32 body-only planning estimate: 20s")
        self.delivery_estimate_label.setWordWrap(True)
        preview_layout.addWidget(self.delivery_estimate_label)
        self.length_guidance = QWidget()
        length_layout = QVBoxLayout(self.length_guidance)
        self.length_warning = QLabel(); self.length_warning.setWordWrap(True)
        length_layout.addWidget(self.length_warning)
        length_actions = QHBoxLayout()
        self.refine_day = QPushButton('Use latest 24 hours')
        self.refine_topic = QPushButton('Choose one topic')
        self.refine_collection = QPushButton('Return to collection')
        self.refine_day.clicked.connect(self._refine_latest_day)
        self.refine_topic.clicked.connect(self._refine_topic_scope)
        self.refine_collection.clicked.connect(self.close)
        for button in (self.refine_day, self.refine_topic, self.refine_collection):
            button.setMinimumHeight(button_height_for_font(button)); length_actions.addWidget(button)
        length_layout.addLayout(length_actions)
        preview_layout.addWidget(self.length_guidance)
        self.length_guidance.hide()
        preview_layout.addWidget(self.narrative_edit)
        page_layout.addWidget(preview_box, stretch=1)

        self._footer_layout = QGridLayout()
        self.generate_button = QPushButton("Generate reports")
        self.save_button = QPushButton("Save drafts")
        self.load_button = QPushButton("Load saved draft…")
        self.upgrade_button = QPushButton("Upgrade as new revision")
        self.upgrade_button.setVisible(False)
        self.stage_button = QPushButton("Review in Compose…")
        self.close_button = QPushButton("Close")
        self._footer_compact = None
        self._layout_footer_controls(compact=False)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setWidget(self._page)
        self._scroll.viewport().installEventFilter(self)
        outer.addWidget(self._scroll, stretch=1)
        outer.addLayout(self._footer_layout)

        self.preset_combo.currentIndexChanged.connect(self._preset_changed)
        self.preset_combo.currentIndexChanged.connect(self._scope_edited)
        self.context_combo.currentIndexChanged.connect(self._scope_edited)
        self.basis_combo.currentIndexChanged.connect(self._basis_changed)
        self.product_topic.currentIndexChanged.connect(self._scope_edited)
        self.product_incident.currentIndexChanged.connect(self._scope_edited)
        self.start_edit.dateTimeChanged.connect(self._scope_edited)
        self.end_edit.dateTimeChanged.connect(self._scope_edited)
        self.group_filter.selectionChanged.connect(lambda: self._filter_changed("groups"))
        self.source_filter.selectionChanged.connect(lambda: self._filter_changed("sources"))
        self.callsign_edit.textChanged.connect(self._callsign_edited)
        self.report_kind_combo.currentIndexChanged.connect(self._report_kind_changed)
        self.target_minutes_combo.currentIndexChanged.connect(self._target_minutes_changed)
        self.coverage_mode_combo.currentIndexChanged.connect(self._coverage_mode_changed)
        self.rf_style_combo.currentIndexChanged.connect(self._rf_style_changed)
        self.upgrade_button.clicked.connect(self.upgrade_snapshot)
        self.evidence_table.itemChanged.connect(self._evidence_item_changed)
        self.evidence_previous_button.clicked.connect(self._previous_evidence_page)
        self.evidence_next_button.clicked.connect(self._next_evidence_page)
        self.generate_button.clicked.connect(self.generate)
        self.save_button.clicked.connect(self.save_draft)
        self.load_button.clicked.connect(self.load_draft)
        self.copy_action.triggered.connect(self.copy_report)
        self.export_action.triggered.connect(self.export_report)
        self.accept_baseline_action.triggered.connect(self.accept_baseline)
        self.copy_action.setEnabled(False)
        self.export_action.setEnabled(False)
        self.stage_button.clicked.connect(self._stage)
        self.close_button.clicked.connect(self.close)
        self.narrative_edit.textChanged.connect(self._narrative_changed)

    def _set_status(self, text: str) -> None:
        lowered = text.lower()
        if "failed" in lowered or "blocked" in lowered:
            self._status_role = "danger"
        elif any(value in lowered for value in ("changed", "generate again", "unavailable")):
            self._status_role = "warning"
        elif any(value in lowered for value in ("saved:", "exported:", "copied ")):
            self._status_role = "success"
        else:
            self._status_role = "info"
        self.status_label.setText(text)
        self.status_label.setStyleSheet(label_style(self._status_role, active_app_theme()))

    def _apply_theme(self) -> None:
        theme = active_app_theme()
        self.title_label.setStyleSheet(label_style("text", theme, weight=700))
        self.status_label.setStyleSheet(label_style(getattr(self, "_status_role", "info"), theme))
        self.coverage_label.setStyleSheet(label_style("muted", theme))
        self.counts_label.setStyleSheet(label_style("text", theme, weight=600))
        self.generate_button.setStyleSheet(button_style("primary", theme))
        self.stage_button.setStyleSheet(button_style("eligible_success", theme))
        self.save_button.setStyleSheet(button_style("secondary", theme))
        self.load_button.setStyleSheet(button_style("secondary", theme))
        self.copy_export_button.setStyleSheet(button_style("secondary", theme))
        self.evidence_toggle.setStyleSheet(button_style("secondary", theme))
        self.close_button.setStyleSheet(button_style("muted", theme))
        for button in (
            self.generate_button,
            self.save_button,
            self.load_button,
            self.stage_button,
            self.close_button,
            self.copy_export_button,
            self.evidence_toggle,
        ):
            button.setMinimumHeight(button_height_for_font(button))
        for editor in (
            self.preset_combo,
            self.context_combo,
            self.report_kind_combo,
            self.target_minutes_combo,
            self.rf_style_combo,
            self.coverage_mode_combo,
            self.start_edit,
            self.end_edit,
            self.group_filter,
            self.source_filter,
            self.callsign_edit,
        ):
            editor.setMinimumHeight(control_height_for_font(editor))
        for button in (self.evidence_toggle, self.copy_export_button, self.group_filter, self.source_filter):
            button.setStyleSheet(button_style("secondary", theme))
            fit_text_action_button(button)
        fit_child_combo_boxes(self)
        row_height = control_height_for_font(self.evidence_table)
        self.evidence_table.verticalHeader().setDefaultSectionSize(row_height)
        header_height = control_height_for_font(self.evidence_table.horizontalHeader())
        self.evidence_table.horizontalHeader().setMinimumHeight(header_height)
        self.evidence_table.setMinimumHeight(item_view_height_for_rows(self.evidence_table, visible_rows=4))
        self.evidence_table.setMaximumHeight(item_view_height_for_rows(self.evidence_table, visible_rows=10))
        self.narrative_edit.setMinimumHeight(multiline_height_for_font(self.narrative_edit, visible_lines=10))
        for button in (self.evidence_previous_button, self.evidence_next_button):
            button.setMinimumHeight(button_height_for_font(button))
        apply_text_size_accessibility_guards(self)
        self._apply_responsive_layout()

    def apply_theme(self) -> None:
        """Republish shared theme geometry for hosts that change settings."""

        self._apply_theme()

    def _apply_responsive_layout(self) -> None:
        available_width = self._scroll.viewport().width() if hasattr(self, "_scroll") else self.width()
        # Grid columns are shared by every scope row.  A label on a later
        # row can be wider than the corresponding period-row widget (notably
        # Product scope on Cocoa), increasing the minimum width of the grid.
        columns = ((self._period_label, self._station_label, self._basis_label, self._product_label),
                   (self.preset_combo,), (self._start_label,),
                   (self.start_edit, self._context_label), (self._end_label,), (self.end_edit,))
        scope_width = sum(max(max(widget.minimumWidth(), widget.minimumSizeHint().width())
                              for widget in column) for column in columns)
        spacing = self._scope_layout.horizontalSpacing()
        if spacing < 0:
            # Native styles may compute pair-specific spacing instead of
            # exposing a fixed grid value; DefaultType is conservative.
            spacing = self.style().layoutSpacing(QSizePolicy.DefaultType, QSizePolicy.DefaultType, Qt.Horizontal)
        scope_width += max(0, spacing) * (len(columns) - 1)
        # Include both containers' live layout margins and one font-derived
        # reserve so an almost-fitting row stacks before it widens the page.
        for layout in (self._page.layout(), self._scope_layout):
            margins = layout.contentsMargins()
            scope_width += margins.left() + margins.right()
        scope_width += control_height_for_font(self.preset_combo)
        self._layout_scope_controls(compact=available_width > 0 and available_width < scope_width)
        selector_columns = ((self._report_label, self.rf_style_caption, self.coverage_caption),
                            (self.report_kind_combo, self.rf_style_combo, self.coverage_mode_combo),
                            (self._length_label, self.informative_hint),
                            (self.target_minutes_combo, self.copy_export_button))
        selector_width = sum(max((max(w.minimumWidth(), w.minimumSizeHint().width())
                                  for w in column if not w.isHidden()), default=0)
                             for column in selector_columns)
        selector_width += max(0, spacing) * 3 + control_height_for_font(self.target_minutes_combo)
        for layout in (self._page.layout(), self._selector_layout):
            margins = layout.contentsMargins()
            selector_width += margins.left() + margins.right()
        self._layout_selector_controls(compact=available_width > 0 and available_width < selector_width)
        buttons=(self.generate_button,self.save_button,self.load_button,self.upgrade_button,self.stage_button,self.close_button)
        needed=sum(max(button.minimumWidth(),button.minimumSizeHint().width()) for button in buttons if not button.isHidden())
        needed += max(0,self._footer_layout.horizontalSpacing()) * len(buttons) + 40
        self._layout_footer_controls(compact=self.width() > 0 and self.width() < needed)

    def _layout_selector_controls(self, *, compact: bool) -> None:
        if self._selector_compact == compact:
            return
        self._selector_compact = compact
        layout = self._selector_layout
        widgets = (self._report_label, self.report_kind_combo, self._length_label,
                   self.target_minutes_combo, self.rf_style_caption, self.rf_style_combo,
                   self.coverage_caption, self.coverage_mode_combo, self.informative_hint,
                   self.copy_export_button)
        for widget in widgets:
            layout.removeWidget(widget)
        for column in range(4):
            layout.setColumnStretch(column, 0)
        if compact:
            for row, (label, control) in enumerate(((self._report_label, self.report_kind_combo),
                    (self._length_label, self.target_minutes_combo),
                    (self.rf_style_caption, self.rf_style_combo))):
                layout.addWidget(label, row, 0); layout.addWidget(control, row, 1)
            layout.addWidget(self.coverage_caption, 2, 0)
            layout.addWidget(self.coverage_mode_combo, 2, 1)
            layout.addWidget(self.informative_hint, 3, 0)
            layout.addWidget(self.copy_export_button, 3, 1)
            layout.setColumnStretch(1, 1)
        else:
            for widget, row, column, span in ((self._report_label,0,0,1), (self.report_kind_combo,0,1,1),
                    (self._length_label,0,2,1), (self.target_minutes_combo,0,3,1),
                    (self.rf_style_caption,1,0,1), (self.rf_style_combo,1,1,1),
                    (self.coverage_caption,1,0,1), (self.coverage_mode_combo,1,1,2),
                    (self.informative_hint,1,2,1), (self.copy_export_button,1,3,1)):
                layout.addWidget(widget, row, column, 1, span)
            layout.setColumnStretch(1, 1); layout.setColumnStretch(3, 1)

    def _layout_footer_controls(self, *, compact: bool) -> None:
        if self._footer_compact == compact:
            return
        self._footer_compact = compact
        buttons=(self.generate_button,self.save_button,self.load_button,self.upgrade_button,self.stage_button,self.close_button)
        for index,button in enumerate(buttons):
            self._footer_layout.addWidget(button, index//3 if compact else 0, index%3 if compact else index)

    def _layout_scope_controls(self, *, compact: bool) -> None:
        if not hasattr(self, "_scope_layout") or compact == self._scope_compact:
            return
        layout = self._scope_layout
        self._scope_compact = compact
        for column in range(6):
            layout.setColumnStretch(column, 0)
        if compact:
            rows = (
                (self._period_label, self.preset_combo),
                (self._start_label, self.start_edit),
                (self._end_label, self.end_edit),
                (self._station_label, self.callsign_edit),
                (self._context_label, self.context_combo),
            )
            for row, (label, control) in enumerate(rows):
                layout.addWidget(label, row, 0)
                layout.addWidget(control, row, 1, 1, 5)
            layout.addWidget(self._basis_label, 5, 0)
            layout.addWidget(self.basis_combo, 5, 1, 1, 5)
            layout.addWidget(self._product_label, 6, 0)
            layout.addWidget(self.product_topic, 6, 1, 1, 5)
            layout.addWidget(self.product_incident, 6, 1, 1, 5)
            layout.addWidget(self._product_hint, 7, 0, 1, 6)
            layout.addWidget(self._filters_row, 8, 0, 1, 6)
            self._filters_layout.setDirection(QBoxLayout.TopToBottom)
            layout.setColumnStretch(1, 1)
        else:
            layout.addWidget(self._period_label, 0, 0)
            layout.addWidget(self.preset_combo, 0, 1)
            layout.addWidget(self._start_label, 0, 2)
            layout.addWidget(self.start_edit, 0, 3)
            layout.addWidget(self._end_label, 0, 4)
            layout.addWidget(self.end_edit, 0, 5)
            layout.addWidget(self._filters_row, 1, 0, 1, 6)
            self._filters_layout.setDirection(QBoxLayout.LeftToRight)
            layout.addWidget(self._station_label, 2, 0)
            layout.addWidget(self.callsign_edit, 2, 1, 1, 2)
            layout.addWidget(self._basis_label, 3, 0)
            layout.addWidget(self.basis_combo, 3, 1, 1, 5)
            layout.addWidget(self._product_label, 4, 0)
            layout.addWidget(self.product_topic, 4, 1, 1, 5)
            layout.addWidget(self.product_incident, 4, 1, 1, 5)
            layout.addWidget(self._product_hint, 5, 0, 1, 6)
            layout.addWidget(self._context_label, 2, 3)
            layout.addWidget(self.context_combo, 2, 4, 1, 2)
            for column in (1, 3, 5):
                layout.setColumnStretch(column, 1)

    def _basis_changed(self, _index=0):
        basis=str(self.basis_combo.currentData() or 'receipt')
        self._show_product_controls(basis)
        if basis=='product:incident':self._load_incident_catalog()
        self._scope_edited()

    def _show_product_controls(self,basis):
        self._product_label.setVisible(basis in ('product:topic','product:incident'))
        self.product_topic.setVisible(basis=='product:topic')
        self.product_incident.setVisible(basis=='product:incident')
        self._product_hint.setVisible(basis.startswith('product:'))

    def _load_incident_catalog(self):
        db_path=self.db_path
        def operation(cancelled):
            from freqinout.core.intelligence_incident_store import read_incident_review
            return read_incident_review(db_path).get('rows',()) if not cancelled() else ()
        self._start_job('incident_catalog',operation)

    def _set_evidence_visibility(self, visible: bool) -> None:
        self.evidence_toggle.setText("Hide source reports" if visible else "Review source reports")
        self.evidence_toggle.setArrowType(Qt.DownArrow if visible else Qt.RightArrow)
        self.evidence_toggle.setAccessibleDescription("Expanded" if visible else "Collapsed")
        if hasattr(self, "_evidence_content"):
            self._evidence_content.setVisible(bool(visible))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def eventFilter(self, watched, event) -> bool:
        if hasattr(self, "_scroll") and watched is self._scroll.viewport() and event.type() == QEvent.Resize:
            self._apply_responsive_layout()
        return super().eventFilter(watched, event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if getattr(self, '_closing', False):
            return
        if event.type() in (QEvent.FontChange, QEvent.PaletteChange):
            self._apply_theme()

    # ----- scope and workers -----------------------------------------

    def _set_default_window(self) -> None:
        end = _now_utc()
        self.end_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(end.timestamp()), Qt.UTC))
        self.start_edit.setDateTime(
            QDateTime.fromSecsSinceEpoch(
                int((end - _dt.timedelta(hours=24)).timestamp()), Qt.UTC
            )
        )

    def _scope_edited(self, *_args: object) -> None:
        if self._closing:
            return
        if not self._suppress_scope_invalidation:
            self.legacy_context_review_hash = ""
        if self._suppress_scope_invalidation or self._snapshot is None:
            return
        self._scope_dirty = True
        self.stage_button.setEnabled(False)
        self._set_status("Scope changed; generate again before staging this report.")

    def _report_kind_changed(self, _index: int) -> None:
        if self._closing:
            return
        selected = str(self.report_kind_combo.currentData() or "rf")
        previous = self._active_report_kind
        if selected == previous:
            return
        self._draft_texts[previous] = self.narrative_edit.toPlainText()
        self._draft_dirty[previous] = self._narrative_dirty
        self._active_report_kind = selected
        self._set_narrative(self._draft_texts.get(selected, ""))
        self._narrative_dirty = self._draft_dirty.get(selected, False)
        self._update_narrative_bytes()
        self._set_status(f"Showing {self._report_kind_label(selected)} draft.")

    def _target_minutes_changed(self, _index: int) -> None:
        try:
            target = self.target_minutes_combo.currentData() or 3
            if target not in (1.5,3,5,10):
                raise ValueError('Invalid length')
        except (TypeError, ValueError):
            target = 3
        if target == self._target_minutes:
            return
        self._target_minutes = target
        if self._snapshot is not None:
            self._scope_dirty = True
            self.stage_button.setEnabled(False)
            self._set_status("Report length changed; generate again before staging.")
        self._update_narrative_bytes()

    def _coverage_mode_changed(self, _index: int) -> None:
        mode = str(self.coverage_mode_combo.currentData() or 'complete')
        if mode == self._coverage_mode:
            return
        self._coverage_mode = mode
        if self._snapshot is not None:
            self._scope_dirty = True
            self.stage_button.setEnabled(False)
            self._set_status('Coverage changed; generate again before staging.')

    def _rf_style_changed(self, _index: int) -> None:
        if self._snapshot is not None:
            self._scope_dirty = True
            self.stage_button.setEnabled(False)
            self._set_status('Report style changed; generate again before staging. The current draft is preserved.')

    @staticmethod
    def _report_kind_label(kind: str) -> str:
        if kind.startswith('continuation:'):
            return 'Continuation ' + kind.split(':',1)[1]
        return {"rf": "RF Brief", "detailed": "Detailed Report", "legacy": "Legacy report"}.get(kind, kind)

    @staticmethod
    def _set_editor_window(
        start: _dt.datetime,
        end: _dt.datetime,
        start_edit: QDateTimeEdit,
        end_edit: QDateTimeEdit,
    ) -> None:
        start_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(start.timestamp()), Qt.UTC))
        end_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(end.timestamp()), Qt.UTC))

    def _preset_changed(self, _index: int) -> None:
        kind = str(self.preset_combo.currentData() or "24h")
        self.start_edit.setEnabled(kind != "latest")
        self.end_edit.setEnabled(kind != "latest")
        if kind in {"24h", "7d"}:
            end = _now_utc()
            amount = _dt.timedelta(hours=24 if kind == "24h" else 24 * 7)
            self._set_editor_window(end - amount, end, self.start_edit, self.end_edit)
        if kind == "latest":
            self._set_status("Latest stored bounds will be resolved by the generation worker.")

    def _scope_inputs(
        self,
    ) -> tuple[str, _dt.datetime, _dt.datetime, tuple[str, ...], tuple[str, ...], str, str]:
        kind = str(self.preset_combo.currentData() or "24h")
        start = _qdatetime_to_utc(self.start_edit.dateTime())
        end = _qdatetime_to_utc(self.end_edit.dateTime())
        return (
            kind,
            start,
            end,
            self._filter_values["groups"] or (),
            self._filter_values["sources"] or (),
            self._normalize_callsign(self.callsign_edit.text()),
            str(self.context_combo.currentData() or "normal"),
        )

    def _load_filter_options(self) -> None:
        if self._closing or self._close_requested or self._catalog_loading:
            return
        self._catalog_loading = True
        self._catalog_generation += 1
        db_path = self.db_path
        def operation(cancelled):
            reader = getattr(_summary_api(), "summary_filter_options", None)
            return reader(db_path, cancelled=cancelled) if reader is not None else ((), ())
        self._start_job("filter_options", operation, catalog_generation=self._catalog_generation)

    @staticmethod
    def _canonical_filter(key: str, values) -> tuple[str, ...]:
        return tuple(sorted({str(value).strip().lstrip("@").upper() if key == "groups"
                             else str(value).strip().lower() for value in values if str(value).strip()}))

    def _restore_filter(self, key: str, values) -> None:
        canonical = self._canonical_filter(key, values)
        self._filter_values[key] = canonical or None

    def _apply_filter_choices(self) -> None:
        for key, control in (("groups", self.group_filter), ("sources", self.source_filter)):
            selected = self._filter_values[key]
            choices = sorted(set(self._filter_catalog[key]) | set(selected or ()))
            # Retain restored selections missing from this catalog, rather than
            # silently broadening a saved report's scope.
            control.blockSignals(True)
            control.set_options([(value, value) for value in choices],
                                selected_values=choices if selected is None else selected,
                                select_all_when_empty=False)
            control.blockSignals(False)
        self._refresh_filter_display()

    def _filter_changed(self, key: str) -> None:
        control = self.group_filter if key == "groups" else self.source_filter
        values = None if control.all_selected() else self._canonical_filter(key, control.selected_values())
        if values == self._filter_values[key]:
            return
        self._filter_values[key] = values
        self._refresh_filter_display()
        self._scope_edited()

    def _refresh_filter_display(self) -> None:
        summaries = []
        for key, label, control in (("groups", "Groups", self.group_filter),
                                    ("sources", "Source families", self.source_filter)):
            values = self._filter_values[key]
            if values is None:
                control.setText("All")
                control.setToolTip(f"All {label.lower()}, including unclassified traffic")
            else:
                summary = ", ".join(values) if values else "None — choose values or All"
                summaries.append(f"{label}: {summary}")
                control.setToolTip(summary)
            fit_text_action_button(control)
        self._filter_summary.setText("; ".join(summaries))
        self._filter_summary.setVisible(bool(summaries))

    def _callsign_edited(self, value: str) -> None:
        normalized = self._normalize_callsign(value)
        if value != normalized:
            self.callsign_edit.blockSignals(True)
            self.callsign_edit.setText(normalized)
            self.callsign_edit.blockSignals(False)
        self._scope_edited()

    def _start_job(
        self,
        kind: str,
        operation: Callable[[Callable[[], bool]], object],
        **metadata: object,
    ) -> _JobHandle:
        if kind not in {"filter_options", "incident_catalog"}:
            self._generation += 1
        generation = self._generation
        self._job_sequence += 1
        handle = _JobHandle(self._job_sequence, generation, threading.Event(), kind)
        for key, value in metadata.items():
            setattr(handle, key, value)
        self._jobs.append(handle)
        executor = self._catalog_executor if kind in {'filter_options','incident_catalog'} else self._work_executor
        # The operation receives only a Python cancellation predicate. Future
        # callbacks enqueue plain values; Qt lookup and delivery happen on GUI.
        submit_gui_work(self, executor, operation, (handle.cancel.is_set,), {}, kind, handle.job_id)
        return handle

    def _publish_completion(self, kind, job_id, result, error):
        handle = next((job for job in self._jobs if job.job_id == job_id), None)
        if handle is None:
            return
        try:
            self._job_done(handle, handle.generation, result, error)
        finally:
            if handle in self._jobs:
                self._jobs.remove(handle)

    def _job_done(self, handle: _JobHandle, generation: int, result: object, error: object) -> None:
        if self._closing or handle not in self._jobs:
            return
        if generation != self._generation and handle.kind in {"generate", "upgrade", "render", "load"}:
            return
        if handle.kind == 'upgrade':
            self._upgrade_in_progress = False
        if handle.kind == "filter_options":
            if getattr(handle, "catalog_generation", -1) != self._catalog_generation:
                return
            self._catalog_loading = False
            if error is not None:
                self._catalog_status.setText("Could not load filter choices. Existing selections and All traffic remain available.")
                self._catalog_status.setToolTip(str(error))
            else:
                groups, sources = result
                self._filter_catalog = {"groups": self._canonical_filter("groups", groups),
                                        "sources": self._canonical_filter("sources", sources)}
                self._apply_filter_choices()
                self._catalog_status.setVisible(False)
            return
        if handle.kind == 'incident_catalog':
            if error is not None:
                self._set_status(f'Incident catalog failed: {error}');return
            selected=str(self.product_incident.currentData() or '')
            self.product_incident.blockSignals(True);self.product_incident.clear();self.product_incident.addItem('Select a reviewed incident','')
            for row in result:
                self.product_incident.addItem(str(row.get('label','Incident')),str(row['incident_id']))
            index=self.product_incident.findData(selected)
            if selected and index<0:
                self.product_incident.addItem('Previously selected incident (unavailable)',selected);index=self.product_incident.count()-1
            self.product_incident.setCurrentIndex(max(index,0));self.product_incident.blockSignals(False)
            return
        if error is not None:
            if handle.kind == "render":
                self._render_failed = True
                self.stage_button.setEnabled(False)
            if isinstance(error, Exception):
                detail = str(error).strip() or error.__class__.__name__
                self._set_status(f"{handle.kind.title()} failed: {detail}")
            else:
                self._set_status(f"{handle.kind.title()} failed.")
            self._set_busy(False)
            return
        if handle.kind in {"generate", "upgrade"}:
            snapshot, narratives, excluded = result
            self._accept_snapshot(
                snapshot,
                narratives,
                reason="upgrade" if handle.kind == 'upgrade' else "generation",
                excluded_ids=excluded,
                requested_scope=getattr(handle, "requested_scope", None),
                requested_target_minutes=getattr(handle, "requested_target_minutes", None),
                requested_basis=getattr(handle, "requested_basis", None),
                requested_product=getattr(handle, "requested_product", None),
                bundle_coverage_mode=getattr(handle, "requested_coverage_mode", None),
                bundle_operator_notes=getattr(handle, 'requested_operator_notes', ''),
                bundle_rf_style=getattr(handle, 'requested_rf_style', 'standard'),
            )
            self._set_busy(False)
        elif handle.kind == "render":
            self._accept_render(result)
            self._set_busy(False)
        elif handle.kind == "save":
            self._last_saved_path = result
            saved_snapshot = getattr(handle, "saved_snapshot", None)
            saved_excluded = tuple(getattr(handle, "saved_excluded", ()))
            saved_target = getattr(handle, "saved_target_minutes", None)
            saved_texts = dict(getattr(handle, "saved_texts", {}) or {})
            if result is not None and (
                self._snapshot is saved_snapshot
                and tuple(sorted(self._excluded_ids)) == saved_excluded
                and self._snapshot_target_minutes == saved_target
            ):
                for report_kind, saved_text in saved_texts.items():
                    if self._draft_texts.get(report_kind, "") == saved_text:
                        self._draft_dirty[report_kind] = False
                        if report_kind == self.report_kind:
                            self._narrative_dirty = False
            self._set_status(f"Draft saved: {_as_text(result)}")
            self._set_busy(False)
        elif handle.kind == "baseline":
            self._set_status("Incident brief accepted as baseline.")
            self._set_busy(False)
        elif handle.kind == "copy":
            if (self._snapshot is getattr(handle,'copy_snapshot',None) and self.report_kind == getattr(handle,'copy_kind',None)
                    and self.narrative_edit.toPlainText() == getattr(handle,'copy_text',None)):
                QGuiApplication.clipboard().setText(result)
                self._set_status(f"Copied {self._report_kind_label(self.report_kind)} to the clipboard.")
            else:self._set_status('Copy cancelled: the selected draft changed during verification.')
            self._set_busy(False)
        elif handle.kind == "export":
            self._set_status(f"Report exported: {_as_text(result)}")
            self._set_busy(False)
        elif handle.kind == "load":
            snapshot, narratives, excluded, target_minutes, active_kind, coverage_mode = result[:6]
            baselines = result[6] if len(result) > 6 else None
            operator_notes = result[7] if len(result) > 7 else ''
            rf_style = result[8] if len(result) > 8 else 'standard'
            self._accept_snapshot(
                snapshot,
                narratives,
                reason="load",
                excluded_ids=excluded,
                bundle_target_minutes=target_minutes,
                bundle_active_kind=active_kind,
                bundle_coverage_mode=coverage_mode,
                review_baselines=baselines,
                bundle_operator_notes=operator_notes,
                bundle_rf_style=rf_style,
            )
            self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        # Inclusion changes launch paired renders; prevent a second checkbox
        # click from creating an overlapping job before publication completes.
        self.rf_style_combo.setEnabled(not busy and (self._snapshot is None or int(getattr(self._snapshot, 'schema_version', 1) or 1) >= 5))
        self.evidence_toggle.setEnabled(not busy)
        self.evidence_table.setEnabled(not busy)
        page_count = max(1, (len(self._evidence_entries) + _EVIDENCE_PAGE_SIZE - 1) // _EVIDENCE_PAGE_SIZE)
        self.evidence_previous_button.setEnabled(not busy and self._evidence_page > 0)
        self.evidence_next_button.setEnabled(not busy and self._evidence_page + 1 < page_count)
        self.generate_button.setEnabled(not busy)
        self.load_button.setEnabled(not busy and self._collection is None)
        self.upgrade_button.setEnabled(not busy)
        self.scope_box.setEnabled(not (busy and self._upgrade_in_progress))
        self.target_minutes_combo.setEnabled(not busy)
        self.accept_baseline_action.setEnabled(not busy and self._snapshot is not None and not self._scope_dirty and not self._render_failed and self._snapshot_rf_style == 'standard' and self._snapshot_target_minutes == 1.5)
        self.accept_baseline_action.setToolTip('Use Standard style and the 90-second target to accept an incident comparison baseline.' if self._snapshot_rf_style != 'standard' or self._snapshot_target_minutes != 1.5 else '')
        if self._snapshot is not None:
            self.coverage_mode_combo.setEnabled(not (busy and self._upgrade_in_progress) and int(getattr(self._snapshot,'schema_version',1) or 1) == 4)
        self.save_button.setEnabled(
            not busy and self._snapshot is not None and not self._render_failed
        )
        can_transfer = not busy and self._snapshot is not None and not self._render_failed
        self.copy_export_button.setEnabled(can_transfer)
        self.copy_action.setEnabled(can_transfer)
        self.export_action.setEnabled(can_transfer)
        self.stage_button.setEnabled(
            not busy
            and self._snapshot is not None
            and not self._scope_dirty
            and not self._render_failed
            and getattr(getattr(self._snapshot, "scope", None), "traffic_mode", "normal") != "all"
        )
        self.narrative_edit.setReadOnly(bool(busy))
        if busy:
            self._set_status("Working offline…")

    # ----- generation, review, persistence --------------------------

    @staticmethod
    def _render_report(api: object, snapshot: object, kind: str, target_minutes: float, excluded: tuple[str, ...], coverage_mode: str = 'complete', operator_notes: str = '', rf_style: str = 'standard') -> str:
        if int(getattr(snapshot, 'schema_version', 1) or 1) >= 4:
            return str(api.render_summary(snapshot, report_kind=kind, target_minutes=target_minutes,
                                          excluded_ids=excluded, coverage_mode=coverage_mode, notes=operator_notes,
                                          **({'rf_style': rf_style} if rf_style != 'standard' else {})) or '')
        target_minutes = int(target_minutes) if target_minutes in (3,5,10) else 3
        try:
            return str(
                api.render_summary(
                    snapshot,
                    report_kind=kind,
                    target_minutes=target_minutes,
                    excluded_ids=excluded,
                )
                or ""
            )
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise
            return str(api.render_summary(snapshot, compact=kind == "rf", notes="", excluded_ids=excluded) or "")

    @classmethod
    def _render_reports(cls, api, snapshot, target_minutes, excluded, coverage_mode, operator_notes='', rf_style='standard'):
        if rf_style != 'standard' and int(getattr(snapshot, 'schema_version', 1) or 1) < 5:
            raise ValueError('Concise style requires a current report. Upgrade or generate a new report.')
        if int(getattr(snapshot, 'schema_version', 1) or 1) < 4:
            return {kind: cls._render_report(api,snapshot,kind,target_minutes,excluded) for kind in ('rf','detailed')}
        brief = importlib.import_module('freqinout.core.traffic_summary_brief').render_brief(
            snapshot, target_minutes=target_minutes, excluded_ids=excluded, coverage_mode=coverage_mode, notes=operator_notes,
            **({'rf_style':rf_style} if rf_style != 'standard' else {}))
        result = {'rf':str(brief.text), 'detailed':cls._render_report(api,snapshot,'detailed',target_minutes,excluded,coverage_mode,operator_notes,rf_style)}
        result.update({f'continuation:{i}':str(text) for i,text in enumerate(brief.continuations,1)})
        if sum(len(text.encode('utf-8')) for text in result.values()) > 4 * 1024 * 1024:
            raise getattr(api,'SummaryLimitError',ValueError)('Report pair and continuations exceed 4 MiB. Choose a shorter period or narrower filters; no partial report was generated.')
        return result

    def configure_collection(self, collection, notes=''):
        self._collection = deepcopy(collection)
        self._collection_notes = str(notes or '').strip()
        self.basis_combo.setCurrentIndex(self.basis_combo.findData('product:research'))
        self.preset_combo.setCurrentIndex(self.preset_combo.findData('custom'))
        stamps = [float(source.get('received_ts') or 0) for source in collection.get('sources', ())]
        if stamps and all(stamps):
            self.start_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(min(stamps)), Qt.UTC))
            self.end_edit.setDateTime(QDateTime.fromSecsSinceEpoch(int(max(stamps))+1, Qt.UTC))
        self.context_combo.setCurrentIndex(max(0, self.context_combo.findData(collection.get('traffic_mode', 'normal'))))
        for widget in (self.preset_combo, self.start_edit, self.end_edit, self.group_filter,
                       self.source_filter, self.context_combo, self.basis_combo, self.load_button):
            widget.setEnabled(False)
        self._set_status(f'Selected collection: {len(stamps)} received items. Generate, review and refine this source-backed draft.')

    def accept_prepared_report(self, prepared):
        """Install a worker-verified report without querying or regenerating it."""
        self.configure_collection(prepared['collection'], prepared['operator_notes'])
        narratives = {'rf': prepared['rf'], 'detailed': prepared['detailed']}
        narratives.update({f'continuation:{n}': text for n, text in enumerate(prepared['continuations'], 1)})
        baselines = {**narratives, 'rf': prepared['baseline_rf']}
        self._accept_snapshot(prepared['snapshot'], narratives, reason='load',
            bundle_target_minutes=prepared['target_minutes'], bundle_active_kind='rf',
            bundle_operator_notes=prepared['operator_notes'], bundle_rf_style=prepared['rf_style'],
            review_baselines=baselines)
        self.editorial_review_hash = prepared['editorial_review_hash']
        self._set_status('Final report ready. Detailed and continuations retain the generated source evidence; RF Brief contains your reviewed wording.')

    def _refine_topic_scope(self):
        self.scope_box.setChecked(True)
        self.basis_combo.setCurrentIndex(self.basis_combo.findData('product:topic'))
        self.product_topic.setFocus()
        self._scope_edited()
        self._set_status('Choose one existing topic, then Generate reports. Save and review each topic draft separately.')

    def _refine_latest_day(self):
        if self._snapshot is None or self._collection is not None:
            return
        stamps = [float(getattr(entry, 'received_ts', 0) or 0) for entry in self._snapshot.entries]
        if not any(stamps):
            self._set_status('No stored source dates are available; choose an explicit time window.')
            return
        end = int(max(stamps)) + 1
        self.preset_combo.setCurrentIndex(self.preset_combo.findData('custom'))
        self.start_edit.setDateTime(QDateTime.fromSecsSinceEpoch(end-86400, Qt.UTC))
        self.end_edit.setDateTime(QDateTime.fromSecsSinceEpoch(end, Qt.UTC))
        self.scope_box.setChecked(True)
        self._scope_edited()
        self._set_status('Window narrowed to the latest 24 hours represented by these sources. Generate a new report to apply it.')

    def _choose_length_action(self):
        box = QMessageBox(self); box.setWindowTitle('Report exceeds RF length target')
        box.setText('This RF draft is longer than its selected target. Refine the report or deliberately keep an extended draft.')
        topic = box.addButton('Choose one topic', QMessageBox.ActionRole)
        period = box.addButton('Return to collection' if self._collection is not None else 'Use latest 24 hours', QMessageBox.ActionRole)
        extended = box.addButton('Keep extended draft', QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel); box.setDefaultButton(topic); box.exec()
        return 'topic' if box.clickedButton() is topic else 'period' if box.clickedButton() is period else 'extended' if box.clickedButton() is extended else 'cancel'

    def _confirm_length_before_compose(self, text):
        if self.report_kind != 'rf' or int(getattr(self._snapshot, 'schema_version', 1)) < 4 or estimate_airtime_seconds(text) <= self.target_minutes * 60:
            return True
        fingerprint = hashlib.sha256((str(self.target_minutes) + text).encode()).hexdigest()
        if self._extended_acceptance == fingerprint:
            return True
        action = self._choose_length_action()
        if action == 'extended':
            self._extended_acceptance = fingerprint; return True
        if action == 'topic': self._refine_topic_scope()
        elif action == 'period':
            if self._collection is not None: self.close()
            else: self._refine_latest_day()
        return False

    def generate(self) -> None:
        if any(values == () for values in self._filter_values.values()):
            self._set_status("Generate blocked: choose at least one value in each filter, or choose All.")
            return
        kind, start, end, groups, sources, station_callsign, traffic_mode = self._scope_inputs()
        callsign_error = self._callsign_error(station_callsign)
        if callsign_error:
            self._set_status(f"Generate blocked: {callsign_error}")
            return
        prior_excluded = tuple(sorted(self._excluded_ids))
        db_path = self.db_path
        reference_root = self.reference_root
        basis = str(self.basis_combo.currentData() or 'receipt')
        topic=str(self.product_topic.currentData() or '') if basis=='product:topic' else ''
        incident_id=str(self.product_incident.currentData() or '') if basis=='product:incident' else ''
        if basis=='product:topic' and not topic:
            self._set_status('Generate blocked: select a topic.');return
        if basis=='product:incident' and not incident_id:
            self._set_status('Generate blocked: select a reviewed incident.');return
        target_minutes = self._target_minutes
        coverage_mode = 'complete'
        rf_style = str(self.rf_style_combo.currentData() or 'standard')
        collection = deepcopy(self._collection)
        collection_notes = self._collection_notes if collection is not None else ""
        requested_scope = (kind, start, end, groups, sources, station_callsign, traffic_mode)
        self.legacy_context_review_hash = ""
        self._set_busy(True)

        def operation(cancelled: Callable[[], bool]):
            api = _summary_api()
            scope = api.SummaryScope(
                start_ts=start.timestamp(),
                end_ts=end.timestamp(),
                groups=groups,
                sources=sources,
                radio_ids=(),
                states=(),
                max_records=_MAX_RECORDS,
            )
            if hasattr(scope, "traffic_mode"):
                scope = replace(scope, traffic_mode=traffic_mode)
            elif traffic_mode != "normal":
                raise ValueError("Traffic context selection is unavailable in this build.")
            if kind == "latest":
                resolver = (
                    getattr(api, "resolve_latest_scope", None)
                    or getattr(api, "latest_stored_scope", None)
                )
                if resolver is None:
                    raise ValueError(
                        "Latest stored data is not available in this build; "
                        "choose an explicit UTC window."
                    )
                scope = resolver(db_path, scope)
            if collection is not None:
                from freqinout.core.intelligence_collection import generate_collection_summary
                snapshot = generate_collection_summary(db_path, collection, station_callsign=station_callsign, topic=topic, cancelled=cancelled)
            elif basis.startswith('product:'):
                from freqinout.core.traffic_summary_products_v1 import generate_product_summary
                snapshot=generate_product_summary(db_path,scope,product=basis.partition(':')[2],topic=topic,incident_id=incident_id,station_callsign=station_callsign,cancelled=cancelled,reference_root=reference_root)
            elif basis != 'receipt':
                from freqinout.core.traffic_summary_incidents_v1 import generate_incident_summary
                snapshot = generate_incident_summary(db_path, scope, mode=basis, station_callsign=station_callsign, cancelled=cancelled)
            else:
                try:
                    snapshot = api.generate_summary(
                        db_path,
                        scope,
                        cancelled=cancelled,
                        station_callsign=station_callsign,
                        reference_root=reference_root,
                    )
                except TypeError as exc:
                    # Keep this checkout runnable until the schema-2 core lands;
                    # never hide a TypeError raised by the actual query body.
                    if "unexpected keyword argument" not in str(exc):
                        raise
                    snapshot = api.generate_summary(db_path, scope, cancelled=cancelled)
            if cancelled():
                return snapshot, {}, ()
            valid_ids = {str(entry.message_id) for entry in snapshot.entries}
            effective_excluded = () if basis != 'receipt' else tuple(sorted(set(prior_excluded) & valid_ids))
            narratives = self._render_reports(api, snapshot, target_minutes, effective_excluded, coverage_mode, collection_notes, rf_style)
            return snapshot, narratives, effective_excluded

        self._start_job(
            "generate",
            operation,
            requested_scope=requested_scope,
            requested_basis=basis,
            requested_product=(topic,incident_id),
            requested_target_minutes=target_minutes,
            requested_coverage_mode=coverage_mode,
            requested_operator_notes=collection_notes,
            requested_rf_style=rf_style,
        )

    def upgrade_snapshot(self) -> None:
        if self._snapshot is None or int(getattr(self._snapshot,'schema_version',1) or 1) >= 5:
            return
        if self._scope_dirty:
            self._set_status('Scope or report options changed; generate a new report to use those settings.')
            return
        original = self._snapshot
        operator_notes = self._snapshot_operator_notes
        upgrade_callsign=self._normalize_callsign(self.callsign_edit.text())
        excluded = tuple(sorted(self._excluded_ids))
        self._upgrade_in_progress = True
        self._set_busy(True)
        def operation(cancelled):
            if cancelled():
                return original, {}, excluded
            api = _summary_api()
            snapshot = (api.upgrade_reporting_snapshot(original,station_callsign=upgrade_callsign)
                        if int(getattr(original,"schema_version",1) or 1)==1 else api.upgrade_reporting_snapshot(original))
            return snapshot, self._render_reports(api,snapshot,1.5,excluded,'complete',operator_notes), excluded
        self._start_job('upgrade',operation,requested_target_minutes=1.5,requested_coverage_mode='complete',requested_operator_notes=operator_notes)

    def _accept_snapshot(
        self,
        snapshot: object,
        narrative: str,
        *,
        reason: str,
        excluded_ids: Iterable[object] = (),
        requested_scope: object | None = None,
        requested_target_minutes: int | None = None,
        requested_basis: str | None = None,
        requested_product: tuple[str,str] | None = None,
        bundle_target_minutes: int | None = None,
        bundle_active_kind: str | None = None,
        bundle_coverage_mode: str | None = None,
        review_baselines: dict[str, str] | None = None,
        bundle_operator_notes: str = '',
        bundle_rf_style: str = 'standard',
    ) -> bool:
        if self._any_draft_dirty() and self._snapshot is not None:
            answer = QMessageBox.question(
                self,
                "Replace edited narrative?",
                "The generated narrative has operator edits. Replace those edits with the new snapshot rendering?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self._set_status("New snapshot ready; edited narrative was preserved.")
                return False
        self.legacy_context_review_hash = ""
        self.editorial_review_hash = ''
        valid_ids = {str(entry.message_id) for entry in (getattr(snapshot, "entries", ()) or ())}
        self._snapshot = snapshot
        self._snapshot_operator_notes = str(bundle_operator_notes or '')
        self._render_failed = False
        self._excluded_ids = {str(item) for item in excluded_ids if str(item) in valid_ids}
        self._set_dual_report_choices_enabled(
            not (reason == "load" and bundle_active_kind == "legacy")
        )
        schema_version = int(getattr(snapshot, 'schema_version', 1) or 1)
        self._snapshot_rf_style = bundle_rf_style if schema_version >= 5 and bundle_rf_style in ('standard', 'concise', 'concise-v2') else 'standard'
        self.report_legend.setText('Events, impacts, attribution and uncertainty; counts and full evidence in Detailed. Label operator notes.' if self._snapshot_rf_style in ('concise', 'concise-v2') else 'Events, impacts and uncertainty first; counts follow. Label operator notes.')
        self.rf_style_combo.blockSignals(True)
        legacy_style_index = self.rf_style_combo.findData('concise')
        if self._snapshot_rf_style == 'concise' and legacy_style_index < 0:
            self.rf_style_combo.addItem('Concise — saved policy 1', 'concise')
        elif self._snapshot_rf_style != 'concise' and legacy_style_index >= 0:
            self.rf_style_combo.removeItem(legacy_style_index)
        self.rf_style_combo.setCurrentIndex(self.rf_style_combo.findData(self._snapshot_rf_style))
        self.rf_style_combo.blockSignals(False)
        self.rf_style_combo.setEnabled(schema_version >= 5)
        self.accept_baseline_action.setVisible(schema_version == 6)
        self.evidence_help.setText('Product scope fixes evidence inclusion; change the scope or source reviews and regenerate.' if schema_version==7 else 'Incident links determine evidence; review links and regenerate to change inclusion.' if schema_version==6 else 'Clear Include to exclude a source report from both outputs. Changing inclusion regenerates both drafts.')
        if reason == 'load':
            product_context=getattr(snapshot,'analyst_context',{}) or {}
            saved_basis = ('product:'+str(product_context.get('product','shift'))) if schema_version == 7 else (getattr(snapshot, 'incident_context', {}) or {}).get('mode', 'current') if schema_version == 6 else 'receipt'
            self.basis_combo.blockSignals(True); self.basis_combo.setCurrentIndex(self.basis_combo.findData(saved_basis)); self.basis_combo.blockSignals(False)
            if schema_version==7:
                self.product_topic.blockSignals(True);self.product_topic.setCurrentIndex(max(0,self.product_topic.findData(product_context.get('topic',''))));self.product_topic.blockSignals(False)
                selected=str(product_context.get('incident_id','') or '')
                if selected and self.product_incident.findData(selected)<0:self.product_incident.addItem('Previously selected incident',selected)
                self.product_incident.blockSignals(True);self.product_incident.setCurrentIndex(max(0,self.product_incident.findData(selected)));self.product_incident.blockSignals(False)
            self._show_product_controls(saved_basis)
            if saved_basis=='product:incident':self._load_incident_catalog()
        if bundle_target_minutes in (1.5, 3, 5, 10):
            self._target_minutes = bundle_target_minutes
            self._snapshot_target_minutes = bundle_target_minutes
            target_index = self.target_minutes_combo.findData(self._target_minutes)
            if target_index >= 0:
                self.target_minutes_combo.blockSignals(True)
                self.target_minutes_combo.setCurrentIndex(target_index)
                self.target_minutes_combo.blockSignals(False)
        elif schema_version >= 4 and reason == 'upgrade' and requested_target_minutes in (1.5,3,5,10):
            self._target_minutes = self._snapshot_target_minutes = requested_target_minutes
            self.target_minutes_combo.blockSignals(True)
            self.target_minutes_combo.setCurrentIndex(self.target_minutes_combo.findData(requested_target_minutes))
            self.target_minutes_combo.blockSignals(False)
        elif schema_version < 4 and self._target_minutes == 1.5:
            self._target_minutes = self._snapshot_target_minutes = 3
            self.target_minutes_combo.blockSignals(True)
            self.target_minutes_combo.setCurrentIndex(self.target_minutes_combo.findData(3))
            self.target_minutes_combo.blockSignals(False)
        # Install the worker's target before displaying its draft: setting the
        # narrative immediately refreshes airtime guidance from this value.
        if reason in ("generation", "upgrade") and requested_target_minutes in (1.5, 3, 5, 10):
            self._snapshot_target_minutes = requested_target_minutes if schema_version >= 4 else max(3, requested_target_minutes)
        quick_item = self.target_minutes_combo.model().item(self.target_minutes_combo.findData(1.5))
        if quick_item is not None:
            quick_item.setEnabled(schema_version >= 4)
        self.coverage_mode_combo.setVisible(schema_version == 4)
        self.coverage_caption.setVisible(schema_version == 4)
        self.informative_hint.setVisible(schema_version >= 5)
        self.rf_style_caption.setVisible(schema_version >= 5)
        self.rf_style_combo.setVisible(schema_version >= 5)
        self.coverage_mode_combo.setEnabled(schema_version == 4)
        self.upgrade_button.setVisible(schema_version < 5)
        mode = bundle_coverage_mode if schema_version >= 4 else 'complete'
        mode = mode if mode in ('complete','overview') else 'complete'
        self._snapshot_coverage_mode = mode
        if reason in ('load','upgrade') or schema_version < 4 or (reason == 'generation' and schema_version >= 5):
            self._coverage_mode = mode
            self.coverage_mode_combo.blockSignals(True)
            self.coverage_mode_combo.setCurrentIndex(self.coverage_mode_combo.findData(mode))
            self.coverage_mode_combo.blockSignals(False)
        if isinstance(narrative, dict):
            self._install_drafts(narrative)
            self._review_baselines = dict(review_baselines if review_baselines is not None else narrative)
        else:
            self._review_baselines = {self.report_kind:str(narrative or '')}
        if bundle_active_kind:
            self._select_report_kind(bundle_active_kind)
        elif reason in ("generation", "upgrade") and self.report_kind == "legacy":
            self._select_report_kind("rf")
        self._sync_scope_controls(snapshot, reason=reason)
        self._populate_evidence(snapshot)
        if not isinstance(narrative, dict):
            self._draft_texts["rf"] = str(narrative or "")
            self._draft_texts["detailed"] = ""
        self._draft_dirty.update({"rf": False, "detailed": False, "legacy": False})
        self._set_narrative(self._draft_texts.get(self.report_kind, ""))
        self._narrative_dirty = False
        self._scope_dirty = False
        if reason == "generation" and requested_scope is not None:
            current_scope = self._scope_inputs()
            if requested_scope[0] == "latest":
                # Latest resolution intentionally replaces the provisional
                # editor bounds with the worker's actual stored bounds.
                self._scope_dirty = (
                    current_scope[0] != requested_scope[0]
                    or current_scope[3:] != requested_scope[3:]
                )
            else:
                self._scope_dirty = current_scope != requested_scope
            if requested_product is not None:
                current_product=(str(self.product_topic.currentData() or '') if requested_basis=='product:topic' else '',str(self.product_incident.currentData() or '') if requested_basis=='product:incident' else '')
                if current_product!=requested_product:self._scope_dirty=True
            if requested_basis is not None and self.basis_combo.currentData() != requested_basis:
                self._scope_dirty = True
            if requested_target_minutes is not None and self._target_minutes != (requested_target_minutes if schema_version >= 4 else max(3, requested_target_minutes)):
                self._scope_dirty = True
            if bundle_coverage_mode is not None and self._coverage_mode != bundle_coverage_mode:
                self._scope_dirty = True
        self.scope_box.setChecked(False)
        self._apply_responsive_layout()
        self._set_status("Review evidence and narrative before staging.")
        self._set_busy(False)
        return True

    def _install_drafts(self, narratives: dict) -> None:
        self._draft_texts = {key:str(value or '') for key,value in narratives.items()}
        for key in ('rf','detailed','legacy'):
            self._draft_texts.setdefault(key,'')
        self._draft_dirty = {key:False for key in self._draft_texts}
        self.report_kind_combo.blockSignals(True)
        for index in range(self.report_kind_combo.count()-1,-1,-1):
            if str(self.report_kind_combo.itemData(index) or '').startswith('continuation:'):
                self.report_kind_combo.removeItem(index)
        for key in sorted((key for key in self._draft_texts if key.startswith('continuation:')), key=lambda k:int(k.split(':')[1])):
            self.report_kind_combo.addItem(self._report_kind_label(key),key)
        if self.report_kind_combo.findData(self._active_report_kind) < 0:
            self._active_report_kind = 'rf'
            self.report_kind_combo.setCurrentIndex(self.report_kind_combo.findData('rf'))
        self.report_kind_combo.blockSignals(False)

    def _select_report_kind(self, kind: str) -> None:
        if kind == "legacy" and self.report_kind_combo.findData("legacy") < 0:
            self.report_kind_combo.addItem("Legacy report", "legacy")
        index = self.report_kind_combo.findData(kind)
        if index < 0:
            kind = "rf"
            index = self.report_kind_combo.findData(kind)
        self.report_kind_combo.blockSignals(True)
        if kind != "legacy":
            legacy_index = self.report_kind_combo.findData("legacy")
            if legacy_index >= 0:
                self.report_kind_combo.removeItem(legacy_index)
                index = self.report_kind_combo.findData(kind)
        self.report_kind_combo.setCurrentIndex(max(0, index))
        self.report_kind_combo.blockSignals(False)
        self._active_report_kind = kind

    def _set_dual_report_choices_enabled(self, enabled: bool) -> None:
        model = self.report_kind_combo.model()
        for kind in ("rf", "detailed"):
            index = self.report_kind_combo.findData(kind)
            item = model.item(index) if index >= 0 and hasattr(model, "item") else None
            if item is not None:
                item.setEnabled(bool(enabled))

    def _sync_scope_controls(self, snapshot: object, *, reason: str) -> None:
        """Show the immutable snapshot bounds after generation or draft load."""

        scope = getattr(snapshot, "scope", None)
        if scope is None:
            return
        try:
            start = _dt.datetime.fromtimestamp(float(scope.start_ts), _UTC)
            end = _dt.datetime.fromtimestamp(float(scope.end_ts), _UTC)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            return
        self._suppress_scope_invalidation = True
        try:
            if reason == "load":
                custom_index = self.preset_combo.findData("custom")
                if custom_index >= 0:
                    self.preset_combo.setCurrentIndex(custom_index)
            self._set_editor_window(start, end, self.start_edit, self.end_edit)
            if reason == "load":
                mode_index = self.context_combo.findData(getattr(scope, "traffic_mode", "normal"))
                self.context_combo.setCurrentIndex(max(0, mode_index))
                self._restore_filter("groups", getattr(scope, "groups", ()) or ())
                self._restore_filter("sources", getattr(scope, "sources", ()) or ())
                self._apply_filter_choices()
            snapshot_callsign = getattr(snapshot, "station_callsign", None)
            schema_version = int(getattr(snapshot, "schema_version", 1) or 1)
            if snapshot_callsign is not None and (schema_version >= 2 or snapshot_callsign):
                self.callsign_edit.setText(self._normalize_callsign(snapshot_callsign))
        finally:
            self._suppress_scope_invalidation = False

    def _set_narrative(self, text: str) -> None:
        self.legacy_context_review_hash = ""
        self.editorial_review_hash = ''
        self._applying_narrative = True
        try:
            self.narrative_edit.setPlainText(text)
        finally:
            self._applying_narrative = False
            self._draft_texts[self.report_kind] = text
            self._update_narrative_bytes()

    def _narrative_changed(self) -> None:
        if self._closing:
            return
        if not self._applying_narrative:
            self.legacy_context_review_hash = ""
            self.editorial_review_hash = ''
            self._estimate_timer.start()
            if self._snapshot is not None:
                self._narrative_dirty = True
                self._draft_dirty[self.report_kind] = True

    def _update_narrative_bytes(self) -> None:
        self._estimate_timer.stop()
        text = self.narrative_edit.toPlainText()
        self._draft_texts[self.report_kind] = text
        size = len(text.encode("utf-8"))
        self.narrative_bytes_label.setText(f"Narrative size: {size} bytes")
        words = len(text.split())
        # Pure cached-text planning calculation: never import core or perform
        # I/O from editing, font/theme, or report-selection paths.
        seconds = estimate_airtime_seconds(text)
        if self.report_kind == "rf" or self.report_kind.startswith('continuation:'):
            guidance = (
                f" · exceeds {self.target_minutes}-minute target; refine period or topic"
                if seconds > self.target_minutes * 60
                else f" · within {self.target_minutes}-minute RF Brief guidance"
            )
        else:
            guidance = " · Detailed Report estimate; RF Brief target does not apply"
        self.delivery_estimate_label.setText(
            f"MFSK32 body-only planning estimate: {seconds:.1f}s · {size} bytes · "
            "120 wpm nominal; FLMsg/signing/retries extra" + guidance
        )
        over = self._snapshot is not None and self.report_kind == 'rf' and seconds > self.target_minutes * 60
        self.length_guidance.setVisible(over)
        self.refine_day.setVisible(self._collection is None)
        self.refine_collection.setVisible(self._collection is not None)
        self.length_warning.setText(f'Estimated {seconds/60:.1f} minutes for a {self.target_minutes:g}-minute target. Narrow the source collection, time period or topic; several short reports may be easier to use.')

    def _populate_evidence(self, snapshot: object) -> None:
        self._evidence_entries = tuple(getattr(snapshot, "entries", ()) or ())
        self._evidence_page = 0
        self._render_evidence_page()
        self._update_counts(snapshot)

    def _render_evidence_page(self) -> None:
        entries = self._evidence_entries
        page_count = max(1, (len(entries) + _EVIDENCE_PAGE_SIZE - 1) // _EVIDENCE_PAGE_SIZE)
        self._evidence_page = max(0, min(self._evidence_page, page_count - 1))
        start = self._evidence_page * _EVIDENCE_PAGE_SIZE
        page_entries = entries[start : start + _EVIDENCE_PAGE_SIZE]
        # Populate one bounded page as a single view update. Per-row index
        # widgets plus live ResizeToContents repeatedly invalidate Qt layout
        # when a broader source scope replaces an existing report.
        table = self.evidence_table
        header = table.horizontalHeader()
        resize_modes = [header.sectionResizeMode(i) for i in range(table.columnCount())]
        updates_enabled = table.updatesEnabled()
        signals_blocked = table.blockSignals(True)
        table.setUpdatesEnabled(False)
        try:
            for column in range(table.columnCount()):
                header.setSectionResizeMode(column, QHeaderView.Fixed)
            self.evidence_table.setRowCount(0)
            self.evidence_table.setRowCount(len(page_entries))
            self._row_checks.clear()
            for row, entry in enumerate(page_entries):
                report_number = start + row + 1
                report_ref = f"R{report_number:03d}"
                message_id = _as_text(getattr(entry, "message_id", ""), str(row + 1))
                body_text = str(getattr(entry, "body_text", None) or getattr(entry, "excerpt", ""))
                source_refs = tuple(str(value) for value in (getattr(entry, "source_refs", ()) or ()))
                checkbox = QTableWidgetItem("Include")
                checkbox.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | (Qt.NoItemFlags if int(getattr(self._snapshot,'schema_version',1) or 1) in (6,7) else Qt.ItemIsUserCheckable))
                checkbox.setData(Qt.UserRole, message_id)
                checkbox.setCheckState(
                    Qt.Unchecked if message_id in self._excluded_ids else Qt.Checked
                )
                checkbox.setData(Qt.AccessibleTextRole, f"Include {report_ref} {message_id}")
                checkbox.setToolTip(f"Include {report_ref} {message_id}")
                self.evidence_table.setItem(row, self._COL_INCLUDE, checkbox)
                self._row_checks[message_id] = checkbox
                values = (
                    f"{report_ref} · {message_id}",
                    getattr(entry, "source_family", ""),
                    getattr(entry, "from_call", ""),
                    getattr(entry, "group_name", ""),
                    getattr(entry, "reported_state", ""),
                    getattr(entry, "grid", ""),
                    _timestamp_text(getattr(entry, "received_ts", "")),
                    getattr(entry, "severity", ""),
                    self._entry_origin_text(entry),
                    " ".join(body_text.split())[:420],
                )
                for column, value in enumerate(values, start=self._COL_ID):
                    item = QTableWidgetItem(_as_text(value))
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    if column == self._COL_ID:
                        item.setData(Qt.UserRole, message_id)
                    if column == self._COL_EXCERPT:
                        item.setToolTip(
                            "Source references:\n"
                            + ("\n".join(source_refs) if source_refs else "None recorded")
                            + "\n\nFull body:\n"
                            + (body_text or "No body text recorded")
                        )
                    self.evidence_table.setItem(row, column, item)
        finally:
            for column, mode in enumerate(resize_modes):
                header.setSectionResizeMode(column, mode)
            table.blockSignals(signals_blocked)
            table.setUpdatesEnabled(updates_enabled)
        end = min(start + len(page_entries), len(entries))
        self.evidence_page_label.setText(
            f"Page {self._evidence_page + 1} of {page_count} · "
            f"Rows {start + 1 if entries else 0}–{end}"
        )
        self.evidence_previous_button.setEnabled(self._evidence_page > 0)
        self.evidence_next_button.setEnabled(self._evidence_page + 1 < page_count)

    @staticmethod
    def _entry_origin_text(entry: object) -> str:
        sender = " / ".join(
            str(value).strip()
            for value in (
                getattr(entry, "origin_source", ""),
                getattr(entry, "origin_state", ""),
                getattr(entry, "origin_grid", ""),
            )
            if str(value or "").strip()
        )
        places = getattr(entry, "event_places", ()) or ()
        place_text = ", ".join(str(place).strip() for place in places if str(place).strip())
        if sender and place_text:
            return f"Sender: {sender}; Events: {place_text}"
        if sender:
            return f"Sender: {sender}"
        if place_text:
            return f"Events: {place_text}"
        return ""

    def _previous_evidence_page(self) -> None:
        if self._evidence_page <= 0:
            return
        self._evidence_page -= 1
        self._render_evidence_page()

    def _next_evidence_page(self) -> None:
        page_count = max(1, (len(self._evidence_entries) + _EVIDENCE_PAGE_SIZE - 1) // _EVIDENCE_PAGE_SIZE)
        if self._evidence_page + 1 >= page_count:
            return
        self._evidence_page += 1
        self._render_evidence_page()

    def _update_counts(self, snapshot: object) -> None:
        if self._count_snapshot is not snapshot:
            self._count_snapshot = snapshot
            self._count_total = len(tuple(getattr(snapshot, "entries", ()) or ()))
            self._count_raw = getattr(snapshot, "raw_count", None)
            if self._count_raw is None:
                self._count_raw = self._count_total
            self._count_core_exclusions = len(tuple(getattr(snapshot, "exclusions", ()) or ()))
        selected_count = self._count_total - len(self._excluded_ids)
        if int(getattr(snapshot, "schema_version", 1) or 1) >= 3:
            selected = [entry for entry in self._evidence_entries if str(entry.message_id) not in self._excluded_ids]
            parents = {str(getattr(entry, "parent_message_id", "") or entry.message_id) for entry in selected}
            context_excluded = len(getattr(snapshot, "context_exclusions", ()) or ())
            self.counts_label.setText(
                f"Selected items: {selected_count}   Represented parent messages: {len(parents)}   "
                f"Stored parent candidates: {_as_text(self._count_raw)}   "
                f"Review exclusions: {len(self._excluded_ids)}   Context exclusions: {context_excluded}   "
                f"Core exclusions: {self._count_core_exclusions}"
            )
            return
        self.counts_label.setText(
            f"Traffic entries: {selected_count}   Stored entries: {_as_text(self._count_raw)}   "
            f"Excluded: {len(self._excluded_ids)}   "
            f"Core exclusions: {self._count_core_exclusions}"
        )

    def _evidence_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != self._COL_INCLUDE:
            return
        message_id = str(item.data(Qt.UserRole))
        included = item.checkState() == Qt.Checked
        # Other item roles can also emit itemChanged; only inclusion changes
        # should regenerate drafts or ask about replacing edited prose.
        if included == (message_id not in self._excluded_ids):
            return
        self._evidence_toggled(message_id, included, item)

    def _evidence_toggled(
        self, message_id: str, included: bool, checkbox: QTableWidgetItem
    ) -> None:
        if int(getattr(self._snapshot, 'schema_version', 1) or 1) in (6,7):
            return
        prior = set(self._excluded_ids)
        if included:
            self._excluded_ids.discard(message_id)
        else:
            self._excluded_ids.add(message_id)
        if self._any_draft_dirty():
            answer = QMessageBox.question(
                self,
                "Replace edited narrative?",
                "Changing inclusion recalculates both report drafts and would replace edited prose. Continue?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self._excluded_ids = prior
                blocked = self.evidence_table.blockSignals(True)
                try:
                    checkbox.setCheckState(Qt.Unchecked if message_id in prior else Qt.Checked)
                finally:
                    self.evidence_table.blockSignals(blocked)
                return
        self._previous_excluded = prior
        self._update_counts(self._snapshot)
        self._request_render()

    def _request_render(self) -> None:
        if self._snapshot is None:
            return
        self._set_busy(True)
        self._render_generation = self._generation + 1
        self._generation = self._render_generation
        snapshot = self._snapshot
        excluded = tuple(sorted(self._excluded_ids))
        target_minutes = self._snapshot_target_minutes
        coverage_mode = self._snapshot_coverage_mode
        operator_notes = self._snapshot_operator_notes
        rf_style = self._snapshot_rf_style
        render_kinds = ("legacy",) if self.report_kind == "legacy" else ("rf", "detailed")

        def operation(cancelled: Callable[[], bool]):
            if cancelled():
                return {}
            api = _summary_api()
            if render_kinds == ('legacy',):
                return {'legacy': self._render_report(api,snapshot,'legacy',target_minutes,excluded)}
            return self._render_reports(api,snapshot,target_minutes,excluded,coverage_mode,operator_notes,rf_style)

        self._start_job("render", operation)

    def _accept_render(self, narratives: object) -> None:
        if isinstance(narratives, dict):
            self._install_drafts(narratives)
            self._review_baselines = dict(narratives)
        else:
            self._draft_texts[self.report_kind] = str(narratives or "")
        if self.report_kind == "legacy":
            self._draft_dirty["legacy"] = False
        else:
            self._draft_dirty.update({"rf": False, "detailed": False})
        self._render_failed = False
        self._set_narrative(self._draft_texts.get(self.report_kind, ""))
        self._narrative_dirty = False
        self._update_counts(self._snapshot)
        self._set_status("Inclusion changed; review the regenerated narrative before staging.")

    def save_draft(self) -> None:
        if self._snapshot is None:
            self._set_status("Generate a summary before saving a draft.")
            return
        snapshot = self._snapshot
        self._draft_texts[self.report_kind] = self.narrative_edit.toPlainText()
        rf_text = self._draft_texts.get("rf", "")
        detailed_text = self._draft_texts.get("detailed", "")
        if self.report_kind == "legacy":
            rf_text = self._draft_texts.get("legacy", "")
        excluded = tuple(sorted(self._excluded_ids))
        report_root = self.report_root
        active_kind = self.report_kind
        target_minutes = self._snapshot_target_minutes
        coverage_mode = self._snapshot_coverage_mode
        continuations = self.continuations
        operator_notes = self._snapshot_operator_notes
        rf_style = self._snapshot_rf_style
        saved_texts = dict(self._draft_texts)
        db_path=self.db_path
        self._set_busy(True)

        def operation(cancelled: Callable[[], bool]):
            if cancelled():
                return None
            _verify_product(db_path,snapshot)
            store = _store_api()
            saver = getattr(store, "save_summary_bundle", None)
            if saver is not None and active_kind != "legacy":
                kwargs = dict(target_minutes=target_minutes, excluded_ids=excluded, active_kind=active_kind)
                if int(getattr(snapshot,'schema_version',1) or 1) >= 4:
                    kwargs.update(coverage_mode=coverage_mode, continuations=continuations, operator_notes=operator_notes)
                if rf_style != 'standard': kwargs['rf_style'] = rf_style
                if int(getattr(snapshot,'schema_version',1) or 1)==7:kwargs['intelligence_db_path']=db_path
                return saver(
                    report_root,
                    snapshot,
                    rf_text,
                    detailed_text,
                    **kwargs,
                )
            # Version-1 drafts load as a Legacy report. Keep their original
            # revision format because the version-2 bundle schema has no
            # legacy active kind.
            legacy_text = self._render_report(
                _summary_api(), snapshot, "legacy", target_minutes, excluded
            ) if active_kind != "legacy" else rf_text
            legacy_kwargs = {'excluded_ids':excluded}
            if int(getattr(snapshot,'schema_version',1) or 1)==7:legacy_kwargs['intelligence_db_path']=db_path
            return store.save_summary_revision(report_root, snapshot, legacy_text, **legacy_kwargs)

        self._start_job(
            "save",
            operation,
            saved_snapshot=snapshot,
            saved_excluded=excluded,
            saved_target_minutes=target_minutes,
            saved_texts=saved_texts,
        )

    def load_draft(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load saved traffic-summary draft", str(self.report_root))
        if not path:
            return
        self._set_busy(True)

        def operation(cancelled: Callable[[], bool]):
            if cancelled():
                return None
            store = _store_api()
            loader = getattr(store, "load_summary_bundle", None)
            if loader is None:
                snapshot, text, excluded = store.load_summary_revision(Path(path))
                return snapshot, {"legacy": str(text or "")}, excluded, 3, "legacy", "complete", None, ''
            bundle = loader(Path(path))
            snapshot = getattr(bundle, "snapshot")
            if int(getattr(snapshot, 'schema_version', 1) or 1) == 6 and (getattr(snapshot, 'incident_context', {}) or {}).get('prior_accepted_id'):
                from freqinout.core.traffic_summary_incidents_v1 import verify_incident_baseline_origin
                try:
                    verify_incident_baseline_origin(self.db_path, snapshot)
                except Exception as exc:
                    raise ValueError(f'Incident baseline origin could not be verified against this station ledger: {exc}') from exc
            active_kind = str(getattr(bundle, "active_kind", "rf") or "rf")
            legacy_text = getattr(bundle, "legacy_text", None)
            if active_kind == "legacy" and not legacy_text:
                # Version-1 bundles expose their preserved draft through
                # rf_text/detailed_text; SummaryBundle has no legacy_text
                # field in the new schema.
                legacy_text = getattr(bundle, "rf_text", "")
            narratives = {
                "rf": str(getattr(bundle, "rf_text", "") or ""),
                "detailed": str(getattr(bundle, "detailed_text", "") or ""),
                "legacy": str(legacy_text or ""),
            }
            narratives.update({f'continuation:{n}':str(text or '') for n,text in enumerate(getattr(bundle,'continuations',()) or (),1)})
            excluded = tuple(getattr(bundle, "excluded_ids", ()) or ())
            target = getattr(bundle, "target_minutes", 3) or 3
            coverage = str(getattr(bundle, 'coverage_mode', 'complete') or 'complete')
            operator_notes = str(getattr(bundle, 'operator_notes', '') or '')
            rf_style = str(getattr(bundle, 'rf_style', 'standard') or 'standard')
            baselines = (self._render_reports(_summary_api(),snapshot,target,excluded,coverage,operator_notes,rf_style)
                         if int(getattr(snapshot,'schema_version',1) or 1) >= 4 else None)
            return (
                snapshot,
                narratives,
                excluded,
                target,
                active_kind,
                coverage,
                baselines,
                operator_notes,
                rf_style,
            )

        self._start_job("load", operation)

    def copy_report(self) -> None:
        if self._snapshot is None:
            self._set_status("Generate a report before copying.")
            return
        snapshot=self._snapshot; text=self.narrative_edit.toPlainText(); kind=self.report_kind
        if int(getattr(snapshot,'schema_version',1) or 1)!=7:
            QGuiApplication.clipboard().setText(text)
            self._set_status(f"Copied {self._report_kind_label(kind)} to the clipboard.");return
        db_path=self.db_path;self._set_busy(True)
        def operation(cancelled):
            if cancelled():return None
            _verify_product(db_path,snapshot)
            return text
        self._start_job('copy',operation,copy_snapshot=snapshot,copy_kind=kind,copy_text=text)

    def _confirm_outgoing_review(self, text: str, *, staging: bool, report_kind: str | None = None) -> bool:
        snapshot = self._snapshot
        if snapshot is None:
            return False
        version = int(getattr(snapshot,'schema_version',1) or 1)
        diagnostics = getattr(snapshot,'item_diagnostics',{}) or {}
        historical = (staging and version < 3) or (version >= 4 and bool(diagnostics.get('legacy_context_review_required') or diagnostics.get('legacy_parents')))
        legacy_digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        need_history = historical and self.legacy_context_review_hash != legacy_digest
        changed = version >= 4 and text != self._review_baselines.get(report_kind or self.report_kind)
        digest = _summary_api().reviewed_text_hash(snapshot,text) if changed else ''
        need_editorial = changed and self.editorial_review_hash != digest
        if not need_history and not need_editorial:
            return True
        parts = []
        if need_history:
            parts.append('Review this historical report for exercise or test content and its context limitations.')
        if need_editorial:
            parts.append('Review the edited text against source evidence, including all mandatory facts, negation and quantities.')
        parts.append('Approve this exact text for the selected output?')
        answer = QMessageBox.question(self,'Review selected report','\n\n'.join(parts),QMessageBox.Yes | QMessageBox.No,QMessageBox.No)
        if answer != QMessageBox.Yes:
            self.legacy_context_review_hash = ''
            self.editorial_review_hash = ''
            self._set_status('Output cancelled; review the selected report before continuing.')
            return False
        if need_history:
            self.legacy_context_review_hash = legacy_digest
        if need_editorial:
            self.editorial_review_hash = digest
        return True

    def accept_baseline(self) -> None:
        snapshot = self._snapshot
        if snapshot is None or int(getattr(snapshot, 'schema_version', 1) or 1) != 6:
            return
        if self._snapshot_rf_style != 'standard' or self._snapshot_target_minutes != 1.5:
            self._set_status('Baseline blocked: use Standard style and the 90-second target to accept an incident comparison baseline.')
            return
        if self._scope_dirty or self._render_failed:
            self._set_status('Baseline blocked: regenerate the current scope before acceptance.')
            return
        text = self.narrative_edit.toPlainText() if self.report_kind == 'rf' else self._draft_texts.get('rf', '')
        if not self._confirm_outgoing_review(text, staging=True, report_kind='rf'):
            return
        review_hash = self.editorial_review_hash
        operator_notes = self.operator_notes
        db_path = self.db_path
        dialog = QDialog(self)
        dialog.setWindowTitle('Accept incident baseline')
        dialog.resize(700, 500)
        layout = QVBoxLayout(dialog)
        prompt = QLabel('Review this exact RF brief and enter the reviewer and reason for accepting it as the comparison baseline.')
        prompt.setWordWrap(True); layout.addWidget(prompt)
        preview = QPlainTextEdit(); preview.setReadOnly(True); preview.setPlainText(text); layout.addWidget(preview, 1)
        actor = QLineEdit(str(getattr(snapshot, 'station_callsign', '') or '')); actor.setPlaceholderText('Reviewer callsign or name')
        reason = QLineEdit(); reason.setPlaceholderText('Reason for accepting this baseline')
        layout.addWidget(actor); layout.addWidget(reason)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Accept as baseline')
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        reviewer, review_reason = actor.text().strip(), reason.text().strip()
        if not reviewer or not review_reason:
            self._set_status('Baseline blocked: reviewer and reason are required.')
            return
        # Pin the snapshot, exact RF draft, and review hash before the worker starts.
        self._set_busy(True)
        def operation(cancelled):
            if cancelled(): return None
            from freqinout.core.message_projection_writer import get_projection_writer
            return get_projection_writer(db_path).submit_accepted_incident_brief(
                snapshot_dict=_summary_api().snapshot_dict(snapshot), text=text,
                actor=reviewer, reason=review_reason, editorial_review_hash=review_hash, operator_notes=operator_notes).result()
        self._start_job('baseline', operation)

    def export_report(self) -> None:
        if self._snapshot is None:
            self._set_status("Generate a report before exporting.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export traffic summary report",
            str(self.report_root / f"{self.report_kind}-traffic-summary.txt"),
            "Text files (*.txt);;All files (*)",
        )
        if not path:
            return
        snapshot = self._snapshot
        text = self.narrative_edit.toPlainText()
        if not self._confirm_outgoing_review(text, staging=False):
            return
        kind = self.report_kind
        target_minutes = self._snapshot_target_minutes
        coverage_mode = self._snapshot_coverage_mode
        rf_style = self._snapshot_rf_style
        editorial_review_hash = self.editorial_review_hash
        operator_notes = self._snapshot_operator_notes
        excluded = tuple(sorted(self._excluded_ids))
        db_path=self.db_path
        self._set_busy(True)

        def operation(cancelled: Callable[[], bool]):
            if cancelled():
                return None
            _verify_product(db_path,snapshot)
            api = _summary_api()
            exporter = getattr(api, "export_summary_text", None)
            if exporter is None:
                exporter = getattr(_store_api(), "export_summary_text", None)
            if exporter is not None:
                kwargs = dict(report_kind=kind, target_minutes=target_minutes, excluded_ids=excluded)
                if int(getattr(snapshot,'schema_version',1) or 1) >= 4:
                    kwargs['coverage_mode'] = coverage_mode
                    kwargs['editorial_review_hash'] = editorial_review_hash
                    kwargs['operator_notes'] = operator_notes
                if rf_style != 'standard': kwargs['rf_style'] = rf_style
                if int(getattr(snapshot,'schema_version',1) or 1)==7:kwargs['intelligence_db_path']=db_path
                return exporter(
                    Path(path),
                    snapshot,
                    text,
                    **kwargs,
                )
            raise RuntimeError("Report export is unavailable in this build.")

        self._start_job("export", operation)

    def _stage(self) -> None:
        if self._snapshot is None:
            self._set_status("Generate and review a summary before staging.")
            return
        if self._scope_dirty:
            self._set_status("Generate again after changing scope before staging.")
            return
        schema_version = int(getattr(self._snapshot, "schema_version", 1) or 1)
        mode = getattr(getattr(self._snapshot, "scope", None), "traffic_mode", "normal")
        if mode == "all":
            self._set_status("Stage blocked: all contexts is for review only.")
            return
        if schema_version >= 2:
            snapshot_callsign = getattr(self._snapshot, "station_callsign", None)
            callsign = self._normalize_callsign(
                self.callsign_edit.text() if snapshot_callsign is None else snapshot_callsign
            )
            if not self._has_actual_callsign(callsign):
                self._set_status("Stage blocked: enter a station callsign for this report.")
                return
        text = self.narrative_edit.toPlainText()
        try:
            _summary_api().protected_counts(text)
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            self._set_status(f"Stage blocked: {detail}")
            return
        if mode == "exercise" and not text.startswith("EXERCISE EXERCISE EXERCISE"):
            self._set_status("Stage blocked: exercise report must retain its exercise label.")
            return
        if not self._confirm_length_before_compose(text):
            return
        if not self._confirm_outgoing_review(text, staging=True):
            return
        self.stageRequested.emit(self._snapshot, text)
        self._set_status("Reviewed report handed to the parent workflow for staging.")

    @Slot()
    def _cancel_background_jobs(self) -> None:
        """Request cooperative cancellation before application teardown."""

        self._closing = True
        self._estimate_timer.stop()
        cancel_gui_completions(self)
        for handle in tuple(self._jobs):
            handle.cancel.set()
        self._jobs.clear()
        self._work_executor.shutdown(wait=False, cancel_futures=True)
        self._catalog_executor.shutdown(wait=False, cancel_futures=True)

    # ----- close/lifecycle -------------------------------------------

    def closeEvent(self, event) -> None:
        if self._any_draft_dirty() and not self._closing:
            answer = QMessageBox.question(
                self,
                "Discard edited narrative?",
                "The narrative has operator edits. Close and discard those edits?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                event.ignore()
                return
        self._cancel_background_jobs()
        event.accept()


__all__ = ["TrafficSummaryDialog"]
