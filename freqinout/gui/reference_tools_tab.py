"""Offline operator reference workspace; owns only ephemeral presentation state."""
from __future__ import annotations

from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QTabWidget, QPushButton
from freqinout.core.operator_reference_tools import TimeConversion
from freqinout.gui.reference_tools_controller import ReferenceToolsController
from freqinout.gui.reference_tools_view import TimeConverterView, PhoneticAlphabetView
from freqinout.gui.help_registry import resolve_help_host


class ReferenceToolsWorkspace(QWidget):
    def __init__(self, parent=None, *, local_timezone=None):
        super().__init__(parent)
        self._local_timezone = local_timezone
        self._active = False
        self._closed = False
        self._catalog_loaded = False
        self._last_result = None
        self.controller = ReferenceToolsController(self)
        self.controller.completed.connect(self._completed)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addStretch()
        help_button = QPushButton("Help", self)
        help_button.clicked.connect(self._open_help)
        header.addWidget(help_button)
        layout.addLayout(header)
        self.tabs = QTabWidget(self)
        self.time_view = TimeConverterView(self)
        self.phonetic_view = PhoneticAlphabetView(self)
        self.tabs.addTab(self.time_view, "UTC / Timezones")
        self.tabs.addTab(self.phonetic_view, "Phonetic alphabet")
        layout.addWidget(self.tabs)
        self.time_view.convert_requested.connect(self._convert)
        self.time_view.swap_requested.connect(self._swap)
        self.time_view.now_requested.connect(self._now)
        self.time_view.inputs_changed.connect(self._inputs_changed)
        self.tabs.currentChanged.connect(self._sync_activation)

    def set_tab_active(self, active):
        self._active = bool(active) and not self._closed
        self._sync_activation()

    def _sync_activation(self, *_):
        active = self._active and self.tabs.currentIndex() == 0 and not self._closed
        self.controller.set_active(active)
        self.time_view.set_busy(False)
        if active and not self._catalog_loaded:
            self.time_view.set_ready(False, "Loading timezone names…")
            self.controller.load_catalog()

    def _inputs_changed(self):
        self.controller.invalidate()
        self._last_result = None
        self.time_view.set_busy(False)
        self.time_view.mark_stale()

    def _convert(self):
        self._last_result = None
        self.time_view.mark_stale()
        try:
            wall, source, target, fold = self.time_view.input_values()
            generation = self.controller.convert(wall, source, target, fold=fold)
            self.time_view.set_busy(generation is not None)
        except Exception as error:
            self.time_view.show_error(error)

    def _now(self):
        self._inputs_changed()
        _, source, _, _ = self.time_view.input_values()
        self.time_view.set_busy(self.controller.current_time(source) is not None)

    def _swap(self):
        wall, source, target, _ = self.time_view.input_values()
        result = self._last_result
        self.controller.invalidate()
        self.time_view.set_busy(False)
        if result is None:
            self.time_view.set_inputs(wall, target, source)
            self.time_view.mark_stale()
            return
        swapped = TimeConversion(result.target, result.source, result.to_zone, result.from_zone)
        self.time_view.set_inputs(swapped.source.replace(tzinfo=None), target, source, swapped.source.fold)
        self._last_result = swapped
        self.time_view.show_result(swapped)

    def _completed(self, kind, generation, result, error):
        self.time_view.set_busy(False)
        if error is not None:
            if kind == "catalog":
                self.time_view.set_ready(False, "Timezone names could not be loaded. Reopen this tab to retry.")
            self.time_view.show_error(error)
            return
        if kind == "catalog":
            names, now, detected_zone = result
            self.time_view.set_catalog(names, self._local_timezone or detected_zone, now)
            self._catalog_loaded = True
        elif kind == "now":
            _, source, target, _ = self.time_view.input_values()
            self.time_view.set_inputs(result.target.replace(tzinfo=None), source, target, result.target.fold)
            self.time_view.mark_stale()
        elif kind == "conversion":
            self._last_result = result
            self.time_view.show_result(result)

    def apply_theme(self, theme=None):
        self.time_view.apply_theme()
        self.phonetic_view.apply_theme()

    def _open_help(self):
        host = resolve_help_host(self)
        if host is not None:
            host.open_context_help("tab.reference-tools")

    def shutdown(self):
        self._closed = True
        self._active = False
        return self.controller.shutdown()
