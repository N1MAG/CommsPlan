"""Task-oriented HF Nets renderer over a detached canonical UTC draft.

The legacy tab remains the storage/safety owner base. No legacy table or cell
editor is constructed here; reusable summary controls render only one page.
"""

from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import datetime
import json
import uuid

from PySide6.QtCore import Qt, QTimer, QEvent, QPoint
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QComboBox,
    QLineEdit,
    QMenu,
    QStackedWidget,
    QDialog,
    QMessageBox,
    QFileDialog,
)
from freqinout.core.hf_net_draft_validation import (
    validate_hf_net_rows,
    BAND_ORDER,
    MODES,
)
from freqinout.core.schedule_source_sets import (
    LIVE_SOURCE_SET_ID,
    HF_NET_SOURCE_CATEGORY,
    SELECTED_HF_NET_SOURCE_SET_KEY,
)
from freqinout.core.schedule_projection import (
    canonical_source_key,
    source_handoff_context_matches,
)
from freqinout.core.schedule_targeting import normalize_schedule_target_fields
from freqinout.gui.net_schedule_tab import (
    NetScheduleTab,
    FldigiTuningDialog,
    net_source_identity,
    _fldigi_tuning_summary,
    _fldigi_tuning_tooltip,
    _normalized_fldigi_tuning_json,
)
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.summary_rows import SummaryRows, SummaryAction
from freqinout.gui.responsive_geometry import (
    NaturalWrapLabel,
    WrappingControlLayout,
    WindowScreenFitController,
)
from freqinout.gui.theme import resolve_theme, button_style, label_style
from freqinout.gui import hf_net_workspace_io as io


class NetScheduleSummaryTab(NetScheduleTab):
    """Reuse guarded source commits while replacing widget-owned row state."""

    def __init__(
        self,
        parent=None,
        *,
        plan_context_service=None,
        defer_initial_load=False,
        settings_manager=None,
    ):
        self._drafts = []
        self._draft_keys = []
        self._saved_drafts = []
        self._source_catalog = []
        self._active_snapshot = []
        self._model_revision = 0
        self._job_workers = {}
        self._queued_jobs = {}
        self._closed = False
        self._loaded_once = False
        self._resource_selected = set()
        self._usage_cache = {}
        self._read_generation = 0
        self._library_generation = 0
        self._rendered_source_id = None
        self._render_pending = False
        super().__init__(
            parent,
            plan_context_service=plan_context_service,
            defer_initial_load=True,
            settings_manager=settings_manager,
        )
        self.destroyed.connect(self._close_jobs)
        if not defer_initial_load:
            self._load()

    @staticmethod
    def _attach_menu(button, menu):
        # Explicit activation also works with native accessibility Press actions;
        # QPushButton.setMenu alone can change pressed state without opening it.
        button._summary_menu = menu
        button.setText(button.text() + " ▾")
        button.clicked.connect(
            lambda: menu.popup(button.mapToGlobal(QPoint(0, button.height())))
        )

    def _build_ui(self):
        theme = resolve_theme(self.settings)
        root = QVBoxLayout(self)
        root.setSpacing(8)
        self.header_title_label = QLabel("<h3>HF Net Schedule</h3>")
        self.help_btn = QPushButton("Help")
        self.help_btn.clicked.connect(lambda: self._open_context_help("tab.hf-nets"))
        heading = QHBoxLayout()
        heading.addWidget(self.header_title_label)
        heading.addStretch()
        heading.addWidget(self.help_btn)
        root.addLayout(heading)
        self.schedule_source_label = QLabel("Schedule")
        self.schedule_source_combo = QComboBox()
        self.schedule_source_combo.setEditable(True)
        self.schedule_source_combo.setMinimumContentsLength(24)
        self.schedule_source_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.schedule_source_combo.setAccessibleName(
            "Select or name an HF Net schedule"
        )
        self.schedule_source_combo.addItem("Active Net Schedule", LIVE_SOURCE_SET_ID)
        self._editing_freqplanner_source_id = LIVE_SOURCE_SET_ID
        self.time_toggle_btn = QPushButton("Times: UTC")
        self.time_toggle_btn.clicked.connect(self._toggle_time_view)
        self.new_source_btn = QPushButton("New Schedule")
        self.new_source_btn.clicked.connect(self._on_new_freqplanner_source_clicked)
        self.rename_source_btn = QPushButton("Rename Schedule")
        self.rename_source_btn.clicked.connect(
            self._on_rename_freqplanner_source_clicked
        )
        self.delete_source_btn = QPushButton("Delete Schedule")
        self.delete_source_btn.clicked.connect(
            self._on_delete_freqplanner_source_clicked
        )
        self.source_actions_btn = QPushButton("Schedule actions")
        source_menu = QMenu(self.source_actions_btn)
        self._source_menu_actions = []
        for text, fn in [
            ("New Schedule", self._on_new_freqplanner_source_clicked),
            ("Rename Schedule", self._on_rename_freqplanner_source_clicked),
            ("Delete Schedule…", self._on_delete_freqplanner_source_clicked),
        ]:
            self._source_menu_actions.append(source_menu.addAction(text, fn))
        self._attach_menu(self.source_actions_btn, source_menu)
        context = QWidget()
        flow = WrappingControlLayout(
            context, alignment=Qt.AlignLeft, constrain_width=True
        )
        for widget in (
            self.schedule_source_label,
            self.schedule_source_combo,
            self.time_toggle_btn,
            self.source_actions_btn,
        ):
            flow.addWidget(widget)
        self._schedule_context = context
        root.addWidget(context)
        self.source_usage_label = NaturalWrapLabel("Loading schedule sources…")
        root.addWidget(self.source_usage_label)
        self.plan_context_label = self.source_usage_label
        self.utc_label = QLabel()
        self.local_label = QLabel()
        self.subscription_status_label = NaturalWrapLabel("")
        self.subscription_status_label.hide()
        root.addWidget(self.subscription_status_label)
        self.add_btn = QPushButton("+ Add row…")
        self.add_btn.clicked.connect(self._open_new_net_editor)
        self.add_hf_net_btn = QPushButton("+ Add HF Net…")
        self.add_hf_net_btn.clicked.connect(self._open_add_hf_net_workflow)
        self.library_btn = QPushButton("Row library…")
        self.library_btn.clicked.connect(lambda: self._show_library(True))
        self.export_btn = QPushButton("Export Net Schedule")
        self.export_btn.clicked.connect(self._export_schedule)
        self.manage_net_sop_policies_btn = QPushButton("Manage Net/SOP Policies")
        self.manage_net_sop_policies_btn.clicked.connect(
            self._open_net_sop_policy_manager
        )
        self.view_edit_btn = QPushButton("Edit selected…")
        self.view_edit_btn.clicked.connect(self._open_selected_net_editor)
        self.more_btn = QPushButton("More")
        menu = QMenu(self.more_btn)
        menu.addAction("Edit selected…", self._open_selected_net_editor)
        menu.addAction("Export Net Schedule…", self._export_schedule)
        menu.addAction("Manage Net/SOP Policies…", self._open_net_sop_policy_manager)
        self._attach_menu(self.more_btn, menu)
        actions = QWidget()
        flow = WrappingControlLayout(
            actions, alignment=Qt.AlignLeft, constrain_width=True
        )
        for b in (self.add_btn, self.add_hf_net_btn, self.library_btn, self.more_btn):
            flow.addWidget(b)
        self._schedule_actions = actions
        root.addWidget(actions)
        self._content_stack = QStackedWidget()
        root.addWidget(self._content_stack, 1)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.schedule_count = NaturalWrapLabel("0 nets")
        self.move_to_resources_btn = QPushButton("Copy to library")
        self.move_to_resources_btn.clicked.connect(
            self._save_selected_schedule_rows_as_resources
        )
        self.del_btn = QPushButton("Remove selected")
        self.del_btn.clicked.connect(self._delete_rows)
        bulk = QWidget()
        flow = WrappingControlLayout(bulk, alignment=Qt.AlignLeft, constrain_width=True)
        for b in (self.schedule_count, self.move_to_resources_btn, self.del_btn):
            flow.addWidget(b)
        layout.addWidget(bulk)
        self.schedule_rows = SummaryRows(
            page,
            show_selection_controls=True,
            empty_text="Add a net manually or choose meetings from the Net Directory.",
        )
        self.table = (
            self.schedule_rows
        )  # Count/enable compatibility only; never a hidden item view.
        self.table.rowCount = lambda: len(self._drafts)
        self.table.setRowCount = self._clear_row_count
        self.schedule_rows.selectionChanged.connect(self._update_delete_button_state)
        self.schedule_rows.activated.connect(self._activate_key)
        self.schedule_rows.actionTriggered.connect(self._row_action)
        layout.addWidget(self.schedule_rows, 1)
        self._content_stack.addWidget(page)
        self._build_library()
        self.row_staging_label = NaturalWrapLabel("")
        self.row_staging_label.hide()
        root.addWidget(self.row_staging_label)
        self.net_resources_hint = NaturalWrapLabel("")
        self.net_resources_hint.hide()
        root.addWidget(self.net_resources_hint)
        self._schedule_footer = QWidget()
        footer = QHBoxLayout(self._schedule_footer)
        footer.setContentsMargins(0, 0, 0, 0)
        self.save_status = NaturalWrapLabel("Loading…")
        footer.addWidget(self.save_status, 1)
        self.save_btn = QPushButton("Save Schedule")
        self.save_source_btn = self.save_btn
        self.save_btn.clicked.connect(self._on_save_freqplanner_source_clicked)
        footer.addWidget(self.save_btn)
        root.addWidget(self._schedule_footer)
        self.schedule_source_combo.currentIndexChanged.connect(
            self._on_freqplanner_source_selected
        )
        self.schedule_source_combo.editTextChanged.connect(self._source_name_changed)
        self._conflict_refresh_timer = QTimer(self)
        self._conflict_refresh_timer.setSingleShot(True)
        self._conflict_refresh_timer.setInterval(180)
        self._conflict_refresh_timer.timeout.connect(
            self._refresh_net_sop_conflict_highlighting
        )
        for label in self.findChildren(NaturalWrapLabel):
            label.setWordWrap(True)
        self._apply_theme()
        self._update_delete_button_state()
        self._update_clock_labels()

    def _build_library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        back = QPushButton("‹ Back to schedule")
        back.clicked.connect(lambda: self._show_library(False))
        layout.addWidget(back, 0, Qt.AlignLeft)
        self.resource_set_combo = QComboBox()
        self.resource_set_combo.addItem("All", "All")
        self.resource_search = QLineEdit()
        self.resource_search.setPlaceholderText(
            "Search set, group, net, band, time, coverage or comment"
        )
        self.resource_sort = QComboBox()
        self._sort_fields = (
            "source_type",
            "resource_set",
            "day_utc",
            "recurrence",
            "month_weeks",
            "group_name",
            "mode",
            "band",
            "frequency",
            "start_utc",
            "end_utc",
            "early_checkin",
            "fldigi_mode",
            "fldigi_offset",
            "net_name",
            "coverage",
            "comment",
            "updated_utc",
            "fldigi_tuning_json",
        )
        labels = (
            "From",
            "Library",
            "Day",
            "Recurrence",
            "Weeks",
            "Group",
            "Mode",
            "Band",
            "Frequency",
            "Start",
            "End",
            "Early",
            "FLDigi mode",
            "Offset",
            "Net name",
            "Coverage",
            "Comment",
            "Age",
            "FLDigi tuning",
        )
        for key, label in zip(self._sort_fields, labels):
            self.resource_sort.addItem(label, key)
        self.resource_sort.setCurrentIndex(14)
        self.sort_direction = QPushButton("Ascending")
        self.sort_direction.setCheckable(True)
        self.sort_direction.clicked.connect(self._refresh_resources_table)
        filters = QWidget()
        flow = WrappingControlLayout(
            filters, alignment=Qt.AlignLeft, constrain_width=True
        )
        for w in (
            QLabel("Library"),
            self.resource_set_combo,
            QLabel("Sort by"),
            self.resource_sort,
            self.sort_direction,
        ):
            flow.addWidget(w)
        layout.addWidget(filters)
        self.manage_resources_btn = QPushButton("Import / export")
        m = QMenu(self.manage_resources_btn)
        self.manage_import_json_action = m.addAction(
            "Import JSON…", self._import_resources_with_mode_prompt
        )
        self.manage_export_new_action = m.addAction(
            "Export resource set / all…", self._export_new_resource_file
        )
        self._attach_menu(self.manage_resources_btn, m)
        self.manage_resources_default_action = QAction("Import / export", self)
        h = QHBoxLayout()
        h.addWidget(self.resource_search, 1)
        h.addWidget(self.manage_resources_btn)
        layout.addLayout(h)
        self.resources_count_label = NaturalWrapLabel("0 resources")
        self.edit_resource_btn = QPushButton("Edit selected…")
        self.edit_resource_btn.clicked.connect(self._edit_selected_resource)
        self.delete_resource_btn = QPushButton("Delete selected…")
        self.delete_resource_btn.clicked.connect(self._delete_selected_resources)
        h = QHBoxLayout()
        h.addWidget(self.resources_count_label, 1)
        h.addWidget(self.edit_resource_btn)
        h.addWidget(self.delete_resource_btn)
        layout.addLayout(h)
        self.library_rows = SummaryRows(
            page,
            show_selection_controls=True,
            empty_text="No library rows match these filters.",
        )
        self.resources_table = self.library_rows
        self.library_rows.selectionChanged.connect(self._library_selection_changed)
        self.library_rows.selectionCleared.connect(self._clear_library_selection)
        self.library_rows.actionTriggered.connect(self._library_action)
        layout.addWidget(self.library_rows, 1)
        self.add_to_schedule_btn = QPushButton("Add selected")
        self.add_to_schedule_btn.clicked.connect(
            self._add_selected_resources_to_schedule
        )
        self.add_filtered_btn = QPushButton("Add all filtered")
        self.add_filtered_btn.clicked.connect(self._add_filtered_resources_to_schedule)
        self.add_selected_resource_action = QAction("Add selected", self)
        self.add_selected_resource_action.triggered.connect(
            self._add_selected_resources_to_schedule
        )
        self.add_filtered_resource_action = QAction("Add all filtered", self)
        self.add_filtered_resource_action.triggered.connect(
            self._add_filtered_resources_to_schedule
        )
        self.add_to_schedule_default_action = self.add_selected_resource_action
        h = QHBoxLayout()
        self.library_destination_label = NaturalWrapLabel(
            "Copies schedule rows; library originals remain saved."
        )
        h.addWidget(self.library_destination_label, 1)
        h.addWidget(self.add_filtered_btn)
        h.addWidget(self.add_to_schedule_btn)
        layout.addLayout(h)
        self.resource_set_combo.currentIndexChanged.connect(
            self._on_resource_set_changed
        )
        self.resource_search.textChanged.connect(self._refresh_resources_table)
        self.resource_sort.currentIndexChanged.connect(self._refresh_resources_table)
        self._content_stack.addWidget(page)

    def _queue(self, kind, function, args, callback, *, replace=False):
        if self._closed:
            return False
        worker = self._job_workers.get(kind)
        if worker is None:
            worker = self._job_workers[kind] = SourceSaveWorker(self, isolated=True)
        if worker.busy:
            if replace:
                self._queued_jobs[kind] = (function, args, callback)
            else:
                self.save_status.setText(
                    "An operation is already in progress. Please wait."
                )
            return False

        def done(result, error):
            if self._closed:
                return
            callback(result, error)
            pending = self._queued_jobs.pop(kind, None)
            if pending:
                self._queue(kind, *pending, replace=True)

        return worker.submit(function, args, done)

    def _close_jobs(self, *_):
        self._closed = True
        for worker in self._job_workers.values():
            worker.close()

    def _clear_row_count(self, count):
        if count != 0:
            raise ValueError("Canonical drafts are appended through _add_row")
        self._drafts.clear()
        self._draft_keys.clear()
        self._model_revision += 1
        self._queue_render()

    def _load(self):
        self._read_generation += 1
        generation = self._read_generation
        captured = self._net_draft_signature()
        initial = not self._loaded_once
        self.save_status.setText("Loading schedules…")

        def done(result, error):
            if generation != self._read_generation:
                return
            if error:
                self.save_status.setText(f"Could not load schedules: {error}")
                return
            may_replace = captured == self._net_draft_signature() and not self._dirty
            self._source_catalog = deepcopy(result["sources"])
            self._active_snapshot = deepcopy(result["active"])
            self.operating_groups = deepcopy(result["groups"])
            self.device_profiles = deepcopy(result["devices"])
            self.operating_profiles = deepcopy(result["models"])
            if initial and may_replace:
                preferred = str(
                    result["settings"].get(
                        SELECTED_HF_NET_SOURCE_SET_KEY, LIVE_SOURCE_SET_ID
                    )
                )
                self.settings._data[SELECTED_HF_NET_SOURCE_SET_KEY] = preferred
            self._refresh_freqplanner_source_combo()
            self._loaded_once = True
            self._initial_load_complete = True
            if initial and may_replace:
                index = self.schedule_source_combo.findData(preferred)
                self.schedule_source_combo.blockSignals(True)
                self.schedule_source_combo.setCurrentIndex(max(0, index))
                self.schedule_source_combo.blockSignals(False)
                self._editing_freqplanner_source_id = (
                    self._selected_freqplanner_source_id()
                )
            if may_replace:
                self._load_selected_freqplanner_source_now()
            self._refresh_save_button_state()

        self._queue(
            "read",
            io.read_workspace,
            (Path(self.settings.config_dir), False),
            done,
            replace=True,
        )
        self._load_library()

    def on_tab_activated(self):
        if self._destination_request is not None:
            return
        if not self._loaded_once:
            self._load()
        elif self._pending_sop_conflict_refresh:
            self._schedule_net_sop_conflict_refresh(force=True)

    def on_settings_saved(self):
        self._load()

    def _setup_clock_timer(self):
        self._update_clock_labels()

    def _update_clock_labels(self):
        if hasattr(self, "time_toggle_btn"):
            self.time_toggle_btn.setText(
                "Times: Local" if self._show_local else "Times: UTC"
            )

    def _refresh_schedule_target_catalogs(self):
        pass

    def _refresh_schedule_target_widgets(self):
        self._queue_render()

    def _resize_table_columns(self):
        pass

    def _apply_schedule_table_height_hints(self):
        pass

    def _update_net_responsive_layout(self):
        pass

    def _queue_net_geometry_refresh(self):
        self._queue_render()

    def _apply_theme(self):
        if not hasattr(self, "save_btn"):
            return
        theme = resolve_theme(self.settings)
        for name in (
            "help_btn",
            "time_toggle_btn",
            "source_actions_btn",
            "add_btn",
            "add_hf_net_btn",
            "library_btn",
            "more_btn",
            "move_to_resources_btn",
            "del_btn",
            "manage_resources_btn",
            "edit_resource_btn",
            "delete_resource_btn",
            "add_filtered_btn",
            "add_to_schedule_btn",
            "sort_direction",
        ):
            getattr(self, name).setStyleSheet(button_style("muted", theme))
        self._refresh_save_button_state(theme)

    def _source_name_changed(self, *_):
        self.schedule_source_combo.setToolTip(self.schedule_source_combo.currentText())
        if self._loaded_once and self._source_name_is_edited():
            self._set_dirty(True)
        elif hasattr(self, "save_btn"):
            self._refresh_save_button_state()

    def _source_name_is_edited(self):
        record = self._selected_freqplanner_source_row()
        baseline = (
            str(record.get("choice_label") or record.get("name") or "")
            if record
            else "Active Net Schedule"
        )
        return self.schedule_source_combo.currentText().strip() != baseline.strip()

    def _mark_dirty(self, *_):
        super()._mark_dirty()
        if self._source_name_is_edited():
            self._set_dirty(True)

    def _selected_freqplanner_source_row(self):
        source_id = self._selected_freqplanner_source_id()
        return next(
            (deepcopy(r) for r in self._source_catalog if r.get("id") == source_id),
            None,
        )

    def _refresh_freqplanner_source_combo(self):
        selected = self._selected_freqplanner_source_id()
        if not self._loaded_once:
            selected = str(
                self.settings.get(SELECTED_HF_NET_SOURCE_SET_KEY, LIVE_SOURCE_SET_ID)
            )
        current = self.schedule_source_combo.currentText()
        new_draft = self._loaded_once and self.schedule_source_combo.currentIndex() < 0
        self.schedule_source_combo.blockSignals(True)
        self.schedule_source_combo.clear()
        self.schedule_source_combo.addItem("Active Net Schedule", LIVE_SOURCE_SET_ID)
        for r in self._source_catalog:
            self.schedule_source_combo.addItem(
                str(r.get("choice_label") or r["name"]), r["id"]
            )
        index = self.schedule_source_combo.findData(selected)
        self.schedule_source_combo.setCurrentIndex(max(0, index))
        if new_draft:
            self.schedule_source_combo.setCurrentIndex(-1)
        if (self._dirty or new_draft) and current:
            self.schedule_source_combo.setEditText(current)
        self.schedule_source_combo.blockSignals(False)
        self._update_source_action_state()
        self._update_source_usage_label()

    def _update_source_usage_label(self):
        source_id = self._selected_freqplanner_source_id()
        self.source_usage_label.setText(
            self._usage_cache.get(source_id, "Plan/radio usage not checked yet.")
        )

        def done(result, error):
            if error:
                text = "Plan/radio usage unavailable: " + str(error)
            else:
                text = str(result.get("text") or "Not used by a saved plan yet.")
            self._usage_cache[source_id] = text
            if source_id == self._selected_freqplanner_source_id():
                self.source_usage_label.setText(text)

        self._queue(
            "usage",
            io.read_usage,
            (Path(self.settings.config_dir), source_id),
            done,
            replace=True,
        )

    def _remember(self, key, value):
        self.settings._data[key] = deepcopy(value)
        self._queue(
            "choice:" + key,
            io.remember_choice,
            (Path(self.settings.config_dir), key, value),
            lambda r, e: (
                self.save_status.setText("Preference could not be saved: " + str(e))
                if e
                else None
            ),
            replace=True,
        )

    def _on_freqplanner_source_selected(self, *_):
        if not self._loaded_once:
            return
        chosen = str(self.schedule_source_combo.currentData() or LIVE_SOURCE_SET_ID)
        previous = str(
            getattr(self, "_editing_freqplanner_source_id", LIVE_SOURCE_SET_ID)
        )
        if chosen != previous and not self._confirm_discard_unsaved_source_load():
            self.schedule_source_combo.blockSignals(True)
            self.schedule_source_combo.setCurrentIndex(
                max(0, self.schedule_source_combo.findData(previous))
            )
            self.schedule_source_combo.blockSignals(False)
            return
        self._editing_freqplanner_source_id = chosen
        self._model_revision += 1
        self._remember(SELECTED_HF_NET_SOURCE_SET_KEY, chosen)
        self._load_selected_freqplanner_source_now()
        self._update_source_usage_label()
        self._update_source_action_state()

    def _load_selected_freqplanner_source_now(self):
        source = self._selected_freqplanner_source_row()
        self._load_source_rows_into_table(
            source.get("rows", []) if source else self._active_snapshot
        )

    def _load_source_rows_into_table(self, rows, *, refresh_directory=True):
        adopted = deepcopy([r for r in rows if isinstance(r, dict)])
        same_source = self._rendered_source_id == self._selected_freqplanner_source_id()
        retain = (
            same_source
            and len(adopted) == len(self._drafts)
            and all(
                net_source_identity(a) == net_source_identity(b)
                for a, b in zip(adopted, self._drafts)
            )
        )
        self._drafts = adopted
        if not retain:
            self._draft_keys = [uuid.uuid4().hex for _ in adopted]
        self._rendered_source_id = self._selected_freqplanner_source_id()
        self._saved_drafts = deepcopy(self._drafts)
        self._raw_rows = deepcopy(self._drafts)
        self._saved_rows_signature = self._rows_signature(self._drafts)
        self._model_revision += 1
        self._net_name_history = sorted({str(r.get("net_name") or "") for r in rows})
        self._set_dirty(False)
        self._render_schedule()
        self._schedule_net_sop_conflict_refresh(force=True)
        if refresh_directory:
            self._refresh_directory_subscription_status()

    def _add_row(self, row_data=None, *, row_index=None):
        value = deepcopy(row_data or {})
        if row_index is None:
            self._drafts.append(value)
            self._draft_keys.append(uuid.uuid4().hex)
        else:
            self._drafts[row_index] = value
        self._model_revision += 1
        self._queue_render()

    def draft_rows(self):
        return deepcopy(self._drafts)

    def _collect_rows(self):
        return validate_hf_net_rows(self._drafts)

    def _collect_rows_by_ui_index(self, rows_override=None):
        rows = self._drafts if rows_override is None else rows_override
        validated = iter(validate_hf_net_rows(rows))
        return {
            i: next(validated)
            for i, row in enumerate(rows)
            if any(
                str(row.get(k) or "").strip()
                for k in (
                    "day_utc",
                    "band",
                    "frequency",
                    "start_utc",
                    "end_utc",
                    "net_name",
                )
            )
        }

    def _net_editor_row(self, index):
        return deepcopy(self._drafts[index])

    def _net_draft_signature(self):
        return json.dumps(
            (
                self._selected_freqplanner_source_id(),
                self.schedule_source_combo.currentText(),
                self._model_revision,
                self._show_local,
                self._draft_keys,
                self._drafts,
            ),
            sort_keys=True,
            default=str,
        )

    def review_editor_snapshot(self):
        return self._net_draft_signature(), bool(self._dirty)

    def _queue_render(self):
        if self._render_pending or not hasattr(self, "schedule_rows"):
            return
        self._render_pending = True
        QTimer.singleShot(0, self._render_schedule)

    def _render_schedule(self):
        self._render_pending = False
        if self._closed:
            return
        devices = {r.get("id"): r.get("name") for r in self.device_profiles}
        models = {r.get("id"): r.get("name") for r in self.operating_profiles}
        rows = []
        for key, raw in zip(self._draft_keys, self._drafts):
            view = self._to_view_row(raw)
            scope = raw.get("target_scope", "station")
            target = (
                (
                    "Radio: "
                    + str(
                        devices.get(raw.get("target_device_profile_id"))
                        or f"Missing #{raw.get('target_device_profile_id')}"
                    )
                )
                if scope == "device_profile"
                else (
                    (
                        "Model: "
                        + str(
                            models.get(raw.get("target_operating_profile_id"))
                            or f"Missing #{raw.get('target_operating_profile_id')}"
                        )
                    )
                    if scope == "operating_profile"
                    else "Station"
                )
            )
            flags = [
                str(raw.get("group_name") or ""),
                str(raw.get("recurrence") or "Weekly"),
            ]
            if raw.get("month_weeks"):
                flags.append("Weeks " + str(raw["month_weeks"]))
            if str(raw.get("recurrence")) == "Bi-Weekly":
                try:
                    flags.append(
                        "Odd ISO weeks"
                        if int(raw.get("biweekly_offset_weeks") or 0) % 2
                        else "Even ISO weeks"
                    )
                except (ValueError, TypeError, OverflowError):
                    flags.append("Alternating week needs review")
            if str(raw.get("early_checkin") or "0") != "0":
                flags.append("Check in " + str(raw["early_checkin"]) + " min early")
            if raw.get("auto_tune") is False:
                flags.append("Auto-tune off")
            if raw.get("fldigi_mode"):
                flags.append("FLDigi " + str(raw["fldigi_mode"]))
            warning = ""
            if not str(raw.get("frequency") or "").strip():
                warning = "Frequency required before saving. Choose Edit."
            if key in getattr(self, "_conflict_row_keys", set()):
                warning = "Conflicts with active SOP. Review Net/SOP priority."
            rows.append(
                dict(
                    key=key,
                    title=str(raw.get("net_name") or "Unfinished net"),
                    when=f"{view.get('day_utc','')} {view.get('start_utc','')}–{view.get('end_utc','')}",
                    where=f"{raw.get('frequency','')} MHz · {raw.get('band','')} · {raw.get('mode','')}",
                    target=target,
                    detail=" · ".join(x for x in flags if x),
                    warning=warning,
                    actions=(
                        SummaryAction("edit", "Edit…"),
                        SummaryAction("tuning", "Tuning…", "muted"),
                    ),
                )
            )
        self.schedule_rows.set_rows(rows)
        self._update_delete_button_state()

    def _activate_key(self, key):
        if key in self._draft_keys:
            self._run_net_editor(self._draft_keys.index(key))

    def _row_action(self, key, action):
        if key not in self._draft_keys:
            return
        index = self._draft_keys.index(key)
        if action == "edit":
            self._run_net_editor(index)
        elif action == "tuning":
            self._open_fldigi_tuning_editor(index)

    def _checked_schedule_row_indexes(self):
        selected = self.schedule_rows.selected_keys()
        return [i for i, key in enumerate(self._draft_keys) if key in selected]

    def _has_delete_selection(self):
        return bool(self._checked_schedule_row_indexes())

    def _update_delete_button_state(self):
        if not hasattr(self, "schedule_rows"):
            return
        count = len(self._checked_schedule_row_indexes())
        self.del_btn.setEnabled(bool(count))
        self.move_to_resources_btn.setEnabled(bool(count))
        self.view_edit_btn.setEnabled(count == 1)
        self.schedule_count.setText(f"{len(self._drafts)} nets · {count} selected")

    def _open_selected_net_editor(self, row=None):
        if isinstance(row, bool):
            row = None
        if row is None:
            checked = self._checked_schedule_row_indexes()
            if len(checked) > 1:
                QMessageBox.information(
                    self, "Edit net", "Select exactly one net row to edit."
                )
                return
            key = self.schedule_rows.current_key()
            row = (
                checked[0]
                if checked
                else self._draft_keys.index(key) if key in self._draft_keys else -1
            )
        if 0 <= row < len(self._drafts):
            self._run_net_editor(row)

    def _run_net_editor(self, index):
        from freqinout.gui.net_schedule_editor import NetScheduleEditor

        source = deepcopy(self._drafts[index]) if index is not None else {}
        key = self._draft_keys[index] if index is not None else None
        signature = self._net_draft_signature()
        options = self._net_editor_options()
        options["js8_applicable"] = not bool(source.get("primary_js8call_group"))
        dialog = NetScheduleEditor(
            source, options, self, theme=resolve_theme(self.settings)
        )
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            patch = dialog.patch()
        finally:
            dialog.deleteLater()
        if not patch:
            return
        if signature != self._net_draft_signature():
            QMessageBox.warning(
                self,
                "Schedule changed",
                "The schedule changed while the editor was open. Reopen the row and try again.",
            )
            return
        value = dict(source, **patch)
        if (
            any(
                k in patch and patch[k] != source.get(k)
                for k in ("group_name", "band", "mode", "frequency")
            )
            and "operating_group_frequency_key" not in patch
        ):
            value["operating_group_frequency_key"] = ""
        if key is None:
            self._drafts.append(value)
            self._draft_keys.append(uuid.uuid4().hex)
            key = self._draft_keys[-1]
        else:
            self._drafts[self._draft_keys.index(key)] = value
        self._model_revision += 1
        self._mark_dirty()
        self._render_schedule()
        self.schedule_rows.set_current_key(key, reveal=True)
        self.row_staging_label.setText(
            "Row changes are ready. Choose Save Schedule to apply them."
        )
        self.row_staging_label.show()

    def _open_fldigi_tuning_editor(self, index):
        key = self._draft_keys[index]
        signature = self._net_draft_signature()
        dialog = FldigiTuningDialog(
            str(self._drafts[index].get("fldigi_tuning_json") or "{}"),
            self,
            settings=self.settings,
        )
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            value = dialog.result_json
        finally:
            dialog.deleteLater()
        if signature != self._net_draft_signature():
            QMessageBox.warning(
                self,
                "Schedule changed",
                "Reopen tuning after reviewing the changed schedule.",
            )
            return
        self._drafts[self._draft_keys.index(key)]["fldigi_tuning_json"] = value
        self._model_revision += 1
        self._mark_dirty()
        self._render_schedule()

    def _delete_rows(self):
        selected = self.schedule_rows.selected_keys()
        if not selected:
            return
        keep = [
            (key, row)
            for key, row in zip(self._draft_keys, self._drafts)
            if key not in selected
        ]
        self._draft_keys = [key for key, row in keep]
        self._drafts = [row for key, row in keep]
        self._model_revision += 1
        self._mark_dirty()
        self._render_schedule()

    def _toggle_time_view(self):
        self._show_local = not self._show_local
        self._update_clock_labels()
        self._render_schedule()

    def _paint_net_sop_conflicts(self, rows, signatures):
        self._conflict_row_keys = set()
        from freqinout.core.sop_manager import SOPManager

        net_row_signature = SOPManager._net_row_signature
        for key, row in zip(self._draft_keys, self._drafts):
            if net_row_signature(self._strip_internal_row(row)) in signatures:
                self._conflict_row_keys.add(key)
        self._queue_render()

    def _refresh_save_button_state(self, theme=None):
        if not hasattr(self, "save_status"):
            return
        theme = theme or resolve_theme(self.settings)
        busy = self._source_save_worker.busy or self._pending_source_save is not None
        self.save_btn.setEnabled(self._loaded_once and not busy)
        self.save_btn.setStyleSheet(
            button_style("primary" if self._dirty else "muted", theme)
        )
        self.save_btn.setToolTip(
            "Save the whole schedule, including rows on other pages. Existing revision and radio-conflict checks run before commit."
        )
        self.save_status.setText(
            "Checking and saving…"
            if busy
            else (
                "Unsaved changes"
                if self._dirty
                else "Saved" if self._loaded_once else "Loading…"
            )
        )
        if (
            self._loaded_once
            and not busy
            and self._net_conflict_status == "unavailable"
        ):
            self.save_status.setText(
                self.save_status.text()
                + " · Priority preview unavailable; Save will recheck."
            )
        if self._blocking_net_sop_conflict_count:
            self.save_status.setText(
                f"{self._blocking_net_sop_conflict_count} Net/SOP conflict(s) need priority review. "
                + self.save_status.text()
            )

    def _on_active_source_save_committed(self, result, error):
        if error:
            self._finish_source_save_error(
                "Save Failed", f"Could not save active HF Net schedule:\n{error}"
            )
            return
        if self._pending_source_save is None:
            return
        rows, updated = result
        name = self._pending_source_save.get("name", "Active Net Schedule")
        self._set_source_save_busy(False)
        self.settings._data["net_schedule"] = deepcopy(rows)
        self._load_source_rows_into_table(rows, refresh_directory=False)
        self._pending_source_save = None
        self._complete_source_save_notification(
            {"name": name}, rows, updated, "", active=True
        )

    def _complete_source_save_notification(
        self, saved, rows, updated, warning, *, active=False
    ):
        # Keep the guarded commit owner and its results; presentation adoption is model-only.
        source_id = str(saved.get("id") or "")
        if source_id:
            record = deepcopy(saved)
            record["rows"] = deepcopy(rows)
            self._source_catalog = [
                r for r in self._source_catalog if r.get("id") != source_id
            ] + [record]
        super()._complete_source_save_notification(
            saved, rows, updated, warning, active=active
        )
        self._refresh_save_button_state()

    def _refresh_directory_subscription_status(self):
        signature = self._net_draft_signature()
        rows = deepcopy(self._drafts)

        def done(result, error):
            if signature != self._net_draft_signature():
                return
            self.subscription_status_label.setText(
                "Directory status unavailable: " + str(error)
                if error
                else result["text"]
            )
            self.subscription_status_label.setVisible(bool(error or result["visible"]))

        self._queue(
            "directory-status",
            io.directory_status,
            (self._db_path(), rows),
            done,
            replace=True,
        )

    def _show_library(self, show):
        self._content_stack.setCurrentIndex(1 if show else 0)
        self.header_title_label.setText(
            "<h3>Net Row Library</h3>" if show else "<h3>HF Net Schedule</h3>"
        )
        for widget in (
            self._schedule_context,
            self._schedule_actions,
            self.source_usage_label,
            self._schedule_footer,
        ):
            widget.setVisible(not show)
        self.row_staging_label.setVisible(
            not show and bool(self.row_staging_label.text())
        )
        self.subscription_status_label.setVisible(
            not show and bool(self.subscription_status_label.text())
        )
        if show:
            name = (
                self._current_freqplanner_source_name().strip()
                or "New unnamed schedule"
            )
            state = "Unsaved draft retained" if self._dirty else "Schedule retained"
            self.library_destination_label.setText(
                f"Add to {name} · {state}. Library originals remain saved."
            )
            self._refresh_resources_table()

    def _clear_library_selection(self):
        self._resource_selected.clear()
        self._update_resource_action_state()

    @staticmethod
    def _library_timing_warning(row):
        review = row.get("_time_review") or {}
        if review.get("status") == "needs_review":
            return "Timing needs confirmation · See Details."
        calendar = review.get("calendar") or {}
        if calendar and calendar.get("timezone") != "UTC":
            return "Source uses local time · Review the UTC snapshot in Details."
        return ""

    def _library_selection_changed(self):
        shown = {str(r.get("id")) for r in self._resource_view_rows}
        self._resource_selected.difference_update(shown)
        self._resource_selected.update(
            str(k) for k in self.library_rows.selected_keys()
        )
        self._update_resource_action_state()

    def _library_action(self, key, action):
        record = next(
            (r for r in self._resource_rows if str(r.get("id")) == str(key)), None
        )
        if not record:
            return
        if action == "details":
            detail = "\n".join(
                f'{label}: {record.get(field, "")}'
                for label, field in zip(
                    (
                        "Source",
                        "Library",
                        "Day",
                        "Recurrence",
                        "Weeks",
                        "Group",
                        "Mode",
                        "Band",
                        "Frequency",
                        "Start UTC",
                        "End UTC",
                        "Early check-in",
                        "FLDigi mode",
                        "Offset",
                        "Net name",
                        "Coverage",
                        "Comment",
                        "Updated UTC",
                        "FLDigi tuning",
                    ),
                    self._sort_fields,
                )
            )
            summary = f"{record.get('resource_set','')} · {record.get('day_utc','')} {record.get('start_utc','')}–{record.get('end_utc','')} UTC\n{record.get('frequency','')} MHz · {record.get('mode','')}"
            review = record.get("_time_review")
            if review:
                summary += "\n\nPublished timing\n" + str(review.get("note") or "")
                calendar = review.get("calendar")
                if calendar:
                    days = ", ".join(
                        (
                            "Monday",
                            "Tuesday",
                            "Wednesday",
                            "Thursday",
                            "Friday",
                            "Saturday",
                            "Sunday",
                        )[day]
                        for day in calendar["weekdays"]
                    )
                    summary += (
                        f"\nSource: {days} {calendar['start']} · {calendar['timezone']}"
                    )
                    if calendar.get("month_weeks"):
                        summary += "\nLocal monthly occurrences: " + ", ".join(
                            map(str, calendar["month_weeks"])
                        )
                    starts = [
                        datetime.datetime.fromisoformat(value).strftime(
                            "%a %d %b %H:%M UTC"
                        )
                        for value in review.get("next_utc") or []
                    ]
                    summary += "\n\nNext source-calendar starts (UTC):\n" + "\n".join(
                        starts or ["None in the review window."]
                    )
                summary += "\n\nSaved HF plans use the listed UTC snapshots and do not automatically follow the source-local calendar."
                detail += (
                    "\n\nPublished timing\n"
                    + str(review.get("note") or "")
                    + "\n"
                    + "\n".join(review.get("source_urls") or [])
                )
            self._show_library_details(
                str(record.get("net_name") or "Library row"), summary, detail
            )

    def _show_library_details(self, title, summary, details):
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setIcon(QMessageBox.Information)
        box.setTextFormat(Qt.PlainText)
        box.setText(summary)
        box.setDetailedText(details)
        try:
            box.exec()
        finally:
            box.deleteLater()

    def _refresh_resources_table(self, *_):
        if not hasattr(self, "library_rows"):
            return
        source = str(self.resource_set_combo.currentData() or "All")
        term = self.resource_search.text().strip().lower()
        rows = [
            r
            for r in self._resource_rows
            if (source == "All" or r.get("resource_set") == source)
            and self._resource_matches_search(r, term)
        ]
        field = self.resource_sort.currentData() or "net_name"
        reverse = self.sort_direction.isChecked()
        self.sort_direction.setText("Descending" if reverse else "Ascending")
        rows = sorted(
            rows,
            key=lambda r: (str(r.get(field) or "").casefold(), int(r.get("id") or 0)),
            reverse=reverse,
        )
        self._resource_view_rows = rows
        summaries = []
        for r in rows:
            summaries.append(
                dict(
                    key=str(r.get("id")),
                    title=str(r.get("net_name") or "Unnamed library row"),
                    when=f"{r.get('day_utc','')} {r.get('start_utc','')}–{r.get('end_utc','')} UTC",
                    where=f"{r.get('frequency','')} MHz · {r.get('band','')} · {r.get('mode','')}",
                    target="Source: "
                    + self._resource_source_label(str(r.get("source_type") or "")),
                    detail=" · ".join(
                        str(r.get(k) or "")
                        for k in (
                            "resource_set",
                            "group_name",
                            "recurrence",
                            "coverage",
                            "comment",
                        )
                        if r.get(k)
                    ),
                    warning=self._library_timing_warning(r),
                    actions=(SummaryAction("details", "Details…", "muted"),),
                )
            )
        old = self.library_rows.blockSignals(True)
        self.library_rows.set_rows(summaries)
        self.library_rows.set_selected_keys(self._resource_selected)
        self.library_rows.blockSignals(old)
        self._update_resource_action_state()

    def _update_resource_action_state(self):
        if not hasattr(self, "library_rows"):
            return
        count = len(self._selected_resource_rows())
        matches = len(self._resource_view_rows)
        self.library_rows.set_external_selection_count(count)
        self.edit_resource_btn.setEnabled(count == 1)
        self.delete_resource_btn.setEnabled(bool(count))
        self.add_to_schedule_btn.setEnabled(bool(count))
        self.add_filtered_btn.setEnabled(bool(matches))
        self.add_to_schedule_btn.setText(f"Add {count} selected")
        self.add_filtered_btn.setText(f"Add all {matches} filtered")
        self.resources_count_label.setText(
            f"{matches} matches / {len(self._resource_rows)} total · {count} selected across all pages"
        )
        self.add_selected_resource_action.setEnabled(bool(count))
        self.add_filtered_resource_action.setEnabled(bool(matches))
        self.manage_export_new_action.setEnabled(
            bool(
                self._resource_rows_for_set(
                    str(self.resource_set_combo.currentData() or "All")
                )
            )
        )

    def _selected_resource_rows(self):
        field = self.resource_sort.currentData() or "net_name"
        rows = [
            deepcopy(r)
            for r in self._resource_rows
            if str(r.get("id")) in self._resource_selected
        ]
        return sorted(
            rows,
            key=lambda r: (str(r.get(field) or "").casefold(), int(r.get("id") or 0)),
            reverse=self.sort_direction.isChecked(),
        )

    def _highlight_resource_candidates(self, resources):
        self._resource_selected = {str(r.get("id")) for r in resources if r.get("id")}
        self._show_library(True)
        self._refresh_resources_table()
        if self._resource_selected:
            self.library_rows.set_current_key(
                next(iter(self._resource_selected)), reveal=True
            )

    def _on_resource_set_changed(self):
        self._remember(
            "net_resources_selected_set", self.resource_set_combo.currentData() or "All"
        )
        self._refresh_resources_table()

    def _on_new_freqplanner_source_clicked(self):
        if not self._confirm_discard_unsaved_source_load():
            return
        name = self.schedule_source_combo.currentText()
        if (
            self.schedule_source_combo.currentIndex() >= 0
            and name
            == self.schedule_source_combo.itemText(
                self.schedule_source_combo.currentIndex()
            )
        ):
            name = ""
        self._editing_freqplanner_source_id = LIVE_SOURCE_SET_ID
        self.schedule_source_combo.blockSignals(True)
        self.schedule_source_combo.setCurrentIndex(-1)
        self.schedule_source_combo.setEditText(name)
        self.schedule_source_combo.blockSignals(False)
        self._remember(SELECTED_HF_NET_SOURCE_SET_KEY, LIVE_SOURCE_SET_ID)
        self._load_source_rows_into_table([])
        self.schedule_source_combo.lineEdit().setPlaceholderText(
            "New HF Net schedule name"
        )
        self.schedule_source_combo.setFocus()
        self._update_source_action_state()

    def _on_rename_freqplanner_source_clicked(self):
        record = self._selected_freqplanner_source_row()
        if not record:
            QMessageBox.information(
                self,
                "Rename Schedule",
                "Select a saved HF Net schedule before renaming.",
            )
            return
        name = self._current_freqplanner_source_name().strip()
        if not name or name == record.get("name"):
            QMessageBox.information(
                self,
                "Rename Schedule",
                "Type the new schedule name, then choose Rename Schedule.",
            )
            return

        def done(result, error):
            if error:
                QMessageBox.warning(self, "Rename Failed", str(error))
                return
            self._source_catalog = [
                dict(r, name=name) if r.get("id") == record["id"] else r
                for r in self._source_catalog
            ]
            self._refresh_freqplanner_source_combo()
            self._refresh_freq_planner()

        self._queue(
            "source-write",
            io.source_action,
            (Path(self.settings.config_dir), "rename", record["id"], name),
            done,
        )

    def _on_delete_freqplanner_source_clicked(self):
        record = self._selected_freqplanner_source_row()
        if not record:
            QMessageBox.information(
                self, "Schedule unavailable", "Select a saved named schedule to delete."
            )
            return
        if (
            QMessageBox.question(
                self,
                "Delete HF Net Schedule",
                f"Delete '{record['name']}'? The active HF Net schedule is retained.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return

        def done(result, error):
            if error:
                QMessageBox.warning(self, "Delete Failed", str(error))
                return
            self._source_catalog = [
                r for r in self._source_catalog if r.get("id") != record["id"]
            ]
            self._editing_freqplanner_source_id = LIVE_SOURCE_SET_ID
            self.schedule_source_combo.blockSignals(True)
            self.schedule_source_combo.setCurrentIndex(0)
            self.schedule_source_combo.blockSignals(False)
            self._refresh_freqplanner_source_combo()
            self._load_selected_freqplanner_source_now()
            self._refresh_freq_planner()

        self._queue(
            "source-write",
            io.source_action,
            (Path(self.settings.config_dir), "delete", record["id"]),
            done,
        )

    def _open_net_sop_policy_manager(self):
        from freqinout.gui.hf_net_policy_dialog import HfNetPolicyDialog

        dialog = HfNetPolicyDialog(Path(self.settings.config_dir), self)
        dialog.policiesChanged.connect(self._notify_sop_data_changed)
        dialog.policiesChanged.connect(
            lambda: self._schedule_net_sop_conflict_refresh(force=True)
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def open_hf_net_subscription(self, session_keys=()):
        from freqinout.gui.hf_net_subscription_dialog import HfNetSubscriptionDialog
        from freqinout.core.resource_catalog_store import ResourceCatalogStore

        dialog = HfNetSubscriptionDialog(
            ResourceCatalogStore(self._db_path()),
            self.settings,
            self,
            initial_session_keys=session_keys,
        )
        try:
            if dialog.exec() != QDialog.Accepted or dialog.selection is None:
                return
            selection = dialog.selection
        finally:
            dialog.deleteLater()
        self._add_hf_subscription_draft(
            None,
            selection.destination_id,
            selection.destination_name,
            selection.session_keys,
        )

    def _add_hf_subscription_draft(
        self, _store, destination_id, destination_name, session_keys
    ):
        if destination_id == LIVE_SOURCE_SET_ID:
            return
        index = self.schedule_source_combo.findData(destination_id)
        if index < 0:
            QMessageBox.warning(
                self,
                "Add HF Net",
                "The selected named schedule is no longer available. Refresh and choose it again.",
            )
            return
        self.schedule_source_combo.setCurrentIndex(index)
        if self._selected_freqplanner_source_id() != destination_id:
            return
        signature = self._net_draft_signature()
        self.row_staging_label.setText("Preparing the selected directory meetings…")
        self.row_staging_label.show()

        def done(drafts, error):
            if signature != self._net_draft_signature():
                self.row_staging_label.setText(
                    "The draft changed during preparation. Choose Add HF Net again; no rows were added."
                )
                return
            if error:
                self.row_staging_label.setText(
                    "Could not prepare meetings: " + str(error)
                )
                return
            existing = {r.get("net_session_key") for r in self._drafts}
            added = 0
            warnings = []
            for item in drafts:
                if item.net_session_key in existing:
                    continue
                self._add_row(dict(item.schedule_row))
                existing.add(item.net_session_key)
                added += 1
                warnings.extend(item.warnings)
            if added:
                self._mark_dirty()
                self._render_schedule()
                self._refresh_directory_subscription_status()
            self.row_staging_label.setText(
                f"{added} meeting(s) added to {destination_name}. Review and Save Schedule."
                + (" " + " ".join(warnings) if warnings else "")
            )

        self._queue(
            "directory-add",
            io.subscription_drafts,
            (self._db_path(), tuple(session_keys)),
            done,
        )

    def _set_source_save_busy(self, busy):
        controls = (
            self.save_btn,
            self.schedule_source_combo,
            self.source_actions_btn,
            self.add_btn,
            self.add_hf_net_btn,
            self.del_btn,
            self.move_to_resources_btn,
            self.time_toggle_btn,
            self.library_btn,
            self.more_btn,
            self._content_stack,
        )
        if busy:
            self._summary_busy_states = [
                (w, w.isEnabled()) for w in dict.fromkeys(controls)
            ]
            for widget, _ in self._summary_busy_states:
                widget.setEnabled(False)
        else:
            for widget, enabled in getattr(self, "_summary_busy_states", []):
                widget.setEnabled(enabled)
            self._summary_busy_states = []
            self._update_delete_button_state()
        self._refresh_save_button_state()

    def _complete_plan_source_load(self, result):
        # The inherited source reader and navigation generation guard remain authoritative.
        pending = self._destination_request
        if (
            pending
            and result.get("generation") == self._destination_generation
            and result.get("request_id") == pending.get("request_id")
            and result.get("ok")
        ):
            self._source_catalog = deepcopy(result.get("catalog", []))
            self.device_profiles = deepcopy(result.get("device_profiles", []))
            self.operating_profiles = deepcopy(result.get("operating_profiles", []))
            self._loaded_once = True
        super()._complete_plan_source_load(result)

    def focus_plan_destination_target(self, request_id):
        record = self._destination_focus_targets.pop(str(request_id), None)
        if (
            not record
            or record.get("source_id") != self._selected_freqplanner_source_id()
        ):
            return False
        index = self._plan_destination_target_row(self._raw_rows, record.get("target"))
        if index is None or index >= len(self._drafts):
            return False
        self._show_library(False)
        self.schedule_rows.set_current_key(
            self._draft_keys[index], reveal=True, focus=True
        )
        return True

    def focus_source_segment(self, segment):
        raw = getattr(segment, "raw", {}) or {}
        matches = []
        for i, row in enumerate(self._drafts):
            row_id = raw.get("source_row_id")
            key = raw.get("source_key")
            rid = raw.get("resource_id")
            matched = (
                (str(row.get("source_row_id")) == str(row_id))
                if row_id
                else (
                    row.get("source_key") == key
                    if key
                    else (
                        str(row.get("_resource_id") or row.get("resource_id"))
                        == str(rid)
                        if rid
                        else False
                    )
                )
            )
            if matched:
                matches.append(i)
        if len(matches) != 1:
            return False
        self._show_library(False)
        self.schedule_rows.set_current_key(
            self._draft_keys[matches[0]], reveal=True, focus=True
        )
        return True

    def focus_live_source_row(self, raw):
        from types import SimpleNamespace

        row_id = raw.get("source_row_id")
        if not row_id:
            try:
                row_id = int(str(raw.get("source_key", "")).removeprefix("NET:"))
            except ValueError:
                return "missing"
        expected = raw.get("source_identity")
        if not isinstance(expected, (tuple, list)):
            return "missing"
        if self._selected_freqplanner_source_id() != LIVE_SOURCE_SET_ID:
            self.schedule_source_combo.setCurrentIndex(0)
            if self._selected_freqplanner_source_id() != LIVE_SOURCE_SET_ID:
                return "cancelled"
        matches = [
            i
            for i, r in enumerate(self._drafts)
            if str(r.get("source_row_id")) == str(row_id)
        ]
        if len(matches) != 1:
            return "missing"
        if tuple(net_source_identity(self._drafts[matches[0]])) != tuple(expected):
            return "draft_changed" if self._dirty else "missing"
        return (
            "focused"
            if self.focus_source_segment(
                SimpleNamespace(raw=dict(raw, source_row_id=row_id))
            )
            else "missing"
        )

    def _ui_row_is_empty(self, index):
        r = self._drafts[index]
        return not any(
            r.get(k)
            for k in (
                "day_utc",
                "band",
                "frequency",
                "start_utc",
                "end_utc",
                "net_name",
            )
        )

    def _load_library(self):
        self._library_generation += 1
        generation = self._library_generation

        def done(rows, error):
            if generation != self._library_generation:
                return
            if error:
                self.net_resources_hint.setText(
                    "Row library unavailable: " + str(error)
                )
                self.net_resources_hint.show()
                return
            self._publish_library(rows)

        self._queue(
            "library-read",
            io.read_library,
            (Path(self.settings.config_dir),),
            done,
            replace=True,
        )

    def _publish_library(self, rows):
        self._resource_rows = deepcopy(rows)
        ids = {str(r.get("id")) for r in rows}
        self._resource_selected.intersection_update(ids)
        self._refresh_resource_set_combo()
        self._refresh_resources_table()

    def _library_write(self, action, rows, *, path=None, import_mode="merge"):
        self._library_generation += 1
        source = self.resource_set_combo.currentData() or "All"

        def execute(root, action, rows, source, path, mode):
            return io.library_mutation(
                root, action, rows, source, path=path, import_mode=mode
            )

        def done(result, error):
            if error:
                QMessageBox.warning(self, "Library operation failed", str(error))
                return
            self._publish_library(result["rows"])
            self.net_resources_hint.setText(
                f"Library updated: {result['count']} added/saved, {result['updated']} updated, {result['removed']} removed. The HF schedule draft is retained."
            )
            self.net_resources_hint.show()
            self._remember("net_resources_selected_set", result["resource_set"])
            index = self.resource_set_combo.findData(result["resource_set"])
            if index >= 0:
                self.resource_set_combo.setCurrentIndex(index)

        self._queue(
            "library-write",
            execute,
            (
                Path(self.settings.config_dir),
                action,
                deepcopy(rows),
                source,
                path,
                import_mode,
            ),
            done,
        )

    def _save_selected_schedule_rows_as_resources(self):
        try:
            by_index = self._collect_rows_by_ui_index()
            rows = [
                by_index[i]
                for i in self._checked_schedule_row_indexes()
                if i in by_index
            ]
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Net Schedule", str(exc))
            return
        if rows:
            self._library_write("copy", rows)

    def _delete_selected_resources(self):
        rows = self._selected_resource_rows()
        if not rows:
            return
        if (
            QMessageBox.question(
                self,
                "Delete Resources",
                f"Delete {len(rows)} selected resource row(s)?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            self._library_write("delete", rows)

    def _edit_selected_resource(self):
        from freqinout.gui.net_schedule_editor import NetScheduleEditor

        rows = self._selected_resource_rows()
        if len(rows) != 1:
            return
        original = rows[0]
        dialog = NetScheduleEditor(
            original,
            self._net_editor_options(),
            self,
            theme=resolve_theme(self.settings),
        )
        dialog.setWindowTitle("Edit library row")
        dialog.use_button.setText("Save library row")
        for label in dialog.findChildren(QLabel):
            if label.text() == "Edit scheduled net":
                label.setText("Edit reusable library row")
            if label.text().startswith("Returns to HF Nets"):
                label.setText(
                    "Updates the reusable library row. The HF Net schedule draft is unchanged."
                )
        page = dialog.stack.widget(0)
        grid = page.layout().itemAt(2).layout()
        set_combo = QComboBox()
        set_combo.setEditable(True)
        set_combo.addItems(
            sorted(
                {str(r.get("resource_set") or "Custom") for r in self._resource_rows}
            )
        )
        set_combo.setCurrentText(str(original.get("resource_set") or "Custom"))
        coverage = QLineEdit(str(original.get("coverage") or ""))
        slot = grid.rowCount()
        dialog._field(grid, (slot, 0), "Library set", set_combo)
        dialog._field(grid, (slot, 1), "Coverage", coverage)
        # Library rows have no target ownership. Preserve the original scope fields,
        # and do not expose an invented radio assignment in this resource editor.
        for control in (dialog.scope, dialog.target):
            control.parentWidget().hide()
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            patch = dialog.patch()
            value = dict(
                original,
                **patch,
                resource_set=set_combo.currentText().strip() or "Custom",
                coverage=coverage.text().strip(),
            )
        finally:
            dialog.deleteLater()
        value["_original"] = deepcopy(original)
        self._library_write("edit", [value])

    def _import_schedule_to_resources(self, *, import_mode="merge", selected_path=None):
        path = (
            selected_path
            if selected_path is not None
            else self._choose_resource_import_file()
        )
        if path is not None:
            self._library_write("import", [], path=Path(path), import_mode=import_mode)

    def _choose_resource_import_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Net Resources", "", "JSON Files (*.json);;All Files (*)"
        )
        return Path(path) if path else None

    def _export_new_resource_file(self):
        source = str(self.resource_set_combo.currentData() or "All")
        rows = self._resource_rows_for_set(source)
        if not rows:
            QMessageBox.information(
                self,
                "Export Net Resources",
                "No rows are available for this resource set.",
            )
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Net Resources",
            "net_resources_" + self._resource_file_slug(source) + ".json",
            "JSON Files (*.json);;All Files (*)",
        )
        if not path:
            return
        self._queue(
            "export",
            io.export_library,
            (Path(self.settings.config_dir), path, source, deepcopy(rows)),
            lambda r, e: (
                QMessageBox.warning(self, "Export failed", str(e))
                if e
                else QMessageBox.information(
                    self, "Exported", "Exported resources to:\n" + r
                )
            ),
        )

    def _export_schedule(self):
        try:
            rows = self._collect_rows()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Net Schedule", str(exc))
            return
        if not rows:
            QMessageBox.information(self, "Export", "No net schedule rows to export.")
            return
        callsign = (
            str(self.settings.get("operator_callsign") or "UNKNOWN").strip().upper()
        )
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Net Schedule",
            callsign + "-net-schedule.json",
            "JSON Files (*.json);;All Files (*)",
        )
        if path:
            self._queue(
                "export",
                io.export_schedule,
                (path, callsign, deepcopy(rows)),
                lambda r, e: (
                    QMessageBox.warning(self, "Export failed", str(e))
                    if e
                    else QMessageBox.information(
                        self, "Exported", "Net schedule exported to:\n" + r
                    )
                ),
            )

    def _add_resources_to_schedule(self, resources, *, origin):
        """Prepare conflicts off-thread, then stage only against the reviewed draft."""
        from freqinout.gui.net_schedule_tab import (
            _net_priority_conflict_preflight,
            _net_priority_policy_save_and_recheck,
        )

        if not resources:
            return
        if any(self._library_timing_warning(row) for row in resources):
            answer = QMessageBox.question(
                self,
                "Review published timing",
                "Some selected sources use local-time recurrence or have timing that needs confirmation. "
                "Details shows the source rule and its upcoming UTC dates.\n\n"
                "Adding uses the listed UTC snapshots. Saved HF plans keep those UTC rules; "
                "they will not automatically follow source-local DST or monthly dates. "
                "Continue so you can review and correct the rows before Save Schedule?",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return
        try:
            active = self._collect_rows()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Net Schedule", str(exc))
            return
        candidates = self._resource_rows_to_schedule_rows(resources)
        duplicates = self._duplicate_conflicts(active, candidates)
        if duplicates:
            QMessageBox.warning(
                self,
                "Duplicate Net Schedule Entries",
                "Add blocked due to duplicate day/time/band/frequency/mode entries.\n\n"
                + "\n".join(duplicates[:20]),
            )
            return
        signature = self._net_draft_signature()
        prospective = [self._strip_internal_row(r) for r in active + candidates]
        self.net_resources_hint.setText("Checking library rows and Net/SOP priority…")
        self.net_resources_hint.show()

        def stage():
            if signature != self._net_draft_signature():
                self.net_resources_hint.setText(
                    "The schedule changed during preparation. Review and choose Add again; no rows were added."
                )
                return
            for row in candidates:
                self._add_row(row)
            self._mark_dirty()
            self._render_schedule()
            self._schedule_net_sop_conflict_refresh(force=True)
            self.net_resources_hint.setText(
                f"Added {len(candidates)} library row(s) from {origin}. Save Schedule when ready."
            )
            self._show_library(False)

        def prepared(result, error):
            if error:
                QMessageBox.warning(self, "Net/SOP Check Unavailable", str(error))
                return
            if signature != self._net_draft_signature():
                stage()
                return
            revision, conflicts, blocking = result
            if not blocking:
                stage()
                return
            lines = [
                self._conflict_summary_line(group)
                for group in self._coalesce_net_sop_conflicts(blocking)[:10]
            ]
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Net/SOP Conflicts Block Add")
            box.setText(
                "Set overlap windows to Net Priority before adding these rows. Approved decisions are saved separately and are temporary during an active HF SOP session."
            )
            box.setInformativeText("\n".join(lines))
            net_all = box.addButton("Set Net Priority for All", QMessageBox.AcceptRole)
            review = box.addButton("Review Each Conflict", QMessageBox.ActionRole)
            deactivate = box.addButton(
                "Deactivate Active HF SOPs", QMessageBox.DestructiveRole
            )
            box.addButton("Cancel Add", QMessageBox.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            box.deleteLater()
            if signature != self._net_draft_signature():
                stage()
                return
            if clicked is deactivate:
                self._deactivate_active_hf_sops()
                self.net_resources_hint.setText(
                    "HF SOP deactivation is separate. Review the schedule and retry Add after it completes."
                )
                return
            if clicked is net_all:
                decisions = self._build_net_sop_policy_decisions(
                    blocking, "NET_PRIORITY"
                )
            elif clicked is review:
                decisions = self._review_each_net_sop_conflict(
                    blocking, allow_sop_priority=False
                )
            else:
                return
            if not decisions:
                return
            if signature != self._net_draft_signature():
                stage()
                return
            daily = getattr(self.window(), "daily_tab", None) or getattr(
                self.window(), "hf_schedule_tab", None
            )

            def saved(result, error):
                if error:
                    QMessageBox.warning(self, "Net/SOP Check Failed", str(error))
                    return
                _, _, remaining, changed, journal = result
                if changed:
                    self._notify_sop_data_changed()
                if daily is not None and journal:
                    daily._sop_session_journal_cache = journal
                if remaining:
                    QMessageBox.warning(
                        self,
                        "Net Priority Required",
                        "Conflicts remain unresolved. No schedule rows were added.",
                    )
                    return
                stage()

            self._queue(
                "library-policy",
                _net_priority_policy_save_and_recheck,
                (
                    Path(self.settings.config_dir),
                    prospective,
                    revision,
                    decisions,
                    daily is not None,
                ),
                saved,
            )

        self._queue(
            "library-add",
            _net_priority_conflict_preflight,
            (Path(self.settings.config_dir), prospective),
            prepared,
        )

    def _deactivate_active_hf_sops(self):
        daily = getattr(self.window(), "daily_tab", None)
        if daily is not None and hasattr(
            daily, "deactivate_hf_sops_with_return_to_normal"
        ):
            daily.deactivate_hf_sops_with_return_to_normal(origin_label="Net Schedule")
            return

        def done(changed, error):
            if error:
                QMessageBox.warning(self, "SOP deactivation failed", str(error))
                return
            if changed:
                self._notify_sop_data_changed()
            QMessageBox.information(
                self, "SOP", f"Deactivated {changed} active HF SOP profile(s)."
            )

        self._queue(
            "deactivate-sops",
            io.deactivate_hf_sops,
            (Path(self.settings.config_dir),),
            done,
        )

    def open_directory_schedule(self, net_session_key):
        key = str(net_session_key or "").strip()
        source = next(
            (
                r
                for r in self._source_catalog
                if any(
                    str(row.get("net_session_key") or "").strip() == key
                    for row in r.get("rows", [])
                    if isinstance(row, dict)
                )
            ),
            None,
        )
        if source is None:
            self.net_resources_hint.setText(
                "This directory session is not present in a named HF Net schedule."
            )
            self.net_resources_hint.show()
            return
        index = self.schedule_source_combo.findData(source["id"])
        if index >= 0:
            self.schedule_source_combo.setCurrentIndex(index)
        if self._selected_freqplanner_source_id() == source["id"]:
            self.net_resources_hint.setText(
                f"Opened '{source['name']}' for the selected directory session."
            )
            self.net_resources_hint.show()

    def _update_source_action_state(self):
        super()._update_source_action_state()
        if hasattr(self, "_source_menu_actions"):
            self._source_menu_actions[1].setEnabled(self.rename_source_btn.isEnabled())
            self._source_menu_actions[2].setEnabled(self.delete_source_btn.isEnabled())
