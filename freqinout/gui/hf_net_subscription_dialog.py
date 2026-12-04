"""Choose directory meetings to stage through the named HF schedule owner."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Callable, Iterable, Mapping, TypeVar

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.resource_catalog_models import (
    CatalogValidationError,
    FrequencyResource,
    NetDirectoryEntry,
    NetDirectorySession,
)
from freqinout.core.resource_catalog_store import (
    MAX_BATCH_KEYS,
    MAX_RESULTS,
    STATION_MANUAL_SOURCE_KEY,
    ResourceCatalogStore,
)
from freqinout.core.schedule_source_sets import (
    HF_NET_SOURCE_CATEGORY,
    HF_NET_SOURCE_SETS_KEY,
    LIVE_SOURCE_SET_ID,
    NO_NET_SOURCE_SET_ID,
)
from freqinout.core.sqlite_utils import table_exists
from freqinout.gui.frequency_catalog_view import hz_from_text, new_frequency_resource_key
from freqinout.gui.net_directory_view import new_net_entry_key, new_net_session_key
from freqinout.gui.resource_picker import frequency_where_text, session_when_text, source_display_labels
from freqinout.gui.responsive_geometry import (
    NaturalWrapLabel,
    WindowScreenFitController,
    WrappingControlLayout,
    soft_wrap_display_text,
)
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.summary_rows import SummaryRows
from freqinout.gui.theme import active_app_theme, button_height_for_font, button_style, control_height_for_font, label_style


@dataclass(frozen=True, slots=True)
class HfNetSubscriptionSelection:
    """UI-only selection; canonical schedule drafts come from the core service."""

    destination_id: str
    destination_name: str
    session_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _DestinationInputs:
    db_path: Path | None
    legacy: tuple[tuple[str, str], ...]


def _destination_inputs(settings: object) -> _DestinationInputs:
    """Detach the GUI-owned settings cache without touching its connection."""
    cached_get = getattr(settings, "get", None)
    rows = (cached_get(HF_NET_SOURCE_SETS_KEY, ()) or ()) if callable(cached_get) else ()
    choices = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        source_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if name and source_id not in {"", LIVE_SOURCE_SET_ID, NO_NET_SOURCE_SET_ID}:
            choices.append((source_id, name))
    db_path = getattr(settings, "db_path", None)
    return _DestinationInputs(Path(db_path) if db_path else None, tuple(choices))


def named_hf_net_destinations(settings: object) -> tuple[tuple[str, str], ...]:
    """Read only named HF plan identities and any saved legacy destinations."""
    inputs = settings if isinstance(settings, _DestinationInputs) else _destination_inputs(settings)
    names = {}
    if inputs.db_path is not None and inputs.db_path.is_file():
        store = MultiRadioStore(inputs.db_path)
        with closing(store.connect_readonly()) as conn:
            if table_exists(conn, "frequency_plans"):
                rows = conn.execute(
                    "SELECT id,name FROM frequency_plans WHERE LOWER(TRIM(category))=? ORDER BY id",
                    (HF_NET_SOURCE_CATEGORY,),
                ).fetchall()
            else:
                rows = ()
        for plan_id, name in rows:
            if plan_id > 0:
                names[f"plan:{plan_id}"] = str(name or f"Schedule #{plan_id}").strip()
    for key, name in inputs.legacy:
        names.setdefault(key, name)
    return tuple((key, name) for key, name in names.items() if name)


@dataclass(frozen=True, slots=True)
class _NetSummary:
    key: str
    title: str
    detail: str


@dataclass(frozen=True, slots=True)
class _MeetingSummary:
    session: NetDirectorySession
    title: str
    detail: str
    warning: str


@dataclass(frozen=True, slots=True)
class _DirectorySnapshot:
    destinations: tuple[tuple[str, str], ...]
    nets: Mapping[str, _NetSummary]
    meetings: Mapping[str, tuple[_MeetingSummary, ...]]
    preferred_entry: str
    notice: str


_CatalogRow = TypeVar("_CatalogRow", NetDirectoryEntry, NetDirectorySession)


def _with_preferred_rows(
    rows: tuple[_CatalogRow, ...], preferred: tuple[_CatalogRow, ...], key: Callable[[_CatalogRow], str],
) -> tuple[_CatalogRow, ...]:
    """Keep external handoff rows within the same bounded result set."""
    if not preferred:
        return rows
    existing = {key(row) for row in rows}
    additions = tuple(row for row in preferred if key(row) not in existing)
    remove_count = len(rows) + len(additions) - MAX_RESULTS
    if remove_count > 0:
        preferred_ids = {key(row) for row in preferred}
        removable = [key(row) for row in rows if key(row) not in preferred_ids]
        remove = set(removable[-remove_count:])
        rows = tuple(row for row in rows if key(row) not in remove)
    return (*rows, *additions)


def _load_directory_snapshot(
    store: ResourceCatalogStore,
    settings: _DestinationInputs,
    search: str,
    preferred_session_keys: tuple[str, ...],
    preferred_entry: str,
    cancelled: Event,
) -> _DirectorySnapshot | None:
    """Prepare the bounded hierarchy so changing a net reads cached data only."""
    destinations = named_hf_net_destinations(settings)
    if cancelled.is_set():
        return None
    entries = tuple(store.list_net_entries(search=search, active=True, limit=MAX_RESULTS))[:MAX_RESULTS]
    if cancelled.is_set():
        return None
    preferred = store.sessions_by_keys(preferred_session_keys) if preferred_session_keys else {}
    preferred_sessions = tuple(preferred[key] for key in preferred_session_keys if key in preferred)
    first = preferred.get(preferred_session_keys[0]) if preferred_session_keys else None
    seed_entry = preferred_entry or (first.net_entry_key if first and not search.strip() else "")
    if seed_entry and not any(entry.net_entry_key == seed_entry for entry in entries):
        entry = store.get_net_entry(seed_entry)
        if entry and entry.active and not entry.retired:
            entries = _with_preferred_rows(entries, (entry,), lambda row: row.net_entry_key)
    source_labels = source_display_labels(store, (entry.source_key for entry in entries))
    net_summaries = {
        entry.net_entry_key: _NetSummary(
            entry.net_entry_key, entry.name,
            " · ".join(filter(None, (entry.scope, source_labels[entry.source_key]))),
        )
        for entry in entries
    }
    sessions_by_entry = {}
    for entry_key in net_summaries:
        if cancelled.is_set():
            return None
        sessions = tuple(store.list_sessions(net_entry_key=entry_key, active=True, limit=MAX_RESULTS))[:MAX_RESULTS]
        preferred_for_entry = tuple(
            session for session in preferred_sessions
            if session.net_entry_key == entry_key and session.active and not session.retired
        )
        sessions_by_entry[entry_key] = _with_preferred_rows(
            sessions, preferred_for_entry, lambda session: session.net_session_key,
        )
    frequency_keys = tuple(dict.fromkeys(
        session.frequency_resource_key
        for sessions in sessions_by_entry.values()
        for session in sessions if session.frequency_resource_key
    ))
    frequencies = {}
    for offset in range(0, len(frequency_keys), MAX_BATCH_KEYS):
        if cancelled.is_set():
            return None
        frequencies.update(store.frequencies_by_keys(frequency_keys[offset:offset + MAX_BATCH_KEYS]))
    from freqinout.core.hf_net_subscription import published_hf_supported
    for key, sessions in sessions_by_entry.items():
        sessions_by_entry[key] = tuple(
            session for session in sessions
            if not session.net_session_key.startswith("discovery-session:")
            or published_hf_supported(session, frequencies.get(session.frequency_resource_key))
        )
    # Keep station-owned empty entries editable; source-only Local meetings
    # should not present an empty, apparently broken HF selection.
    for key in tuple(net_summaries):
        if key.startswith("discovery-net:") and not sessions_by_entry.get(key):
            net_summaries.pop(key)
            sessions_by_entry.pop(key, None)
    meetings = {}
    for key, sessions in sessions_by_entry.items():
        if cancelled.is_set():
            return None
        meetings[key] = tuple(_meeting_summary(session, frequencies.get(session.frequency_resource_key)) for session in sessions)
    requested_entry = preferred_entry or (first.net_entry_key if first else "")
    if first and first.net_session_key.startswith("discovery-session:") and not published_hf_supported(first, frequencies.get(first.frequency_resource_key)):
        notice = "Use Plans > Local Nets to keep this meeting's published mode and calendar rule."
    elif preferred_session_keys and not search.strip() and (not first or requested_entry not in net_summaries):
        notice = "The requested meeting is unavailable. Choose a published net and meeting to continue."
    elif first and (first.retired or not first.active):
        notice = "The requested meeting is retired or unpublished. Choose a published meeting to continue."
    else:
        notice = ""
    return _DirectorySnapshot(
        destinations, MappingProxyType(net_summaries), MappingProxyType(meetings), requested_entry, notice,
    )


def _meeting_summary(session: NetDirectorySession, frequency: FrequencyResource | None) -> _MeetingSummary:
    status = "Retired" if session.retired else "Published"
    where = frequency_where_text(frequency) if frequency else ""
    warning = ""
    if frequency is None or not (frequency.receive_hz or frequency.center_hz):
        warning = "Frequency unavailable. Edit the staged row before saving."
    elif frequency.retired or not frequency.active:
        warning = "Published frequency is retired or unpublished. Review the staged row before saving."
    detail = " · ".join(filter(None, (where, session.service, status)))
    when = session_when_text(session)
    if session.local_start_time and session.duration_minutes is not None:
        try:
            start = datetime.strptime(session.local_start_time, "%H:%M")
            end = start + timedelta(minutes=session.duration_minutes % (24 * 60))
            local_time = f"{start:%H:%M}–{end:%H:%M}"
            if session.timezone:
                local_time = f"{local_time} {session.timezone}"
            when = " · ".join(filter(None, (session.day_utc, session.recurrence, local_time)))
        except ValueError:
            pass
    return _MeetingSummary(session, when, detail, warning)


@dataclass(frozen=True, slots=True)
class _CreateMeetingRequest:
    private_one_time: bool
    name: str
    frequency_key: str
    frequency_hz: str
    day: str
    start: str
    timezone: str


def _create_directory_meeting(
    store: ResourceCatalogStore, request: _CreateMeetingRequest,
) -> tuple[NetDirectoryEntry, NetDirectorySession]:
    source_key = STATION_MANUAL_SOURCE_KEY
    frequency = None
    key = request.frequency_key
    if key:
        if store.get_frequency(key) is None:
            raise CatalogValidationError("The existing frequency key was not found.")
    else:
        center_hz = hz_from_text(request.frequency_hz)
        if center_hz is None or center_hz <= 0:
            raise CatalogValidationError("Provide an existing frequency key or integer frequency Hz.")
        key = new_frequency_resource_key()
        frequency = FrequencyResource(key, source_key, "simplex", "AMATEUR", f"{request.name} frequency", center_hz=center_hz)
    entry = NetDirectoryEntry(
        new_net_entry_key(), source_key, request.name,
        scope="Station private" if request.private_one_time else "Station",
        description="Station-private one-time schedule" if request.private_one_time else None,
    )
    session = NetDirectorySession(
        new_net_session_key(), entry.net_entry_key, source_key, "AMATEUR", key,
        recurrence="One-time" if request.private_one_time else "Weekly", day_utc=request.day or None,
        local_start_time=request.start or None, duration_minutes=60, timezone=request.timezone or "UTC",
    )
    # Validate and resolve existing inputs before asking the catalog owner to write.
    store.ensure_station_source()
    if frequency is not None:
        store.create_frequency(frequency)
    entry = store.create_net_entry(entry)
    return entry, store.create_session(session)


class HfNetSubscriptionDialog(QDialog):
    """Choose a published net, its meetings, and a named HF schedule target."""

    def __init__(self, store: ResourceCatalogStore, settings: object, parent: QWidget | None = None, *, initial_session_keys: Iterable[str] = ()) -> None:
        super().__init__(parent)
        self.store = store
        self._destination_inputs = _destination_inputs(settings)
        self.initial_session_keys = tuple(dict.fromkeys(str(key).strip() for key in initial_session_keys if str(key).strip()))[:MAX_RESULTS]
        self._meeting_choices = dict.fromkeys(self.initial_session_keys, True)
        self._meeting_pages: dict[str, int] = {}
        self.selection: HfNetSubscriptionSelection | None = None
        self._snapshot: _DirectorySnapshot | None = None
        self._current_entry = ""
        self._generation = 0
        self._pending_read: tuple[int, str, tuple[str, ...], str] | None = None
        self._cancel_read: Event | None = None
        self._preferred_session_keys = self.initial_session_keys
        self._preferred_entry = ""
        self._current_results = False
        self._creating = False
        self._closed = False
        self._notice = ""
        self._read_worker = SourceSaveWorker(self, isolated=True)
        self._build_ui()
        self._load_entries()
        self.resize(1000, 700)
        self._screen_fit = WindowScreenFitController(self)

    def _build_ui(self) -> None:
        self.setWindowTitle("Add HF Net")
        layout = QVBoxLayout(self)
        self.title_label = QLabel("Add HF Net from Net Directory", self)
        layout.addWidget(self.title_label)
        self.content_scroll = QScrollArea(self)
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.content_scroll.setFrameShape(QScrollArea.NoFrame)
        self.content_scroll.setAccessibleName("HF net and meeting selection")
        body = QWidget(self.content_scroll)
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self.content_scroll.setWidget(body)
        layout.addWidget(self.content_scroll, 1)

        destination_row = QHBoxLayout()
        destination_label = QLabel("Destination schedule", body)
        destination_row.addWidget(destination_label)
        self.destination_combo = QComboBox(body)
        self.destination_combo.setAccessibleName("Named HF Net schedule destination")
        self.destination_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.destination_combo.setMinimumContentsLength(24)
        self.destination_combo.addItem("Loading named schedules…", "")
        self.destination_combo.setEnabled(False)
        destination_label.setBuddy(self.destination_combo)
        destination_row.addWidget(self.destination_combo, 1)
        self._body_layout.addLayout(destination_row)

        search_host = QWidget(body)
        search_row = WrappingControlLayout(search_host, alignment=Qt.AlignLeft, constrain_width=True)
        self.search_edit = QLineEdit(search_host)
        self.search_edit.setPlaceholderText("Search known nets")
        self.search_edit.setAccessibleName("Search known nets")
        self.search_edit.returnPressed.connect(self._load_entries)
        search_row.addWidget(self.search_edit)
        self.search_btn = QPushButton("Search", search_host)
        self.search_btn.clicked.connect(self._load_entries)
        search_row.addWidget(self.search_btn)
        self.create_net_btn = QPushButton("Create directory net…", search_host)
        self.create_net_btn.setToolTip("Save a station-owned Net Directory entry. Adding it to a schedule is a separate step.")
        self.create_net_btn.clicked.connect(lambda: self._create_net(private_one_time=False))
        self.private_net_btn = QPushButton("Station-private one-time…", search_host)
        self.private_net_btn.setToolTip("Save a station-private one-time directory meeting.")
        self.private_net_btn.clicked.connect(lambda: self._create_net(private_one_time=True))
        search_row.addWidget(self.create_net_btn)
        search_row.addWidget(self.private_net_btn)
        self._body_layout.addWidget(search_host)

        self.entry_heading = NaturalWrapLabel("Choose a net", body)
        self._body_layout.addWidget(self.entry_heading)
        self.entry_rows = SummaryRows(body, scroll=False, page_size=6, selection_mode="single")
        self.entry_rows.setAccessibleName("Published nets")
        self.entry_rows.selectionChanged.connect(self._entry_choice_changed)
        self.entry_rows.activated.connect(self._activate_net)
        self._body_layout.addWidget(self.entry_rows)
        self.session_heading = NaturalWrapLabel("Choose a net to see its meetings", body)
        self._body_layout.addWidget(self.session_heading)
        self.session_hint = NaturalWrapLabel("Switching nets keeps your meeting choices for later review.", body)
        self._body_layout.addWidget(self.session_hint)
        self.session_rows = SummaryRows(body, scroll=False, page_size=25, selection_mode="multi")
        self.session_rows.setAccessibleName("Meetings for the selected net")
        self.session_rows.selectionChanged.connect(self._meeting_choice_changed)
        self._body_layout.addWidget(self.session_rows)
        self._body_layout.addStretch(1)

        self.status_label = NaturalWrapLabel("", self)
        layout.addWidget(self.status_label)
        self.review_label = NaturalWrapLabel("", self)
        layout.addWidget(self.review_label)
        for wrapped in (self.status_label, self.review_label, self.entry_heading, self.session_heading, self.session_hint):
            wrapped.setWordWrap(True)
            wrapped.setTextFormat(Qt.PlainText)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.review_btn = self.buttons.addButton("Add to schedule", QDialogButtonBox.AcceptRole)
        self.review_btn.setDefault(True)
        self.review_btn.clicked.connect(self._accept_draft)
        self.destination_combo.currentIndexChanged.connect(self._update_review_copy)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for button in self.findChildren(QPushButton):
            if button is not self.review_btn:
                button.setAutoDefault(False)
        self.apply_theme()
        self._render_meetings()

    def apply_theme(self) -> None:
        theme = active_app_theme()
        for label in (self.title_label, self.entry_heading, self.session_heading):
            label.setStyleSheet(label_style("text", theme, weight=700))
        for label in (self.status_label, self.review_label, self.session_hint):
            label.setStyleSheet(label_style("muted", theme))
        for control in (self.destination_combo, self.search_edit):
            control.setMinimumHeight(control_height_for_font(control))
        for button, role in ((self.review_btn, "primary"), (self.search_btn, "secondary"),
                             (self.create_net_btn, "secondary"), (self.private_net_btn, "muted"),
                             (self.buttons.button(QDialogButtonBox.Cancel), "muted")):
            button.setMinimumHeight(button_height_for_font(button))
            button.setStyleSheet(button_style(role, theme))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationPaletteChange) and hasattr(self, "buttons"):
            self.apply_theme()

    def _set_notice(self, text: str) -> None:
        self.status_label.setText(soft_wrap_display_text(text))
        self.status_label.setAccessibleName(text)
        self.status_label.setVisible(bool(text))

    def _load_entries(self) -> None:
        if self._closed or self._creating:
            return
        self._generation += 1
        self._current_results = False
        if self._cancel_read is not None:
            self._cancel_read.set()
        self._pending_read = (self._generation, self.search_edit.text(), self._preferred_session_keys, self._preferred_entry)
        self._set_notice(
            "Searching Net Directory… Previous results remain visible."
            if self._snapshot else "Loading named schedules and Net Directory…"
        )
        self._update_controls()
        self._start_read()

    def _start_read(self) -> None:
        if self._closed or self._read_worker.busy or self._pending_read is None:
            return
        generation, search, preferred_sessions, preferred_entry = self._pending_read
        self._pending_read = None
        self._cancel_read = Event()
        self._read_worker.submit(
            _load_directory_snapshot,
            (self.store, self._destination_inputs, search, preferred_sessions, preferred_entry, self._cancel_read),
            lambda snapshot, error: self._finish_read(generation, snapshot, error),
        )

    def _finish_read(self, generation, snapshot, error) -> None:
        if self._closed:
            return
        self._cancel_read = None
        if generation == self._generation:
            if error is not None:
                if self._snapshot is None:
                    self.destination_combo.setItemText(0, "Named schedules unavailable")
                self._set_notice(f"Could not load Net Directory. Use Search to retry. {error}")
            else:
                self._publish_snapshot(snapshot)
                self._current_results = True
                self._set_notice(" ".join(filter(None, (self._notice, snapshot.notice))))
                self._notice = ""
            self._update_controls()
        self._start_read()

    def _publish_snapshot(self, snapshot: _DirectorySnapshot) -> None:
        self._remember_meeting_page()
        prior_destination = self.destination_combo.currentData()
        with QSignalBlocker(self.destination_combo):
            self.destination_combo.clear()
            for key, name in snapshot.destinations:
                self.destination_combo.addItem(name, key)
            if not snapshot.destinations:
                self.destination_combo.addItem("No named HF Net schedule available", "")
            destination_index = self.destination_combo.findData(prior_destination)
            if destination_index >= 0:
                self.destination_combo.setCurrentIndex(destination_index)
        self._snapshot = snapshot
        if snapshot.preferred_entry in snapshot.nets:
            self._current_entry = snapshot.preferred_entry
        elif snapshot.preferred_entry or self._current_entry not in snapshot.nets:
            self._current_entry = ""
        self._preferred_session_keys = ()
        self._preferred_entry = ""
        count = len(snapshot.nets)
        self.entry_heading.setText(f"Choose a net · {count}" if count else "No published nets match this search")
        self.entry_rows.setVisible(bool(count))
        with QSignalBlocker(self.entry_rows):
            self.entry_rows.set_rows(({"key": net.key, "title": net.title, "detail": net.detail}
                                      for net in snapshot.nets.values()), preserve_selection=False)
            if self._current_entry:
                self.entry_rows.set_selected_keys({self._current_entry})
                self.entry_rows.set_current_key(self._current_entry, reveal=bool(snapshot.preferred_entry))
        self._render_meetings()

    def _activate_net(self, key: str) -> None:
        self.entry_rows.set_selected_keys((key,))

    def _entry_choice_changed(self) -> None:
        if not self._current_results:
            return
        key = next(iter(self.entry_rows.selected_keys()), "")
        if key == self._current_entry:
            return
        self._remember_meeting_page()
        self._current_entry = key
        self._render_meetings()
        self._update_review_copy()
        self._body_layout.activate()
        self.content_scroll.ensureWidgetVisible(self.session_heading, 0, self.session_heading.fontMetrics().height())

    def _remember_meeting_page(self) -> None:
        if self._current_entry:
            self._meeting_pages[self._current_entry] = self.session_rows.page()

    def _current_meetings(self) -> tuple[_MeetingSummary, ...]:
        return self._snapshot.meetings.get(self._current_entry, ()) if self._snapshot else ()

    def _render_meetings(self) -> None:
        net = self._snapshot.nets.get(self._current_entry) if self._snapshot else None
        meetings = self._current_meetings()
        heading = "Choose a net to see its meetings"
        if net:
            heading = f"Meetings for {net.title} · {len(meetings)}" if meetings else f"No published meetings for {net.title}"
        self.session_heading.setText(soft_wrap_display_text(heading))
        self.session_heading.setAccessibleName(heading)
        self.session_hint.setVisible(bool(meetings))
        self.session_rows.setVisible(bool(meetings))
        with QSignalBlocker(self.session_rows):
            self.session_rows.set_rows((
                {"key": meeting.session.net_session_key, "title": meeting.title,
                 "detail": meeting.detail, "warning": meeting.warning}
                for meeting in meetings
            ), preserve_selection=False)
            self.session_rows.set_selected_keys(
                key for key in (meeting.session.net_session_key for meeting in meetings)
                if self._meeting_choices.get(key, False)
            )
            self.session_rows.set_page(self._meeting_pages.get(self._current_entry, 0))

    def _meeting_choice_changed(self) -> None:
        checked = self.session_rows.selected_keys()
        for meeting in self._current_meetings():
            key = meeting.session.net_session_key
            selected = key in checked
            if self._meeting_choices.get(key, False) != selected:
                self._meeting_choices[key] = selected
        self._update_review_copy()

    def _selected_sessions(self) -> tuple[NetDirectorySession, ...]:
        if not self._current_results or self._creating:
            return ()
        return tuple(meeting.session for meeting in self._current_meetings()
                     if self._meeting_choices.get(meeting.session.net_session_key, False))

    def _update_controls(self) -> None:
        self.destination_combo.setEnabled(bool(self._snapshot and self._snapshot.destinations) and not self._creating)
        self.entry_rows.setEnabled(self._current_results and not self._creating)
        self.session_rows.setEnabled(self._current_results and not self._creating)
        self.search_edit.setEnabled(not self._creating)
        self.search_btn.setEnabled(not self._creating)
        creating_allowed = not self._creating and not self._read_worker.busy and self._pending_read is None
        self.create_net_btn.setEnabled(creating_allowed)
        self.private_net_btn.setEnabled(creating_allowed)
        self.buttons.button(QDialogButtonBox.Cancel).setEnabled(not self._creating)
        self._update_review_copy()

    def _update_review_copy(self) -> None:
        count = len(self._selected_sessions())
        destination = self.destination_combo.currentData()
        if self._snapshot is None:
            copy = "Choose a saved named destination and published meetings."
        elif not destination:
            copy = "No saved destination schedule. Return to HF Nets, add a row and Save Schedule with a name, then use Add HF Net."
        else:
            meetings = "meeting" if count == 1 else "meetings"
            copy = f"{count} {meetings} selected for '{self.destination_combo.currentText()}'. Review the added rows, then choose Save Schedule in HF Nets."
        self.review_label.setText(soft_wrap_display_text(copy))
        self.review_label.setAccessibleName(copy)
        self.review_btn.setEnabled(bool(count and destination))

    def _accept_draft(self) -> None:
        sessions = self._selected_sessions()
        destination_id = str(self.destination_combo.currentData() or "").strip()
        if not destination_id or not sessions:
            self._update_review_copy()
            return
        self.selection = HfNetSubscriptionSelection(
            destination_id, self.destination_combo.currentText(), tuple(session.net_session_key for session in sessions),
        )
        self.accept()

    def _create_net(self, *, private_one_time: bool) -> None:
        if self._closed or self._creating or self._read_worker.busy:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Station-private one-time net" if private_one_time else "Create Net Directory Entry")
        dialog_layout = QVBoxLayout(dialog)
        form_scroll = QScrollArea(dialog)
        form_scroll.setWidgetResizable(True)
        form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        form_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        form_body = QWidget(form_scroll)
        form = QFormLayout(form_body)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form_scroll.setWidget(form_body)
        dialog_layout.addWidget(form_scroll)
        fields = []
        for label, placeholder in (
            ("Net name", "Net name"), ("Frequency key", "Existing frequency resource key (optional)"),
            ("Frequency Hz", "Create station frequency in integer Hz if no key"), ("Day (UTC)", "Monday or ALL"),
            ("Start", "HH:MM"), ("Timezone", "UTC"),
        ):
            field = QLineEdit(form_body)
            field.setPlaceholderText(placeholder)
            field.setMinimumHeight(control_height_for_font(field))
            fields.append(field)
            form.addRow(label, field)
        fields[-1].setText("UTC")
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, dialog)
        theme = active_app_theme()
        buttons.button(QDialogButtonBox.Save).setText("Create directory entry")
        for button, role in ((QDialogButtonBox.Save, "primary"), (QDialogButtonBox.Cancel, "muted")):
            control = buttons.button(button)
            control.setMinimumHeight(button_height_for_font(control))
            control.setStyleSheet(button_style(role, theme))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        dialog_layout.addWidget(buttons)
        dialog.resize(640, 480)
        dialog._screen_fit = WindowScreenFitController(dialog)
        accepted = dialog.exec() == QDialog.Accepted
        values = tuple(field.text().strip() for field in fields) if accepted else ()
        dialog.deleteLater()
        if not accepted or self._closed:
            return
        self._creating = True
        self._set_notice("Creating station-owned Net Directory meeting…")
        self._update_controls()
        self._read_worker.submit(_create_directory_meeting, (self.store, _CreateMeetingRequest(private_one_time, *values)), self._finish_create)

    def _finish_create(self, result, error) -> None:
        self._creating = False
        if error is not None:
            self._set_notice(f"Cannot create Net Directory meeting: {error}")
            self._update_controls()
            return
        entry, session = result
        self._preferred_session_keys = (session.net_session_key,)
        self._preferred_entry = entry.net_entry_key
        self._meeting_choices[session.net_session_key] = True
        self.search_edit.setText(entry.name)
        self._notice = "Created a station-owned Net Directory meeting. Review it and the named destination before adding."
        self._load_entries()

    def done(self, result: int) -> None:
        if self._creating:
            return
        self._closed = True
        self._generation += 1
        self._pending_read = None
        if self._cancel_read is not None:
            self._cancel_read.set()
        self._read_worker.close()
        super().done(result)


__all__ = ["HfNetSubscriptionDialog", "HfNetSubscriptionSelection", "named_hf_net_destinations"]
