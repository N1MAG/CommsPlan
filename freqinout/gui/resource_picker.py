"""Reusable bounded resource picker and presentation helpers."""

from __future__ import annotations

from typing import Callable, Iterable, Mapping

from PySide6.QtCore import Qt, Signal, QEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QVBoxLayout,
    QWidget,
    QBoxLayout,
)

from freqinout.core.resource_catalog_models import FrequencyResource, NetDirectorySession
from freqinout.core.frequency_reference import frequency_mhz_text, frequency_programming_text
from freqinout.core.resource_catalog_store import (
    MAX_RESULTS,
    STATION_MANUAL_SOURCE_KEY,
    ResourceCatalogStore,
)
from freqinout.gui.resource_record_rows import ResourceRecord, ResourceRecordRows
from freqinout.gui.theme import (
    active_app_theme,
    button_height_for_font,
    button_style,
    control_height_for_font,
    label_style,
)



def source_display_labels(
    store: ResourceCatalogStore, source_keys: Iterable[str]
) -> Mapping[str, str]:
    """Resolve a bounded source-key collection without one database read per row."""
    keys = tuple(dict.fromkeys(str(key or "").strip() for key in source_keys if str(key or "").strip()))
    try:
        sources = store.sources_by_keys(keys)
    except Exception:
        sources = {}
    return {
        key: str(getattr(sources.get(key), "label", "") or "").strip()
        or "Catalog source unavailable"
        for key in keys
    }


def source_display_label(store: ResourceCatalogStore, source_key: str) -> str:
    """Return one operator-facing source name, never its opaque storage key."""
    return source_display_labels(store, (source_key,)).get(source_key, "Catalog source unavailable")


def populate_source_combo(
    combo: QComboBox, store: ResourceCatalogStore, selected_key: str | None = None
) -> None:
    """Populate a mutable-source selector with friendly labels and opaque data."""
    key = str(selected_key or STATION_MANUAL_SOURCE_KEY).strip()
    sources = tuple(
        source
        for source in store.list_sources(limit=MAX_RESULTS)
        if source.source_kind == "station" and not source.read_only
    )
    choices = [(source.label, source.source_key) for source in sources]
    choice_keys = {choice_key for _label, choice_key in choices}
    if key and key not in choice_keys and selected_key:
        selected = store.sources_by_keys((key,)).get(key)
        if selected is not None:
            choices.append((selected.label, selected.source_key))
        else:
            choices.append(("Catalog source unavailable", key))
    if key == STATION_MANUAL_SOURCE_KEY and key not in choice_keys:
        choices.append(("Station Resources", key))
    choices.sort(key=lambda item: (item[0].casefold(), item[1]))
    prior = combo.blockSignals(True)
    try:
        combo.clear()
        for label, source_key in choices:
            combo.addItem(label, source_key)
        if key:
            index = combo.findData(key)
            combo.setCurrentIndex(index)
    finally:
        combo.blockSignals(prior)


def populate_frequency_combo(
    combo: QComboBox, store: ResourceCatalogStore, selected_key: str | None = None
) -> None:
    """Populate a frequency selector with readable labels and opaque key data."""
    rows = store.list_frequencies(active=None, limit=MAX_RESULTS)
    prior = combo.blockSignals(True)
    try:
        combo.clear()
        combo.addItem("Choose a frequency", None)
        for resource in rows:
            combo.addItem(
                frequency_caption_text(resource),
                resource.frequency_resource_key,
            )
        key = str(selected_key or "").strip()
        if key:
            index = combo.findData(key)
            if index < 0:
                combo.addItem("Frequency unavailable", key)
                index = combo.count() - 1
            combo.setCurrentIndex(index)
    finally:
        combo.blockSignals(prior)


def frequency_where_text(resource: FrequencyResource) -> str:
    """Return a concise display value; keys and Hz remain the comparison API."""
    if resource.resource_kind == "band_range":
        return f"{frequency_mhz_text(resource.lower_hz or 0)}–{frequency_mhz_text(resource.upper_hz or 0)}"
    receive = resource.receive_hz or resource.center_hz
    transmit = resource.transmit_hz
    if receive is None:
        return "Frequency unavailable"
    if transmit is not None and transmit != receive:
        return f"RX {frequency_mhz_text(receive)} · TX {frequency_mhz_text(transmit)}"
    return frequency_mhz_text(receive)


def frequency_caption_text(resource: FrequencyResource) -> str:
    """Join a frequency's label and exact value for a single UI caption."""
    label = resource.label
    receive = resource.receive_hz or resource.center_hz
    if resource.frequency_resource_key.startswith("discovery-net-frequency:") and receive is not None:
        # The published bundle adds its own rounded MHz field to the label.
        name, separator, suffix = label.rpartition(" · ")
        if separator and name and suffix == f"{receive / 1_000_000:g} MHz":
            label = name
    return f"{label} · {frequency_where_text(resource)}"


def resource_status_text(resource: FrequencyResource) -> str:
    if resource.retired:
        return "Retired"
    if not resource.active:
        return "Unlisted"
    return "Listed"


def session_when_text(session: NetDirectorySession) -> str:
    parts = [part for part in (getattr(session, "day_utc", None), session.recurrence, session.local_start_time, session.timezone) if part]
    return " · ".join(parts) or "Timing not published"


class ResourcePicker(QDialog):
    """Modal, bounded picker usable by Local Nets and HF subscription flows."""

    frequency_selected = Signal(object)

    def __init__(self, store: ResourceCatalogStore, parent: QWidget | None = None, *, service: str | None = None,
                 async_reads: bool = False, profile_identity=None) -> None:
        super().__init__(parent)
        self.store = store
        self.service = service
        self.selected_resource: FrequencyResource | None = None
        self._read_worker = None
        self._query_generation = 0
        self._pending_query = None
        self._closed = False
        self._profile_identity = profile_identity
        self._reference_keys = frozenset()
        self._page_identity = None
        self._page_offset = 0
        self._total = 0
        self._adopting = False
        self._displayed_rows = ()
        self._results_current = not async_reads
        if async_reads:
            from freqinout.gui.source_save_worker import SourceSaveWorker
            self._read_worker = SourceSaveWorker(self, isolated=True)
        self.setWindowTitle("Choose Frequency Resource")
        self._build_ui()
        self.refresh_results()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        heading = QLabel("Choose a reusable frequency resource")
        self.heading = heading
        layout.addWidget(heading)
        copy = QLabel(
            "Choose a frequency for this draft. Choosing a published reference saves a station copy."
            if self._read_worker is not None else
            "Search the station catalog. Selecting a resource does not tune a radio or evaluate transmit eligibility."
        )
        copy.setWordWrap(True)
        layout.addWidget(copy)
        search_row = QHBoxLayout()
        self.search_row = search_row
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search label, channel, frequency, locality, or coverage")
        self.search_edit.setAccessibleName("Search frequency catalog")
        self.search_edit.returnPressed.connect(self.refresh_results)
        search_row.addWidget(self.search_edit, 1)
        self.search_btn = QPushButton("Search", self)
        self.search_btn.clicked.connect(self.refresh_results)
        search_row.addWidget(self.search_btn)
        layout.addLayout(search_row)
        if self._read_worker is not None:
            self.table = ResourceRecordRows(("Label", "Service", "Where", "Status"), self)
            self.table.setAccessibleName("Local frequency choices")
            self.table.activated.connect(lambda *_: self._accept_selected())
        else:
            self.table = QTableWidget(0, 4, self)
            self.table.setHorizontalHeaderLabels(["Label", "Service", "Where", "Status"])
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.table.setSelectionMode(QAbstractItemView.SingleSelection)
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.table.itemDoubleClicked.connect(lambda *_: self._accept_selected())
            self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.previous_btn = QPushButton("Previous", self)
        self.next_btn = QPushButton("Next", self)
        self.previous_btn.clicked.connect(lambda: self._queue_query(max(0, self._page_offset - MAX_RESULTS)))
        self.next_btn.clicked.connect(lambda: self._queue_query(self._page_offset + MAX_RESULTS))
        if self._read_worker is not None:
            paging = QHBoxLayout()
            paging.addStretch(1)
            paging.addWidget(self.previous_btn)
            paging.addWidget(self.next_btn)
            layout.addLayout(paging)
            self.search_edit.textChanged.connect(self._on_search_changed)
        else:
            self.previous_btn.hide()
            self.next_btn.hide()
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, self)
        self.cancel_btn = buttons.button(QDialogButtonBox.Cancel)
        choose = buttons.addButton("Choose", QDialogButtonBox.AcceptRole)
        self.choose_btn = choose
        choose.clicked.connect(self._accept_selected)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.apply_theme()

    def apply_theme(self) -> None:
        theme = active_app_theme()
        self.heading.setStyleSheet(label_style("text", theme, weight=700))
        self.status_label.setStyleSheet(label_style("muted", theme))
        if self._read_worker is not None:
            self.table.apply_theme(theme)
        else:
            self.table.setStyleSheet(f"QTableWidget {{ gridline-color: {theme['border']}; }}")
        self.search_edit.setMinimumHeight(control_height_for_font(self.search_edit))
        if self._read_worker is None:
            self.table.verticalHeader().setDefaultSectionSize(
                control_height_for_font(self.table, vertical_padding=10, floor=1)
            )
        for button in self.findChildren(QPushButton):
            button.setMinimumHeight(button_height_for_font(button))
            if button.text() == "Search":
                button.setStyleSheet(button_style("primary", theme))
        self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        compact = self.width() > 0 and self.width() < max(700, self.fontMetrics().horizontalAdvance("Choose a reusable frequency resource") * 20)
        self.search_row.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self.apply_theme()

    def refresh_results(self) -> None:
        if self._closed or self._adopting:
            return
        if self._read_worker is not None:
            self._queue_query(0)
            return
        rows = self.store.list_frequencies(search=self.search_edit.text(), service=self.service, limit=MAX_RESULTS)
        self._publish_rows(rows)

    def _on_search_changed(self):
        self._query_generation += 1
        self._pending_query = None
        self._results_current = False
        self._update_actions()
        self.status_label.setText("Search to load matching frequencies.")

    def _queue_query(self, offset):
        if self._closed or self._adopting:
            return
        self._query_generation += 1
        self._pending_query = (self._query_generation, self.search_edit.text(), offset)
        self._results_current = False
        self._update_actions()
        self.status_label.setText('Loading catalog… Previous results remain visible.')
        self._start_read()

    def _start_read(self):
        if self._closed or self._read_worker.busy or self._pending_query is None:
            return
        from freqinout.core.local_net_workspace_service import prepare_local_frequency_choices
        generation, search, offset = self._pending_query
        self._pending_query = None
        arguments = (str(self.store.db_path), self._profile_identity, search, self.service)
        self._read_worker.submit(prepare_local_frequency_choices,
            (*arguments, offset) if offset else arguments,
            lambda result, error: self._on_read(generation, offset, result, error))

    def _on_read(self, generation, offset, result, error):
        if self._closed:
            return
        if generation == self._query_generation:
            if error is not None:
                self.status_label.setText(f'Could not load catalog: {error}. Use Search to retry.')
            else:
                self._page_offset = offset
                self._total = result.total
                self._page_identity = result.profile_identity
                self._profile_identity = self._profile_identity or result.profile_identity
                self._reference_keys = result.reference_keys
                self._results_current = True
                self._publish_rows(result.rows)
                self._update_actions()
        self._start_read()

    def _update_actions(self):
        ready = self._results_current and not self._adopting
        self.choose_btn.setEnabled(ready and bool(self._displayed_rows))
        self.previous_btn.setEnabled(ready and self._page_offset > 0)
        self.next_btn.setEnabled(ready and self._page_offset + len(self._displayed_rows) < self._total)

    def _publish_rows(self, rows):
        self._displayed_rows = tuple(rows)
        if self._read_worker is not None:
            records = tuple(ResourceRecord(resource.frequency_resource_key,
                (resource.label, resource.service, frequency_where_text(resource),
                 "Published reference" if resource.frequency_resource_key in self._reference_keys else resource_status_text(resource)),
                resource) for resource in rows)
            previous_key = self.table.current_key()
            retained = any(record.key == previous_key for record in records)
            self.table.set_rows(records, current_key=previous_key if retained else records[0].key if records else None)
            if not retained:
                self.table.verticalScrollBar().setValue(0)
            else:
                self.table.set_current_key(previous_key)
        else:
            self.table.setRowCount(len(rows))
            for row_index, resource in enumerate(rows):
                status = "Published reference" if resource.frequency_resource_key in self._reference_keys else resource_status_text(resource)
                values = (resource.label, resource.service, frequency_where_text(resource), status)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(Qt.UserRole, resource)
                    self.table.setItem(row_index, column, item)
        if self._read_worker is not None:
            self.status_label.setText(
                f"Showing {self._page_offset + 1}–{self._page_offset + len(rows)} of {self._total} frequencies"
                if rows else "No frequencies match this search."
            )
        else:
            self.status_label.setText(f"Showing {len(rows)} result{'s' if len(rows) != 1 else ''}; catalog results are limited to {MAX_RESULTS}.")
        if rows and self._read_worker is None:
            self.table.selectRow(0)

    def _accept_selected(self) -> None:
        if self._adopting:
            return
        if not self._results_current:
            self.status_label.setText('Wait for the current catalog search, or retry Search.')
            return
        if self._read_worker is not None:
            record = self.table.record(self.table.current_key())
            resource = record.payload if record is not None else None
        else:
            selected = self.table.selectedItems()
            resource = self.table.item(selected[0].row(), 0).data(Qt.UserRole) if selected else None
        if resource is None:
            self.status_label.setText("Choose one frequency resource first.")
            return
        if not isinstance(resource, FrequencyResource):
            return
        if self._read_worker is not None:
            from freqinout.core.frequency_discovery import adopt_reference_frequencies

            self._set_adopting(True)
            self.status_label.setText("Preparing the selected frequency…")
            if not self._read_worker.submit(
                adopt_reference_frequencies, (self.store, (resource,), self._page_identity), self._on_adoption,
            ):
                self._on_adoption(None, RuntimeError("The catalog worker is busy"))
            return
        self._accept_resource(resource)

    def _set_adopting(self, adopting):
        self._adopting = adopting
        for widget in (self.cancel_btn, self.search_edit, self.search_btn, self.table):
            widget.setEnabled(not adopting)
        self._update_actions()

    def _on_adoption(self, result, error):
        self._set_adopting(False)
        if error is not None:
            self.status_label.setText(f"Could not choose this frequency: {error}")
            return
        self._accept_resource(result[0])

    def _accept_resource(self, resource):
        self.selected_resource = resource
        self.frequency_selected.emit(resource)
        self.accept()

    def reject(self):
        if not self._adopting:
            super().reject()

    def closeEvent(self, event):
        if self._adopting:
            event.ignore()
            return
        super().closeEvent(event)

    def done(self, result):
        if self._adopting:
            return
        self._closed = True
        self._query_generation += 1
        self._pending_query = None
        if self._read_worker is not None:
            self._read_worker.close()
        super().done(result)


def choose_frequency_resource(store: ResourceCatalogStore, parent: QWidget | None = None, *, service: str | None = None,
                              async_reads: bool = False, profile_identity=None) -> FrequencyResource | None:
    picker = ResourcePicker(store, parent, service=service, async_reads=async_reads, profile_identity=profile_identity)
    return picker.selected_resource if picker.exec() == QDialog.Accepted else None


__all__ = [
    "ResourcePicker",
    "choose_frequency_resource",
    "frequency_caption_text",
    "frequency_mhz_text",
    "frequency_programming_text",
    "frequency_where_text",
    "populate_frequency_combo",
    "populate_source_combo",
    "resource_status_text",
    "session_when_text",
    "source_display_label",
    "source_display_labels",
]
