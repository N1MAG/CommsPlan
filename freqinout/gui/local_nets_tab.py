"""Reminder-only Local Nets workspace.

This view deliberately has no scheduler, radio, QSY, or SOP activation
dependency.  It is a bounded presentation/controller over the Local Nets and
canonical resource stores; schema ownership remains with application startup.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox,
    QVBoxLayout, QWidget, QSizePolicy, QAbstractButton, QAbstractSpinBox, QLayout,
)

from freqinout.core.known_operating_groups import net_resources_db_path
from freqinout.core.local_net_models import LocalNetSchedule
from freqinout.core.system_timezone import normalize_supported_timezone_name
from freqinout.core.navigation_intent import NavigationIntent
from freqinout.core.local_net_recurrence import project_occurrences
from freqinout.core.local_net_service import (
    new_local_net_schedule_key, resource_statuses, schedule_from_directory_session,
    schedule_with_accepted_frequency,
)
from freqinout.core.local_net_store import LocalNetStore, MAX_LOCAL_NET_SCHEDULES
from freqinout.core.operating_group_identity import operating_group_options
from freqinout.core.resource_catalog_models import FrequencyResource
from freqinout.core.resource_catalog_store import ResourceCatalogStore, STATION_MANUAL_SOURCE_KEY
from freqinout.gui.resource_record_rows import ResourceRecord
from freqinout.gui.resource_picker import choose_frequency_resource, frequency_caption_text, frequency_where_text, session_when_text
from freqinout.gui.help_registry import resolve_help_host
from freqinout.gui.theme import (
    label_style, resolve_theme, button_style, font_derived_widget_height,
    fit_combo_box_to_contents,
)


REMINDER_COPY = "Reminder only — CommsPlan will not tune a radio"


def _groups(settings: object) -> tuple[tuple[str, str], ...]:
    try:
        rows = settings.get("operating_groups", []) if settings is not None else []
        return tuple((item.operating_group_key, item.group_name) for item in operating_group_options(rows))
    except Exception:
        return ()


def _when(value: object) -> str:
    if value is None:
        return "—"
    try:
        local = value.local_start
        return f"{local.strftime('%a %b')} {local.day}, {local.strftime('%H:%M %Z')}"
    except Exception:
        return str(value)


def _summary_occurrence(value: object) -> str:
    if value is None:
        return "—"
    return f"{getattr(value, 'name', 'Local Net')} · {_when(value)}"


class LocalNetEditorDialog(QDialog):
    """Single scrollable conceptual editor; Cancel never writes a draft."""

    HANDOFF_RESULT = 2
    handoff_requested = Signal(object)

    def __init__(self, local_store: LocalNetStore, catalog: ResourceCatalogStore, settings: object,
                 schedule: LocalNetSchedule | None = None, parent: QWidget | None = None,
                 *, draft_snapshot: dict[str, object] | None = None, prepared=None) -> None:
        super().__init__(parent)
        self.local_store, self.catalog, self.settings = local_store, catalog, settings
        self.schedule = schedule
        self._expected_schedule = schedule
        self._prepared = prepared
        self._catalog_view = prepared if prepared is not None else catalog
        self._commit_worker = None
        if prepared is not None:
            from freqinout.gui.source_save_worker import SourceSaveWorker
            self._commit_worker = SourceSaveWorker(self, isolated=True)
        self._selected_frequency: FrequencyResource | None = None
        self.setWindowTitle("Edit Local Net" if schedule else "Add Local Net")
        # Resolve local entry once; timing and geometry consume the loaded draft.
        configured_timezone = settings.get("timezone", "UTC") if settings is not None else "UTC"
        self._local_timezone = normalize_supported_timezone_name(configured_timezone) or "UTC"
        try:
            ZoneInfo(self._local_timezone)
        except (ValueError, KeyError):
            self._local_timezone = "UTC"
        self._timezone_cache = {name: ZoneInfo(name) for name in ("UTC", self._local_timezone)}
        self._confirmed_timezones = set(self._timezone_cache)
        self._geometry_timer = QTimer(self)
        self._geometry_timer.setSingleShot(True)
        self._geometry_timer.timeout.connect(self._fit_editor_geometry)
        self.resize(760, 680)
        root = QVBoxLayout(self)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget(self.scroll)
        self._editor_body = body
        self.scroll.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        layout = QVBoxLayout(body)
        layout.setAlignment(Qt.AlignTop)
        gap = max(1, self.fontMetrics().horizontalAdvance(" "))
        layout.setContentsMargins(gap * 2, gap * 2, gap * 2, gap * 2)
        layout.setSpacing(gap * 2)
        self.warning = QLabel(REMINDER_COPY, self)
        self.warning.setObjectName("localNetsReminderOnly")
        self.warning.setWordWrap(True)
        root.addWidget(self.warning)

        def form_for(title):
            box = QGroupBox(title, body)
            form = QFormLayout(box)
            form.setRowWrapPolicy(QFormLayout.WrapLongRows)
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            layout.addWidget(box)
            return box, form

        def action_row(*controls):
            holder = QWidget(body)
            row = QHBoxLayout(holder)
            row.setSizeConstraint(QLayout.SetMinimumSize)
            row.setContentsMargins(0, 0, 0, 0)
            for control in controls:
                row.addWidget(control)
            row.addStretch()
            return holder

        net_box, net_form = form_for("Net and group")
        self.name_edit = QLineEdit(net_box)
        self.name_edit.setPlaceholderText("Net name")
        self.service_combo = QComboBox(net_box)
        self.service_combo.addItems(["AMATEUR", "GMRS", "MESH"])
        self.service_combo.setToolTip("AMATEUR includes VHF/UHF nets. MESH activities can use channel and task details in the participation notes.")
        self.service_combo.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.group_combo = QComboBox(net_box)
        self.group_combo.addItem("Community / Unassigned", (None, None))
        for key, name in _groups(settings):
            self.group_combo.addItem(name, (key, name))
        self.group_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.group_combo.setProperty("fio_no_auto_fit", True)
        self.group_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group_combo.setMinimumContentsLength(18)
        self.manage_groups_btn = QPushButton("Manage groups…", net_box)
        self.manage_groups_btn.setToolTip("Manage Operating Groups and return to this draft.")
        net_form.addRow("Name", self.name_edit)
        net_form.addRow("Service", self.service_combo)
        net_form.addRow("Operating group", self.group_combo)
        self.frequency_label = QLabel("No frequency resource selected", net_box)
        self.frequency_label.setWordWrap(True)
        net_form.addRow("Frequency", self.frequency_label)
        self.choose_frequency_btn = QPushButton("Choose frequency…", net_box)
        self.manage_frequency_btn = QPushButton("Frequency catalog…", net_box)
        self.manage_frequency_btn.setToolTip("Manage Frequency Catalog and return to this draft.")
        net_form.addRow("", action_row(self.choose_frequency_btn, self.manage_frequency_btn, self.manage_groups_btn))

        self.directory_toggle = QCheckBox("Use a known net meeting", body)
        layout.addWidget(self.directory_toggle)
        self.directory_panel = QWidget(body)
        directory_form = QFormLayout(self.directory_panel)
        directory_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.session_combo = QComboBox(self.directory_panel)
        self.session_combo.setProperty("fio_no_auto_fit", True)
        self.session_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.session_combo.setMinimumContentsLength(18)
        self.session_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.session_combo.addItem("Custom local reminder", None)
        sessions = prepared.sessions if prepared is not None else self.catalog.list_sessions(active=True, limit=200)
        entries = ({row.net_entry_key: row for row in prepared.entries} if prepared is not None
                   else self.catalog.net_entries_by_keys(session.net_entry_key for session in sessions))
        for session in sessions:
            entry = entries.get(session.net_entry_key)
            name = entry.name if entry is not None else session.net_entry_key
            self.session_combo.addItem(f"{name} · {session_when_text(session)}", session.net_session_key)
        self.use_session_btn = QPushButton("Use selected meeting", self.directory_panel)
        directory_form.addRow("Known net meeting", self.session_combo)
        directory_form.addRow("", action_row(self.use_session_btn))
        layout.addWidget(self.directory_panel)
        self.directory_toggle.toggled.connect(self.directory_panel.setVisible)
        self.directory_panel.hide()

        self.frequency_toggle = QCheckBox("Create a frequency resource", body)
        layout.addWidget(self.frequency_toggle)
        self.frequency_panel = QWidget(body)
        frequency_form = QFormLayout(self.frequency_panel)
        frequency_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.custom_kind = QComboBox(self.frequency_panel)
        self.custom_kind.addItems(["simplex", "repeater"])
        self.custom_receive_hz = QLineEdit(self.frequency_panel)
        self.custom_receive_hz.setPlaceholderText("Receive frequency in Hz")
        self.custom_transmit_hz = QLineEdit(self.frequency_panel)
        self.custom_transmit_hz.setPlaceholderText("Repeater transmit Hz; simplex uses receive")
        self.create_frequency_btn = QPushButton("Create station-private resource", self.frequency_panel)
        frequency_form.addRow("New resource type", self.custom_kind)
        frequency_form.addRow("New receive Hz", self.custom_receive_hz)
        frequency_form.addRow("New transmit Hz", self.custom_transmit_hz)
        frequency_form.addRow("", action_row(self.create_frequency_btn))
        layout.addWidget(self.frequency_panel)
        self.frequency_toggle.toggled.connect(self.frequency_panel.setVisible)
        self.frequency_panel.hide()

        when_box, self.when_form = form_for("When and reminder")
        self.recurrence = QComboBox(when_box)
        self.recurrence.addItems(["weekly", "daily", "periodic", "biweekly", "one_time"])
        self.recurrence.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.weekday_checks = [QCheckBox(name, when_box) for name in
                               ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
        self.weekdays_widget = QWidget(when_box)
        self.weekdays_widget.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        weekdays_layout = QGridLayout(self.weekdays_widget)
        weekdays_layout.setContentsMargins(0, 0, 0, 0)
        for index, checkbox in enumerate(self.weekday_checks):
            weekdays_layout.addWidget(checkbox, index // 4, index % 4)
        self.month_week_checks = [QCheckBox(str(number), when_box) for number in range(1, 6)]
        self.month_widget = QWidget(when_box)
        self.month_widget.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        month_layout = QHBoxLayout(self.month_widget)
        month_layout.setContentsMargins(0, 0, 0, 0)
        for checkbox in self.month_week_checks:
            month_layout.addWidget(checkbox)
        month_layout.addStretch()
        self.time_edit = QLineEdit(when_box)
        self.time_edit.setPlaceholderText("HH:MM")
        self.time_edit.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.time_basis_combo = QComboBox(when_box)
        self.time_basis_combo.addItem(f"Local ({self._local_timezone})", self._local_timezone)
        self.time_basis_combo.addItem("UTC", "UTC")
        self.time_basis_combo.addItem("Other time zone…", None)
        self.time_basis_combo.setProperty("fio_no_auto_fit", True)
        self.time_basis_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.timezone_edit = QLineEdit(when_box)
        self.timezone_edit.setText(self._local_timezone)
        self.timezone_edit.setPlaceholderText("IANA time zone")
        self.time_basis_hint = QLabel("Times and dates use the selected zone. Changing it keeps the clock time.", when_box)
        self.time_basis_hint.setWordWrap(True)
        self.date_edit = QLineEdit(when_box)
        self.date_edit.setPlaceholderText("YYYY-MM-DD")
        self.duration = QSpinBox(when_box)
        self.duration.setRange(1, 1440)
        self.duration.setValue(60)
        self.duration.setSuffix(" min")
        self.duration.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.reminder = QSpinBox(when_box)
        self.reminder.setRange(0, 1440)
        self.reminder.setValue(15)
        self.reminder.setSuffix(" min before")
        self.reminder.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.when_form.addRow("Recurrence", self.recurrence)
        self.when_form.addRow("Weekdays", self.weekdays_widget)
        self.when_form.addRow("Month weeks", self.month_widget)
        self.when_form.addRow("Start time", action_row(self.time_edit, self.time_basis_combo))
        self.when_form.addRow("Time zone", self.timezone_edit)
        self.when_form.addRow("", self.time_basis_hint)
        self.when_form.addRow("Date / anchor", self.date_edit)
        self.when_form.addRow("Duration", action_row(self.duration, QLabel("Reminder", when_box), self.reminder))

        self.details_toggle = QCheckBox("Date limits, SOP context and notes", body)
        layout.addWidget(self.details_toggle)
        self.details_panel = QWidget(body)
        details_form = QFormLayout(self.details_panel)
        details_form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.effective_start_edit = QLineEdit(self.details_panel)
        self.effective_start_edit.setPlaceholderText("YYYY-MM-DD (optional)")
        self.effective_end_edit = QLineEdit(self.details_panel)
        self.effective_end_edit.setPlaceholderText("YYYY-MM-DD (optional)")
        self.exceptions_edit = QLineEdit(self.details_panel)
        self.exceptions_edit.setPlaceholderText("YYYY-MM-DD, YYYY-MM-DD")
        self.sop_edit = QLineEdit(self.details_panel)
        self.sop_edit.setPlaceholderText("Optional SOP ID; never activated here")
        self.notes_edit = QLineEdit(self.details_panel)
        details_form.addRow("Effective start", self.effective_start_edit)
        details_form.addRow("Effective end", self.effective_end_edit)
        details_form.addRow("Exception dates", self.exceptions_edit)
        details_form.addRow("SOP context", self.sop_edit)
        details_form.addRow("Participation notes", self.notes_edit)
        layout.addWidget(self.details_panel)
        self.details_toggle.toggled.connect(self.details_panel.setVisible)
        self.details_panel.hide()
        layout.addStretch()
        self.scroll.setWidget(body)
        root.addWidget(self.scroll, 1)
        self.preview = QLabel("Complete the timing fields to preview the next occurrence.", self)
        self.preview.setWordWrap(True)
        root.addWidget(self.preview)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, self)
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.use_session_btn.clicked.connect(self._use_directory_session)
        self.choose_frequency_btn.clicked.connect(self._choose_frequency)
        self.create_frequency_btn.clicked.connect(self._create_frequency)
        self.manage_frequency_btn.clicked.connect(lambda: self._request_handoff("resources.frequency_catalog"))
        self.manage_groups_btn.clicked.connect(lambda: self._request_handoff("settings.operating_groups"))
        self.time_basis_combo.currentIndexChanged.connect(self._on_time_basis_changed)
        self.timezone_edit.textChanged.connect(self._sync_time_basis)
        self.timezone_edit.editingFinished.connect(self._confirm_timezone)
        self.recurrence.currentIndexChanged.connect(self._update_recurrence_fields)
        for widget in (self.name_edit, self.time_edit, self.timezone_edit, self.date_edit,
                       self.effective_start_edit, self.effective_end_edit, self.exceptions_edit,
                       self.sop_edit, self.notes_edit):
            widget.textChanged.connect(self._preview)
        for widget in (self.service_combo, self.group_combo, self.recurrence):
            widget.currentIndexChanged.connect(self._preview)
        for widget in (self.duration, self.reminder):
            widget.valueChanged.connect(self._preview)
        for checkbox in (*self.weekday_checks, *self.month_week_checks):
            checkbox.toggled.connect(self._preview)
        if schedule:
            self._load(schedule)
        else:
            self.time_edit.setText("19:00")
        if draft_snapshot:
            self._restore_draft_snapshot(draft_snapshot)
        self._sync_time_basis()
        self._update_recurrence_fields()
        for label in (self.preview, self.frequency_label, self.warning):
            label.setTextFormat(Qt.PlainText)
        self._preview()
        self.apply_theme()

    def _on_time_basis_changed(self, *_args) -> None:
        zone = self.time_basis_combo.currentData()
        if zone is not None:
            self.timezone_edit.setText(str(zone))
        self.when_form.setRowVisible(self.timezone_edit, zone is None)
        self._preview()

    def _sync_time_basis(self, *_args) -> None:
        zone = self.timezone_edit.text().strip()
        index = 0 if zone == self._local_timezone else 1 if zone == "UTC" else 2
        self.time_basis_combo.blockSignals(True)
        self.time_basis_combo.setCurrentIndex(index)
        self.time_basis_combo.blockSignals(False)
        self.when_form.setRowVisible(self.timezone_edit, index == 2)

    def _confirm_timezone(self) -> bool:
        zone = self.timezone_edit.text().strip()
        try:
            self._timezone_cache[zone] = ZoneInfo(zone)
        except (ValueError, KeyError) as exc:
            self.preview.setText(f"Review time zone: {exc}")
            return False
        self._confirmed_timezones.add(zone)
        self._preview()
        return True

    def _update_recurrence_fields(self, *_args) -> None:
        recurrence = self.recurrence.currentText()
        self.when_form.setRowVisible(self.weekdays_widget, recurrence in {"weekly", "periodic", "biweekly"})
        self.when_form.setRowVisible(self.month_widget, recurrence == "periodic")
        self.when_form.setRowVisible(self.date_edit, recurrence in {"biweekly", "one_time"})
        label = self.when_form.labelForField(self.date_edit)
        if label is not None:
            label.setText("Date" if recurrence == "one_time" else "Anchor date")

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange):
            if hasattr(self, "_geometry_timer"):
                self._geometry_timer.start(0)

    def _fit_editor_geometry(self) -> None:
        self._editor_body.setMaximumWidth(self.fontMetrics().horizontalAdvance("M" * 76))
        self.preview.setMaximumWidth(self.fontMetrics().horizontalAdvance("M" * 76))
        for widget in self.findChildren(QWidget):
            if isinstance(widget, QLineEdit) and isinstance(widget.parentWidget(), QAbstractSpinBox):
                # The spin box owns its inner editor's frame geometry.
                widget.setMinimumHeight(0)
                continue
            if isinstance(widget, (QLineEdit, QComboBox, QSpinBox, QAbstractButton)):
                widget.setMinimumHeight(font_derived_widget_height(widget))
                if isinstance(widget, QComboBox):
                    fit_combo_box_to_contents(widget)
        # Forms cache row size hints; refresh them after child font guards.
        layouts = self.findChildren(QLayout)
        for layout in layouts:
            layout.invalidate()
        for layout in reversed(layouts):
            layout.activate()
        self._editor_body.updateGeometry()

    def apply_theme(self) -> None:
        theme = resolve_theme(self.settings or {})
        self.warning.setStyleSheet(label_style("warning", theme, weight=700))
        for button in self.findChildren(QPushButton):
            button.setStyleSheet(button_style("muted", theme))
            button.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.buttons.button(QDialogButtonBox.Save).setStyleSheet(button_style("eligible_success", theme))
        self._geometry_timer.start(0)

    def _draft_snapshot(self) -> dict[str, object]:
        """Capture incomplete form state without requiring schedule validation."""
        group_key, group_name = self.group_combo.currentData()
        return {
            "base_schedule": self.schedule,
            "expected_schedule": self._expected_schedule,
            "name": self.name_edit.text(),
            "service": self.service_combo.currentText(),
            "session_key": self.session_combo.currentData(),
            "group_key": group_key,
            "group_name": group_name,
            "frequency_key": self._selected_frequency.frequency_resource_key if self._selected_frequency else None,
            "recurrence": self.recurrence.currentText(),
            "weekdays": tuple(index for index, box in enumerate(self.weekday_checks) if box.isChecked()),
            "month_weeks": tuple(index for index, box in enumerate(self.month_week_checks, start=1) if box.isChecked()),
            "start_time": self.time_edit.text(),
            "timezone": self.timezone_edit.text(),
            "date_anchor": self.date_edit.text(),
            "effective_start": self.effective_start_edit.text(),
            "effective_end": self.effective_end_edit.text(),
            "exceptions": self.exceptions_edit.text(),
            "duration": self.duration.value(),
            "reminder": self.reminder.value(),
            "sop_id": self.sop_edit.text(),
            "notes": self.notes_edit.text(),
            "custom_kind": self.custom_kind.currentText(),
            "custom_receive_hz": self.custom_receive_hz.text(),
            "custom_transmit_hz": self.custom_transmit_hz.text(),
            "time_basis": self.time_basis_combo.currentIndex(),
            "directory_open": self.directory_toggle.isChecked(),
            "frequency_open": self.frequency_toggle.isChecked(),
            "details_open": self.details_toggle.isChecked(),
        }

    def _restore_draft_snapshot(self, snapshot: dict[str, object]) -> None:
        base = snapshot.get('base_schedule')
        if isinstance(base, LocalNetSchedule):
            self.schedule = base
        def text(widget: QLineEdit, name: str) -> None:
            widget.setText(str(snapshot.get(name) or ""))

        text(self.name_edit, "name"); self.service_combo.setCurrentText(str(snapshot.get("service") or "AMATEUR"))
        session_index = self.session_combo.findData(snapshot.get("session_key")); self.session_combo.setCurrentIndex(max(0, session_index))
        group_index = self.group_combo.findData((snapshot.get("group_key"), snapshot.get("group_name")))
        if group_index < 0 and snapshot.get("group_key"):
            for index in range(self.group_combo.count()):
                if self.group_combo.itemData(index)[0] == snapshot.get("group_key"):
                    group_index = index; break
        self.group_combo.setCurrentIndex(max(0, group_index))
        frequency_key = str(snapshot.get("frequency_key") or "")
        self._selected_frequency = self._catalog_view.get_frequency(frequency_key) if frequency_key else None
        self._set_frequency_label()
        self.recurrence.setCurrentText(str(snapshot.get("recurrence") or "weekly"))
        weekdays = set(snapshot.get("weekdays") or ()); month_weeks = set(snapshot.get("month_weeks") or ())
        for index, box in enumerate(self.weekday_checks): box.setChecked(index in weekdays)
        for index, box in enumerate(self.month_week_checks, start=1): box.setChecked(index in month_weeks)
        text(self.time_edit, "start_time"); text(self.timezone_edit, "timezone"); text(self.date_edit, "date_anchor")
        text(self.effective_start_edit, "effective_start"); text(self.effective_end_edit, "effective_end"); text(self.exceptions_edit, "exceptions")
        self.duration.setValue(int(snapshot.get("duration") or 60)); self.reminder.setValue(int(snapshot.get("reminder") or 15))
        text(self.sop_edit, "sop_id"); text(self.notes_edit, "notes")
        self.custom_kind.setCurrentText(str(snapshot.get("custom_kind") or "simplex"))
        text(self.custom_receive_hz, "custom_receive_hz"); text(self.custom_transmit_hz, "custom_transmit_hz")
        self.directory_toggle.setChecked(bool(snapshot.get("directory_open") or snapshot.get("session_key")))
        self.frequency_toggle.setChecked(bool(snapshot.get("frequency_open") or snapshot.get("custom_receive_hz") or snapshot.get("custom_transmit_hz")))
        self.details_toggle.setChecked(bool(snapshot.get("details_open") or any(snapshot.get(key) for key in ("effective_start", "effective_end", "exceptions", "sop_id", "notes"))))
        self.time_basis_combo.setCurrentIndex(int(snapshot.get("time_basis", self.time_basis_combo.currentIndex())))
        self._confirm_timezone()

    def _request_handoff(self, destination_route: str) -> None:
        snapshot = self._draft_snapshot()
        intent = NavigationIntent(
            origin_surface="local_nets_editor",
            destination_route=destination_route,
            return_route="plans.local_nets",
            draft_id=f"local_net_draft_{uuid.uuid4()}",
            directory_session_ids=(str(snapshot["session_key"]),) if snapshot.get("session_key") else (),
            frequency_resource_id=str(snapshot.get("frequency_key") or "") or None,
            group_id=str(snapshot.get("group_key") or "") or None,
            local_net_schedule_id=self._expected_schedule.local_net_schedule_key if self._expected_schedule else None,
            draft_snapshot=snapshot,
        )
        self.handoff_requested.emit(intent)
        self.done(self.HANDOFF_RESULT)

    def _load(self, row: LocalNetSchedule) -> None:
        try:
            self._timezone_cache[row.timezone_name] = ZoneInfo(row.timezone_name)
            self._confirmed_timezones.add(row.timezone_name)
        except (ValueError, KeyError):
            pass
        self.name_edit.setText(row.name); self.service_combo.setCurrentText(row.service); self.recurrence.setCurrentText(row.recurrence); self.time_edit.setText(row.local_start_time); self.timezone_edit.setText(row.timezone_name); self.duration.setValue(row.duration_minutes); self.reminder.setValue(row.reminder_minutes); self.sop_edit.setText(str(row.sop_id or "")); self.notes_edit.setText(row.participation_notes or "")
        for index, checkbox in enumerate(self.weekday_checks): checkbox.setChecked(index in row.weekdays)
        for index, checkbox in enumerate(self.month_week_checks, start=1): checkbox.setChecked(index in row.month_weeks)
        self.date_edit.setText(row.one_time_local_date or row.biweekly_anchor_date or "")
        self.effective_start_edit.setText(row.effective_start_date or ""); self.effective_end_edit.setText(row.effective_end_date or "")
        self.exceptions_edit.setText(", ".join(row.exception_dates))
        for index in range(self.group_combo.count()):
            if self.group_combo.itemData(index)[0] == row.operating_group_key: self.group_combo.setCurrentIndex(index); break
        if row.frequency_resource_key:
            self._selected_frequency = self._catalog_view.get_frequency(row.frequency_resource_key); self._set_frequency_label()
        self.details_toggle.setChecked(bool(row.effective_start_date or row.effective_end_date or row.exception_dates or row.sop_id or row.participation_notes))
        self.directory_toggle.setChecked(bool(row.net_session_key))
        if row.net_session_key:
            index = self.session_combo.findData(row.net_session_key)
            if index >= 0: self.session_combo.setCurrentIndex(index)

    def _set_frequency_label(self) -> None:
        self.frequency_label.setText(
            frequency_caption_text(self._selected_frequency) if self._selected_frequency else "No frequency resource selected"
        )

    def _use_directory_session(self) -> None:
        key = self.session_combo.currentData()
        if not key: return
        try:
            group_key, group_name = self.group_combo.currentData()
            draft = schedule_from_directory_session(self._catalog_view, key, schedule_key=self.schedule.local_net_schedule_key if self.schedule else None, operating_group_key=group_key, operating_group_name=group_name)
            self.schedule = draft; self._load(draft)
        except Exception as exc: QMessageBox.warning(self, "Net meeting", str(exc))

    def _choose_frequency(self) -> None:
        selected = choose_frequency_resource(self.catalog, self, service=self.service_combo.currentText(),
            async_reads=self._prepared is not None,
            profile_identity=self._prepared.profile_identity if self._prepared is not None else None)
        if selected: self._selected_frequency = selected; self._set_frequency_label(); self._preview()

    def _create_frequency(self) -> None:
        try:
            receive_hz = int(self.custom_receive_hz.text().replace(",", "").strip()); kind = self.custom_kind.currentText()
            transmit_text = self.custom_transmit_hz.text().replace(",", "").strip()
            if kind == "repeater" and not transmit_text:
                raise ValueError("Repeater resources require both receive and transmit Hz.")
            transmit_hz = int(transmit_text) if transmit_text else receive_hz
            # This is an explicit user action, not construction-time setup.
            resource = FrequencyResource(frequency_resource_key=f"frequency_local_net_{uuid.uuid4()}", source_key=STATION_MANUAL_SOURCE_KEY, resource_kind=kind, service=self.service_combo.currentText(), label=f"Local Net {receive_hz:,} Hz", receive_hz=receive_hz, transmit_hz=transmit_hz)
            if self._prepared is not None:
                from freqinout.core.local_net_workspace_service import create_local_net_frequency
                self._submit_commit(create_local_net_frequency,
                    (str(self.catalog.db_path), self._prepared.profile_identity, resource), self._on_frequency_created)
                return
            self.catalog.ensure_station_source(STATION_MANUAL_SOURCE_KEY)
            self._selected_frequency = self.catalog.create_frequency(resource); self._set_frequency_label(); self._preview()
        except Exception as exc: QMessageBox.warning(self, "Create resource", str(exc))

    def _draft(self) -> LocalNetSchedule:
        recurrence = self.recurrence.currentText(); key, group = self.group_combo.currentData(); date_value = self.date_edit.text().strip() or None
        old = self.schedule
        weekdays = tuple(index for index, checkbox in enumerate(self.weekday_checks) if checkbox.isChecked())
        month_weeks = tuple(index for index, checkbox in enumerate(self.month_week_checks, start=1) if checkbox.isChecked())
        exceptions = tuple(value.strip() for value in self.exceptions_edit.text().split(",") if value.strip())
        draft = LocalNetSchedule(local_net_schedule_key=old.local_net_schedule_key if old else new_local_net_schedule_key(), name=self.name_edit.text(), service=self.service_combo.currentText(), recurrence=recurrence, local_start_time=self.time_edit.text(), timezone_name=self.timezone_edit.text(), duration_minutes=self.duration.value(), weekdays=() if recurrence in {"daily", "one_time"} else weekdays, month_weeks=month_weeks if recurrence == "periodic" else (), biweekly_anchor_date=date_value if recurrence == "biweekly" else None, one_time_local_date=date_value if recurrence == "one_time" else None, effective_start_date=self.effective_start_edit.text().strip() or None, effective_end_date=self.effective_end_edit.text().strip() or None, exception_dates=exceptions, reminder_minutes=self.reminder.value(), net_entry_key=old.net_entry_key if old else None, net_session_key=old.net_session_key if old else None, frequency_resource_key=self._selected_frequency.frequency_resource_key if self._selected_frequency else (old.frequency_resource_key if old else None), operating_group_key=key, operating_group_name=group, sop_id=self.sop_edit.text().strip() or None, participation_notes=self.notes_edit.text(), accepted_session_version_hash=old.accepted_session_version_hash if old else None, accepted_resource_version_hash=old.accepted_resource_version_hash if old else None, accepted_snapshot_json=old.accepted_snapshot_json if old else None, enabled=old.enabled if old else True)
        selected_changed = self._selected_frequency is not None and (
            old is None or old.frequency_resource_key != self._selected_frequency.frequency_resource_key
        )
        return schedule_with_accepted_frequency(draft, self._selected_frequency) if selected_changed else draft

    def _preview(self, *_args: object) -> None:
        try:
            if self.timezone_edit.text().strip() not in self._confirmed_timezones:
                self.preview.setText("Confirm the IANA time zone to preview this reminder.")
                return
            rows = project_occurrences(self._draft(), datetime.now(timezone.utc), limit=1)
            if rows:
                lines = ["Next occurrence:"]
                for item in rows:
                    local = _when(item)
                    utc = item.start_utc.strftime("%Y-%m-%d %H:%M UTC")
                    lines.append(f"• {local}  |  {utc}")
                self.preview.setText("\n".join(lines))
            else:
                self.preview.setText("No occurrence appears in the next 90 days.")
        except Exception as exc: self.preview.setText(f"Review timing: {exc}")

    def _save(self) -> None:
        if not self._confirm_timezone():
            self.timezone_edit.setFocus()
            return
        try:
            draft = self._draft()
            if self._prepared is not None:
                from freqinout.core.local_net_workspace_service import save_local_net_draft
                self._submit_commit(save_local_net_draft,
                    (str(self.local_store.db_path), self._prepared.profile_identity, draft, self._expected_schedule, self._prepared),
                    self._on_saved)
                return
            self.result_schedule = self.local_store.save_schedule(draft)
            self.accept()
        except Exception as exc: QMessageBox.warning(self, "Save Local Net", str(exc))

    def _submit_commit(self, function, args, callback):
        if self._commit_worker.busy:
            return
        self._editor_body.setEnabled(False)
        self.buttons.setEnabled(False)
        self.preview.setText('Saving… Please wait; your draft remains open.')
        self._commit_worker.submit(function, args, callback)

    def _commit_finished(self, error):
        self._editor_body.setEnabled(True)
        self.buttons.setEnabled(True)
        if error is not None:
            self.preview.setText(f'Not saved: {error}')
            return False
        return True

    def _on_saved(self, result, error):
        if self._commit_finished(error):
            self.result_schedule = result
            self.accept()

    def _on_frequency_created(self, result, error):
        if self._commit_finished(error):
            self._selected_frequency = result
            self._set_frequency_label()
            self._preview()

    def reject(self):
        if self._commit_worker is not None and self._commit_worker.busy:
            return
        super().reject()

    def closeEvent(self, event):
        if self._commit_worker is not None and self._commit_worker.busy:
            event.ignore()
            return
        super().closeEvent(event)


class LocalNetsTab(QWidget):
    """Bounded cached presentation; detached workers own reads and actions."""
    open_resources_requested = Signal(object)
    open_settings_requested = Signal(object)
    navigation_requested = Signal(object)
    snapshot_published = Signal()
    MAX_ROWS = 200

    def __init__(self, parent=None, *, settings=None, db_path=None):
        super().__init__(parent)
        from freqinout.gui.source_save_worker import SourceSaveWorker
        self.settings = settings
        path = db_path or net_resources_db_path()
        self.store, self.catalog = LocalNetStore(path), ResourceCatalogStore(path)
        self._rows = ()
        self._rendered_by_key = {}
        self._published_occurrences = {}
        self._snapshot = None
        self._snapshot_generation = None
        self._pending_editor_intent = None
        self._generation = 0
        self._pending_read = None
        self._requested_focus_key = ''
        self._closed = False
        self._tab_active = True
        self._activation_generation = 0
        self._deferred_editor_request = None
        self._snapshot_worker = SourceSaveWorker(self, isolated=True)
        self._action_worker = SourceSaveWorker(self, isolated=True)
        self._editor_worker = SourceSaveWorker(self, isolated=True)
        self._boundary_timer = QTimer(self)
        self._boundary_timer.setSingleShot(True)
        self._boundary_timer.timeout.connect(self.refresh)
        self._build_ui()
        self.refresh()

    def _open_context_help(self):
        host = resolve_help_host(self)
        if host is not None and hasattr(host, 'open_context_help'):
            host.open_context_help('tab.local-nets')

    def _build_ui(self):
        from freqinout.gui.local_net_workspace_widgets import LocalNetsWorkspace
        self.workspace = LocalNetsWorkspace(self, theme=resolve_theme(self.settings or {}), groups=_groups(self.settings))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.workspace)
        for name in ('help_btn', 'add_btn', 'summary_label', 'reminder_rows', 'detail_label', 'status',
                     'search', 'group_filter', 'service_filter', 'enabled_filter', 'review_filter',
                     'refresh_btn', 'resources_btn', 'settings_btn', 'edit_btn', 'enable_btn',
                     'dismiss_btn', 'source_details_btn'):
            setattr(self, name, getattr(self.workspace, name))
        self.help_btn.clicked.connect(self._open_context_help)
        self.refresh_btn.clicked.connect(self.refresh)
        self.search.returnPressed.connect(self.refresh)
        self.group_filter.currentIndexChanged.connect(self.refresh)
        self.service_filter.currentIndexChanged.connect(self.refresh)
        self.enabled_filter.currentIndexChanged.connect(self.refresh)
        self.review_filter.toggled.connect(self.refresh)
        self.reminder_rows.currentChanged.connect(self._selection_changed)
        self.add_btn.clicked.connect(self._add)
        self.edit_btn.clicked.connect(self._edit)
        self.enable_btn.clicked.connect(self._toggle)
        self.dismiss_btn.clicked.connect(self._dismiss)
        self.source_details_btn.clicked.connect(self._show_source_details)
        self.resources_btn.clicked.connect(lambda: self.open_resources_requested.emit('frequency_catalog'))
        self.settings_btn.clicked.connect(lambda: self.open_settings_requested.emit('operating_groups'))
        self._selection_changed()

    def apply_theme(self):
        self.workspace.apply_theme(resolve_theme(self.settings or {}))

    def _query(self):
        from freqinout.core.local_net_workspace_service import LocalWorkspaceQuery
        return LocalWorkspaceQuery(self.search.text(), self.group_filter.currentData(),
            None if self.service_filter.currentText() == 'All services' else self.service_filter.currentText(),
            {'Enabled': True, 'Paused': False}.get(self.enabled_filter.currentText()),
            self.review_filter.isChecked(), self._requested_focus_key)

    def refresh(self, *_args):
        if self._closed or not self._tab_active:
            return
        self._generation += 1
        self._pending_read = (self._generation, self._query())
        self.status.setText('Refreshing local reminders… Current results remain available.' if self._snapshot else 'Loading local reminders…')
        self._selection_changed()
        self._start_read()

    def _start_read(self):
        if self._closed or not self._tab_active or self._snapshot_worker.busy or self._action_worker.busy or self._pending_read is None:
            return
        from freqinout.core.local_net_workspace_service import prepare_local_net_workspace
        generation, query = self._pending_read
        self._pending_read = None
        self._snapshot_worker.submit(prepare_local_net_workspace, (str(self.store.db_path), query),
            lambda result, error: self._on_snapshot(generation, result, error))

    def _on_snapshot(self, generation, result, error):
        if self._closed:
            return
        if generation == self._generation:
            if error is not None:
                self.status.setText(f'Could not refresh local reminders: {error}. Current results remain available; use Refresh to retry.')
            else:
                self._publish_snapshot(result)
        self._start_read()
        self._selection_changed()

    def _publish_snapshot(self, snapshot):
        wanted = snapshot.query.focus_key or self.reminder_rows.current_key()
        self._snapshot = snapshot
        self._snapshot_generation = self._generation
        self._rows = tuple(item.schedule for item in snapshot.rows)
        self._rendered_by_key = {item.schedule.local_net_schedule_key: (item.frequency, item.resource_status) for item in snapshot.rows}
        self._published_occurrences = dict(snapshot.summary.by_schedule)
        summary = snapshot.summary
        self.summary_label.setText(f'Now: {_summary_occurrence(summary.now)}  ·  Next: {_summary_occurrence(summary.next)}'
            f'  ·  Today: {summary.today_count}  ·  Needs review: {snapshot.attention}')
        records = []
        for item in snapshot.rows:
            row, state = item.schedule, item.resource_status
            where = frequency_where_text(item.frequency) if item.frequency else 'Choose frequency'
            if item.frequency and item.frequency.mode:
                where += ' · ' + item.frequency.mode
            human = {'current': 'Enabled', 'missing': 'Needs review', 'retired': 'Needs review',
                     'update_available': 'Update available'}.get(state.state, 'Needs review')
            if not row.enabled:
                human = 'Paused' + (' · Needs review' if state.state != 'current' else '')
            records.append(ResourceRecord(row.local_net_schedule_key, (row.name, where, _when(item.occurrence), human), row))
        with QSignalBlocker(self.reminder_rows):
            self.reminder_rows.set_rows(records, current_key=wanted)
        if snapshot.query.focus_key:
            self._requested_focus_key = ''
            self.search.setText(snapshot.query.search)
            if self.reminder_rows.record(wanted) is not None:
                self.reminder_rows.set_current_key(wanted)
        self.status.setText(f'Showing {len(self._rows)} local reminders (maximum {self.MAX_ROWS}).')
        self._selection_changed()
        self._schedule_boundary()
        self.snapshot_published.emit()

    def _schedule_boundary(self):
        self._boundary_timer.stop()
        if not self._tab_active or self._snapshot is None or self._closed:
            return
        now = datetime.now(timezone.utc)
        boundaries = [point for item in self._snapshot.rows for occurrence in item.candidates
            for point in (occurrence.start_utc - timedelta(minutes=item.schedule.reminder_minutes), occurrence.start_utc, occurrence.end_utc)
            if point > now]
        if boundaries:
            delay = max(100, min(2_147_483_647, int((min(boundaries) - now).total_seconds() * 1000) + 100))
            self._boundary_timer.start(delay)

    def _selected(self):
        record = self.reminder_rows.record(self.reminder_rows.current_key())
        return record.payload if record is not None else None

    def _read_pending(self):
        return self._snapshot_worker.busy or self._pending_read is not None

    def is_source_ready_for_focus(self) -> bool:
        """Check whether the published rows match the current Local Nets filters."""
        snapshot = self._snapshot
        if (
            self._closed or not self._tab_active or snapshot is None
            or self._snapshot_generation != self._generation or self._read_pending()
        ):
            return False
        return replace(snapshot.query, focus_key='') == replace(self._query(), focus_key='')

    def _selection_changed(self, *_args):
        row = self._selected()
        busy = self._read_pending() or self._action_worker.busy or self._editor_worker.busy
        self.add_btn.setEnabled(not self._action_worker.busy and not self._editor_worker.busy)
        self.edit_btn.setEnabled(row is not None and not busy)
        self.enable_btn.setEnabled(row is not None and not busy)
        self.source_details_btn.setEnabled(row is not None)
        self.dismiss_btn.setEnabled(not busy and self._dismissible_occurrence(row) is not None)
        self.enable_btn.setText('Enable' if row and not row.enabled else 'Pause')
        self._show_readonly_detail(row)

    def _dismissible_occurrence(self, row):
        if row is None or not row.enabled or self._snapshot is None:
            return None
        item = next((item for item in self._snapshot.rows if item.schedule.local_net_schedule_key == row.local_net_schedule_key), None)
        now = datetime.now(timezone.utc)
        return next((o for o in item.candidates if not o.dismissed
            and o.start_utc - timedelta(minutes=row.reminder_minutes) <= now < o.end_utc), None) if item else None

    def _show_readonly_detail(self, row):
        if row is None:
            self.workspace.set_selected_details()
            self.detail_label.setText('Select a Local Net to review its reminder details.')
            return
        frequency, state = self._rendered_by_key.get(row.local_net_schedule_key, (None, None))
        where = frequency_caption_text(frequency) if frequency else 'Choose a frequency resource'
        if frequency:
            where += ' · ' + frequency.mode if frequency.mode else ''
        health = getattr(state, 'message', 'Resource status unavailable')
        due = self._dismissible_occurrence(row)
        reason = 'Dismiss is available while this occurrence is due or active.' if due is None else 'This reminder is due now.'
        if not row.enabled:
            reason = 'Paused. Enable this reminder to resume future reminders.'
        if self._read_pending() or self._action_worker.busy or self._editor_worker.busy:
            reason = 'Refreshing, preparing the editor or saving; current details remain available.'
        when = f'{row.recurrence.replace("_", " ").title()} at {row.local_start_time} {row.timezone_name} · {row.duration_minutes} min · Remind {row.reminder_minutes} min early'
        if row.sop_id:
            reason += f' SOP {row.sop_id} is available for manual review.'
        if row.participation_notes:
            reason += ' ' + row.participation_notes
        self.detail_label.setText(f'{row.name} · {where}\n{health} · {reason} · {REMINDER_COPY}.')
        self.workspace.set_selected_details(name=row.name, group=f'{row.operating_group_name or "Community / Unassigned"} · {row.service}',
            where=where, when=when, why=health + ' ' + reason)
        self.dismiss_btn.setToolTip(reason)

    def _show_source_details(self):
        row = self._selected()
        if row is None:
            return
        frequency, state = self._rendered_by_key.get(row.local_net_schedule_key, (None, None))
        box = QMessageBox(self)
        box.setWindowTitle('Local Net source details')
        box.setTextFormat(Qt.PlainText)
        box.setText(f'{row.name}\nGroup: {row.operating_group_name or "Community / Unassigned"}\n'
            f'Frequency resource: {frequency.label if frequency else "Not available"}\n'
            f'{getattr(state, "message", "Resource status unavailable")}\n'
            f'Time zone: {row.timezone_name}\nAccepted source and resource references remain unchanged.')
        box.exec()

    def focus_cached_schedule(self, schedule_id):
        if self.reminder_rows.record(schedule_id) is None:
            return False
        self._plan_canvas_focus_key = schedule_id
        self.reminder_rows.set_current_key(schedule_id)
        self._selection_changed()
        return True

    def focus_schedule(self, schedule_id, occurrence_id=None):
        key = str(schedule_id or '')
        if not key:
            return False
        if self._snapshot is not None and not any(r.local_net_schedule_key == key for r in self._snapshot.all_schedules):
            return False
        for combo in (self.group_filter, self.service_filter, self.enabled_filter):
            blocked = combo.blockSignals(True); combo.setCurrentIndex(0); combo.blockSignals(blocked)
        blocked = self.review_filter.blockSignals(True); self.review_filter.setChecked(False); self.review_filter.blockSignals(blocked)
        self.search.clear()
        self._requested_focus_key = key
        self.refresh()
        return True  # The exact identity is resolved by the pending worker, not a GUI read.

    def on_tab_activated(self):
        self._tab_active = True
        self._activation_generation += 1
        canvas_key = getattr(self, '_plan_canvas_focus_key', None)
        self._plan_canvas_focus_key = None
        if canvas_key:
            self._requested_focus_key = str(canvas_key)
        self.refresh()
        if self._pending_editor_intent is not None or self._deferred_editor_request is not None:
            QTimer.singleShot(0, self._resume_pending_editor)

    def set_tab_active(self, active):
        self._tab_active = bool(active)
        if not active:
            self._activation_generation += 1
            self._generation += 1
            self._pending_read = None
            self._boundary_timer.stop()
        else:
            self._schedule_boundary()

    def _add(self):
        self._run_editor()

    def _edit(self):
        row = self._selected()
        if row is not None:
            self._run_editor(row)

    def _run_editor(self, row=None, draft_snapshot=None, *, schedule_key=''):
        if self._closed or not self._tab_active or self._editor_worker.busy or self._action_worker.busy:
            return
        from freqinout.core.local_net_workspace_service import prepare_local_net_editor
        draft = dict(draft_snapshot or {})
        expected = draft.get('expected_schedule', row)
        if expected is not None and not isinstance(expected, LocalNetSchedule):
            expected = row
        key = schedule_key or (row.local_net_schedule_key if row else '')
        request = (row, draft, key)
        activation = self._activation_generation
        self.status.setText('Preparing Local Net editor…')
        self._editor_worker.submit(prepare_local_net_editor,
            (str(self.store.db_path), key, expected, str(draft.get('frequency_key') or ''),
             str(draft.get('session_key') or '')),
            lambda result, error: self._on_editor_prepared(activation, request, result, error))
        self._selection_changed()

    def _on_editor_prepared(self, activation, request, prepared, error):
        if self._closed:
            return
        if not self._tab_active or activation != self._activation_generation:
            self._deferred_editor_request = request
            if self._tab_active:
                QTimer.singleShot(0, self._resume_pending_editor)
            return
        self._selection_changed()
        if error is not None:
            self.status.setText(f'Could not open Local Net editor: {error}')
            self._deferred_editor_request = request
            return
        self._deferred_editor_request = None
        # Preparation finished. Cancel/hand-off should not leave its progress
        # message behind on the retained workspace.
        self.status.clear()
        dialog = LocalNetEditorDialog(self.store, self.catalog, self.settings, prepared.schedule, self,
            draft_snapshot=request[1], prepared=prepared)
        dialog.handoff_requested.connect(self._remember_editor_handoff)
        outcome = dialog.exec()
        if outcome != LocalNetEditorDialog.HANDOFF_RESULT:
            self._pending_editor_intent = None
        if outcome == QDialog.Accepted:
            self.refresh()
        dialog.deleteLater()

    def _remember_editor_handoff(self, intent):
        if isinstance(intent, NavigationIntent):
            self._pending_editor_intent = intent
            self.navigation_requested.emit(intent)

    def _resume_pending_editor(self):
        if self._closed or not self._tab_active or self._editor_worker.busy:
            return
        intent = self._pending_editor_intent
        if intent is not None:
            self._run_editor(draft_snapshot=dict(intent.draft_snapshot),
                schedule_key=str(intent.local_net_schedule_id or ''))
        elif self._deferred_editor_request is not None:
            row, draft, key = self._deferred_editor_request
            self._run_editor(row, draft, schedule_key=key)

    def _toggle(self):
        self._start_action('toggle')

    def _dismiss(self):
        self._start_action('dismiss')

    def _start_action(self, operation):
        if self._closed or not self._tab_active or self._snapshot is None or self._read_pending() or self._action_worker.busy:
            return
        row = self._selected()
        if row is None:
            return
        occurrence = self._dismissible_occurrence(row) if operation == 'dismiss' else None
        if operation == 'dismiss' and occurrence is None:
            return
        from freqinout.core.local_net_workspace_service import perform_local_net_action
        self._generation += 1
        self.status.setText('Saving reminder change…')
        self._action_worker.submit(perform_local_net_action,
            (str(self.store.db_path), self._snapshot.profile_identity, operation, row, occurrence), self._on_action)
        self._selection_changed()

    def _on_action(self, _result, error):
        if self._closed:
            return
        if error is not None:
            self.status.setText(f'Reminder was not changed: {error}')
            self._selection_changed()
            self._start_read()
        else:
            self.refresh()

    def shutdown(self):
        self._closed = True
        self._generation += 1
        self._pending_read = None
        self._boundary_timer.stop()
        self._snapshot_worker.close()
        self._action_worker.close()
        self._editor_worker.close()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)


__all__ = ["LocalNetsTab", "LocalNetEditorDialog", "REMINDER_COPY"]
