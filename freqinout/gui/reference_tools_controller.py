"""Bounded worker owner for the offline reference tools (no station I/O)."""
from __future__ import annotations

from datetime import datetime, timezone
from PySide6.QtCore import QObject, Signal, QTimeZone
from freqinout.core.operator_reference_tools import timezone_conversion, timezone_names
from freqinout.gui.bounded_snapshot_worker import SnapshotWorkerController


def utc_now():
    return datetime.now(timezone.utc)


class ReferenceToolsController(QObject):
    completed = Signal(str, int, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = False
        self._closed = False
        self._generation = 0
        self._request_kind = ""
        self._worker = None

    def set_active(self, active: bool):
        self._active = bool(active) and not self._closed
        if not self._active:
            self.invalidate()

    def invalidate(self):
        self._generation += 1

    def load_catalog(self):
        def read():
            names = timezone_names()
            local_zone = bytes(QTimeZone.systemTimeZoneId()).decode("utf-8")
            return names, utc_now(), local_zone
        return self._submit("catalog", read)

    def current_time(self, from_zone):
        def read():
            wall = utc_now().replace(second=0, microsecond=0, tzinfo=None)
            return timezone_conversion(wall, "UTC", from_zone)
        return self._submit("now", read)

    def convert(self, wall, from_zone, to_zone, *, fold=None):
        # Inputs are immutable detached values, never GUI controls or Settings.
        return self._submit("conversion", lambda: timezone_conversion(wall, from_zone, to_zone, fold=fold))

    def _submit(self, kind, reader):
        if not self._active or self._closed:
            return None
        if self._worker is None:
            self._worker = SnapshotWorkerController(self, self._accept)
        self._generation += 1
        self._request_kind = kind
        self._worker.request(self._generation, reader)
        return self._generation

    def _accept(self, generation, result, error):
        if self._active and not self._closed and generation == self._generation:
            self.completed.emit(self._request_kind, generation, result, error)

    def shutdown(self):
        self._closed = True
        self.set_active(False)
        if self._worker is not None:
            return self._worker.stop()
        return True
