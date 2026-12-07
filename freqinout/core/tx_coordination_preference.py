"""Persist radio-scoped TX Coordination intent off the Qt thread."""

import logging

from PySide6.QtCore import QObject, Qt, Signal, Slot

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.core.settings_manager import SettingsManager

log = logging.getLogger(__name__)
PREFERENCE_KEY = "tx_coordination_by_radio"


class TxCoordinationPreference(QObject):
    _saved = Signal(int, int, bool, object)
    _radios_loaded = Signal(int, object)

    def __init__(self, parent, set_intent, render, settings_views, render_radios=None):
        super().__init__(parent)
        self._set_intent = set_intent
        self._render = render
        self._settings_views = settings_views
        self._render_radios = render_radios
        self._radios_revision = 0
        self._revisions: dict[int, int] = {}
        self._stopping = False
        self._worker = DaemonSerialExecutor(thread_name_prefix="cp-tx-preference")
        self._saved.connect(self._complete, Qt.ConnectionType.QueuedConnection)
        self._radios_loaded.connect(self._complete_radios, Qt.ConnectionType.QueuedConnection)

    def refresh_radios(self, load_profiles):
        if not self._stopping:
            self._radios_revision += 1
            self._worker.submit(self._load_radios, self._radios_revision, load_profiles)

    def _load_radios(self, revision, load_profiles):
        try:
            profiles = load_profiles()
            radios = [(int(row["id"]), row["name"]) for row in profiles
                      if row.get("device_class") != "observer"]
        except Exception:
            log.exception("Could not load TX Coordination radio choices")
        else:
            self._radios_loaded.emit(revision, radios)

    @Slot(int, object)
    def _complete_radios(self, revision, radios):
        if not self._stopping and revision == self._radios_revision and self._render_radios is not None:
            self._render_radios(radios)

    def request(self, radio_id: int, enabled: bool):
        if self._stopping:
            return
        if not enabled:
            self._set_intent(radio_id, False)
        else:
            self._render(radio_id, True, "Saving")
        revision = self._revisions.get(radio_id, 0) + 1
        self._revisions[radio_id] = revision
        self._worker.submit(self._persist, radio_id, revision, enabled)

    def initialize_legacy(self, radio_id: int | None):
        """Record the upgrade once, even when legacy intent cannot be assigned."""
        if radio_id is not None:
            self.request(radio_id, True)
        else:
            self._worker.submit(self._persist, 0, 0, False)

    def _persist(self, radio_id, revision, enabled):
        try:
            settings = SettingsManager(runtime_worker=True)
            try:
                stored = settings.get(PREFERENCE_KEY, {})
                preferences = dict(stored) if isinstance(stored, dict) else {}
                if radio_id:
                    preferences[str(radio_id)] = enabled
                settings.set(PREFERENCE_KEY, preferences)
            finally:
                settings.close()
        except Exception:
            log.exception("Could not save TX Coordination preference")
            self._saved.emit(radio_id, revision, enabled, None)
        else:
            self._saved.emit(radio_id, revision, enabled, preferences)

    @Slot(int, int, bool, object)
    def _complete(self, radio_id, revision, enabled, preferences):
        if self._stopping:
            return
        if preferences is not None:
            for settings in self._settings_views:
                settings.remember_committed_value(PREFERENCE_KEY, preferences)
        if revision != self._revisions.get(radio_id):
            return
        if preferences is None:
            self._render(radio_id, False, "Setup needed · could not save preference")
            return
        if enabled:
            self._set_intent(radio_id, True)

    def stop(self):
        self._stopping = True
        self._worker.shutdown(wait=False)

    def is_stopped(self):
        return self._stopping and not self._worker.thread_alive
