from __future__ import annotations

import datetime
from contextlib import contextmanager
import faulthandler
import itertools
import json
import os
import platform
import sys
import threading
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Optional
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer

from freqinout.core.config_paths import get_config_dir
from freqinout.core.logger import log


_DIAGNOSTIC_SECRET_KEYS = {
    "password",
    "passphrase",
    "token",
    "secret",
    "credential",
    "credentials",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "cookie",
}


def cache_safe_diagnostic_snapshot(
    value: object,
    *,
    max_items: int = 64,
    max_depth: int = 3,
    max_text: int = 240,
) -> dict[str, object]:
    """Copy a bounded diagnostic mapping while removing credential material.

    This helper is intentionally pure: it performs no database, filesystem,
    network, Qt, or process inspection.  It is suitable for snapshots
    published by background services and later consumed by the UI watchdog.
    """

    seen: set[int] = set()

    def clean(item: object, depth: int) -> object:
        if depth > max_depth:
            return "<depth limit>"
        if item is None or isinstance(item, (bool, int, float)):
            return item
        if isinstance(item, str):
            text = item.replace("\x00", "")
            return text[:max(1, int(max_text))]
        identity = id(item)
        if identity in seen:
            return "<cycle>"
        seen.add(identity)
        try:
            if isinstance(item, Mapping):
                output: dict[str, object] = {}
                for raw_key, raw_value in itertools.islice(item.items(), max(1, int(max_items))):
                    key = str(raw_key)[:80]
                    key_norm = key.casefold().replace("-", "_")
                    if any(secret in key_norm for secret in _DIAGNOSTIC_SECRET_KEYS):
                        output[key] = "<redacted>"
                    else:
                        output[key] = clean(raw_value, depth + 1)
                return output
            if isinstance(item, (list, tuple, set, frozenset)):
                return [
                    clean(entry, depth + 1)
                    for entry in itertools.islice(iter(item), max(1, int(max_items)))
                ]
            return str(item)[:max(1, int(max_text))]
        finally:
            seen.discard(identity)

    cleaned = clean(value, 0)
    return cleaned if isinstance(cleaned, dict) else {"value": cleaned}


@contextmanager
def _atomic_diagnostic_report(path: Path, *, max_reports: int, pattern: str):
    """Publish only complete reports; failed captures never evict old evidence."""
    partial = path.with_name(f".{path.name}.{uuid4().hex}.partial")
    try:
        with partial.open("x", encoding="utf-8") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        partial.replace(path)
    except BaseException:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    # Retention is best-effort and applies only after successful publication.
    try:
        reports = sorted(path.parent.glob(pattern))
        stale_reports = [report for report in reports if report != path]
        for stale in stale_reports[:max(0, len(reports) - max_reports)]:
            try:
                stale.unlink()
            except OSError:
                pass
    except OSError as exc:
        log.debug("Diagnostic report retention failed for %s: %s", path.parent, exc)


class UiEventLoopWatchdog(QObject):
    """
    Record a diagnostic thread dump if the Qt event loop stops ticking.

    The heartbeat timer belongs to the UI thread. A daemon monitor thread only
    reads timestamps and writes dumps, so it can still report when the UI thread
    is too busy to write normal performance spans.
    """

    def __init__(
        self,
        parent: Optional[QObject] = None,
        *,
        heartbeat_interval_ms: int = 1000,
        stall_threshold_sec: float = 8.0,
        check_interval_sec: float = 2.0,
        report_cooldown_sec: float = 60.0,
        max_reports: int = 8,
    ) -> None:
        super().__init__(parent)
        self._heartbeat_interval_ms = max(250, int(heartbeat_interval_ms))
        self._stall_threshold_sec = max(2.0, float(stall_threshold_sec))
        self._check_interval_sec = max(0.5, float(check_interval_sec))
        self._report_cooldown_sec = max(5.0, float(report_cooldown_sec))
        self._max_reports = max(1, int(max_reports))
        self._lock = threading.Lock()
        self._last_heartbeat = time.monotonic()
        self._last_report = 0.0
        self._phase = "event_loop"
        self._running = False
        self._stop_event = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._diagnostic_snapshot: Optional[dict[str, object]] = None
        self._timer = QTimer(self)
        self._timer.setInterval(self._heartbeat_interval_ms)
        self._timer.timeout.connect(self._beat)

    def publish_diagnostic_snapshot(self, snapshot: Mapping[str, object] | None) -> None:
        """Publish a pure cache snapshot for later watchdog consumption.

        A producer should call this after it has gathered its own state.  The
        watchdog thread then reads this bounded copy rather than invoking a
        potentially expensive service method while writing a hang dump.
        """

        safe = cache_safe_diagnostic_snapshot(snapshot or {})
        with self._lock:
            self._diagnostic_snapshot = safe

    def start(self, *, phase: str = "event_loop") -> None:
        if self._running:
            return
        if phase not in {"startup", "event_loop"}:
            raise ValueError("Unknown UI watchdog phase")
        self._running = True
        self._stop_event.clear()
        with self._lock:
            self._phase = phase
            self._last_heartbeat = time.monotonic()
            self._last_report = 0.0
        self._timer.start()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="freqinout-ui-watchdog",
            daemon=True,
        )
        self._monitor_thread.start()
        log.info(
            "UI watchdog started (threshold=%.1fs, heartbeat=%dms)",
            self._stall_threshold_sec,
            self._heartbeat_interval_ms,
        )

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        try:
            if self._timer.isActive():
                self._timer.stop()
        except Exception:
            pass
        monitor = self._monitor_thread
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=0.25)
        self._monitor_thread = None

    def _beat(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._phase != "event_loop":
                # A startup-delay report must not suppress a genuine first-
                # pump stall through the old phase's report cooldown.
                self._last_report = 0.0
            self._phase = "event_loop"
            self._last_heartbeat = now

    def begin_event_loop(self) -> None:
        """Arm before show/first pump; construction time is a separate phase."""
        with self._lock:
            if not self._running or self._phase == "event_loop":
                return
            self._phase = "event_loop"
            self._last_heartbeat = time.monotonic()
            self._last_report = 0.0

    def _claim_stall(self, now: float) -> tuple[float, str] | None:
        with self._lock:
            stale_for = now - self._last_heartbeat
            if (not self._running or stale_for < self._stall_threshold_sec
                    or self._last_report and now - self._last_report < self._report_cooldown_sec):
                return None
            self._last_report = now
            return stale_for, self._phase

    def _diagnostics_for_dump(self) -> dict[str, object]:
        with self._lock:
            cached = dict(self._diagnostic_snapshot or {})
        if cached:
            return cache_safe_diagnostic_snapshot(cached)
        # Hang capture must remain cache-only even before the first publisher
        # tick. Calling a service provider here could reproduce the lock or
        # endpoint wait that the watchdog is trying to diagnose.
        return {"state": "not_published"}

    def _monitor_loop(self) -> None:
        while self._running:
            if self._stop_event.wait(self._check_interval_sec):
                break
            claimed = self._claim_stall(time.monotonic())
            if claimed is not None:
                self._write_hang_dump(claimed[0], phase=claimed[1])

    def _write_hang_dump(self, stale_for: float, *, phase: str | None = None) -> Optional[Path]:
        path = None
        if phase is None:
            with self._lock:
                phase = self._phase
        try:
            dump_dir = Path(get_config_dir()) / "ui_hang_dumps"
            dump_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
            path = dump_dir / f"fio_ui_hang_{stamp}_{os.getpid()}.txt"
            with _atomic_diagnostic_report(path, max_reports=self._max_reports,
                                           pattern="fio_ui_hang_*.txt") as handle:
                handle.write("CommsPlan startup delay watchdog report\n" if phase == "startup"
                             else "CommsPlan UI hang watchdog report\n")
                handle.write(f"UTC: {stamp}\n")
                handle.write(f"PID: {os.getpid()}\n")
                handle.write(f"Python: {sys.version.replace(chr(10), ' ')}\n")
                handle.write(f"Platform: {platform.platform()}\n")
                handle.write(f"Watchdog phase: {phase}\n")
                handle.write(f"Startup preparation elapsed: {stale_for:.3f} seconds\n" if phase == "startup"
                             else f"UI heartbeat stale for: {stale_for:.3f} seconds\n")
                diagnostics = self._diagnostics_for_dump()
                handle.write("\nScheduler diagnostics:\n")
                handle.write(json.dumps(diagnostics, indent=2, sort_keys=True, default=str)[:24000])
                handle.write("\n")
                handle.write("\nThread dump:\n")
                handle.flush()
                faulthandler.dump_traceback(file=handle, all_threads=True)
            if phase == "startup":
                log.warning("UI watchdog detected slow startup preparation; wrote %s", path)
            else:
                log.error("UI watchdog detected an event-loop stall; wrote %s", path)
            return path
        except Exception as e:
            log.error("UI watchdog failed to write hang dump at %s: %s", path, e)
            return None


class ProcessCpuWatchdog:
    """Capture bounded evidence when FIO consumes sustained process CPU.

    Sampling uses Python's process and monotonic clocks only.  It performs no
    database, endpoint, process-list, or Qt work, and it emits nothing during
    normal operation.  A sustained threshold crossing writes one redacted
    diagnostic/stack report, then observes a cooldown.
    """

    def __init__(
        self,
        *,
        sample_interval_sec: float = 1.0,
        high_cpu_percent: float = 75.0,
        consecutive_samples: int = 3,
        report_cooldown_sec: float = 60.0,
        max_reports: int = 10,
    ) -> None:
        self._sample_interval_sec = max(0.25, float(sample_interval_sec))
        self._high_cpu_percent = max(5.0, float(high_cpu_percent))
        self._consecutive_samples_required = max(1, int(consecutive_samples))
        self._report_cooldown_sec = max(5.0, float(report_cooldown_sec))
        self._max_reports = max(1, int(max_reports))
        self._lock = threading.Lock()
        self._diagnostic_snapshot: Optional[dict[str, object]] = None
        self._running = False
        self._stop_event = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._last_wall_time = 0.0
        self._last_process_time = 0.0
        self._last_report = 0.0
        self._consecutive_high = 0
        self._sample_error_reported = False

    def publish_diagnostic_snapshot(self, snapshot: Mapping[str, object] | None) -> None:
        safe = cache_safe_diagnostic_snapshot(snapshot or {})
        with self._lock:
            self._diagnostic_snapshot = safe

    def start(self) -> None:
        if self._running or str(os.getenv("FREQINOUT_CPU_WATCHDOG", "1")).strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return
        self._running = True
        self._stop_event.clear()
        self._last_wall_time = time.monotonic()
        self._last_process_time = time.process_time()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="freqinout-cpu-watchdog",
            daemon=True,
        )
        self._monitor_thread.start()
        log.info(
            "CPU watchdog started (threshold=%.0f%%, samples=%d, interval=%.1fs)",
            self._high_cpu_percent,
            self._consecutive_samples_required,
            self._sample_interval_sec,
        )

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        monitor = self._monitor_thread
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=0.25)
        self._monitor_thread = None

    def _monitor_loop(self) -> None:
        while self._running:
            if self._stop_event.wait(self._sample_interval_sec):
                break
            wall_now = time.monotonic()
            process_now = time.process_time()
            wall_delta = max(0.000001, wall_now - self._last_wall_time)
            process_delta = max(0.0, process_now - self._last_process_time)
            self._last_wall_time = wall_now
            self._last_process_time = process_now
            cpu_percent = (process_delta / wall_delta) * 100.0
            try:
                self._observe_cpu(cpu_percent, wall_now)
            except Exception as exc:
                # Never let diagnostic instrumentation create a retry/log loop.
                if not self._sample_error_reported:
                    self._sample_error_reported = True
                    log.warning("CPU watchdog sample failed; further errors suppressed: %s", exc)
                if self._stop_event.wait(self._sample_interval_sec):
                    break

    def _observe_cpu(self, cpu_percent: float, now_monotonic: float) -> bool:
        if float(cpu_percent) < self._high_cpu_percent:
            self._consecutive_high = 0
            return False
        self._consecutive_high += 1
        if self._consecutive_high < self._consecutive_samples_required:
            return False
        if now_monotonic - self._last_report < self._report_cooldown_sec:
            return False
        self._last_report = now_monotonic
        self._consecutive_high = 0
        path = self._write_hotspot_dump(float(cpu_percent))
        if path is not None:
            log.warning(
                "CPU_HOTSPOT|process_cpu_percent=%.1f|dump=%s",
                cpu_percent,
                path,
            )
            return True
        return False

    def _diagnostics_for_dump(self) -> dict[str, object]:
        with self._lock:
            cached = dict(self._diagnostic_snapshot or {})
        return cache_safe_diagnostic_snapshot(cached) if cached else {"state": "not_published"}

    @staticmethod
    def _thread_stack_snapshot(*, max_threads: int = 64, max_frames: int = 32) -> tuple[str, dict[str, int]]:
        frames = sys._current_frames()
        threads = {
            int(thread.ident): (str(thread.name), thread.native_id)
            for thread in threading.enumerate()
            if thread.ident is not None
        }
        sections: list[str] = []
        hot_locations: Counter[str] = Counter()
        for ident, frame in itertools.islice(frames.items(), max(1, int(max_threads))):
            name, native_id = threads.get(int(ident), ("unknown", None))
            extracted = traceback.extract_stack(frame, limit=max(1, int(max_frames)))
            sections.append(f'\nThread {name!r} id={ident} native_id={native_id}:\n')
            sections.extend(traceback.format_list(extracted))
            for entry in reversed(extracted):
                normalized = str(entry.filename).replace("\\", "/")
                if "/freqinout/" in normalized and not normalized.endswith("/ui_watchdog.py"):
                    hot_locations[f"{Path(normalized).name}:{entry.lineno}:{entry.name}"] += 1
                    break
        return "".join(sections), dict(hot_locations.most_common(24))

    def _write_hotspot_dump(self, cpu_percent: float) -> Optional[Path]:
        path = None
        try:
            dump_dir = Path(get_config_dir()) / "cpu_hotspots"
            dump_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
            path = dump_dir / f"fio_cpu_hotspot_{stamp}_{os.getpid()}.txt"
            stacks, hot_locations = self._thread_stack_snapshot()
            with _atomic_diagnostic_report(path, max_reports=self._max_reports,
                                           pattern="fio_cpu_hotspot_*.txt") as handle:
                handle.write("CommsPlan sustained CPU hotspot report\n")
                handle.write(f"UTC: {stamp}\n")
                handle.write(f"PID: {os.getpid()}\n")
                handle.write(f"Python: {sys.version.replace(chr(10), ' ')}\n")
                handle.write(f"Platform: {platform.platform()}\n")
                handle.write(f"Process CPU: {cpu_percent:.1f}% of one logical core\n")
                handle.write("\nLikely active CommsPlan locations (one bounded frame per thread):\n")
                handle.write(json.dumps(hot_locations, indent=2, sort_keys=True)[:12000])
                handle.write("\n\nCached service diagnostics:\n")
                handle.write(
                    json.dumps(
                        self._diagnostics_for_dump(),
                        indent=2,
                        sort_keys=True,
                        default=str,
                    )[:24000]
                )
                handle.write("\n\nBounded Python thread stacks:\n")
                handle.write(stacks[:120000])
                handle.write("\n")
            return path
        except Exception as exc:
            log.error("CPU watchdog failed to write hotspot dump at %s: %s", path, exc)
            return None
