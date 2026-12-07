"""Opt-in, bounded aggregate timing for coordination investigations.

The gate is read once when an instance is constructed. No worker or timer is
created; completed spans opportunistically publish at most once per 30 seconds.
Only enumerated labels and numeric identifiers cross the metrics boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import os
import threading
import time

from freqinout.core import perf_metrics


class Stage(str, Enum):
    SAMPLE_TOTAL = "sample_total"
    JS8_TX = "js8_tx"
    FLDIGI_TX = "fldigi_tx"
    JS8_RECEIVE = "js8_receive"
    FLDIGI_RECEIVE = "fldigi_receive"
    VARAC = "varac"
    RIG_PTT = "rig_ptt"
    REFRESH_QUEUE = "refresh_queue"
    REFRESH_TOTAL = "refresh_total"
    PREFLIGHT_REFRESH = "preflight_refresh"
    TICKET_CACHE = "ticket_cache"


class Result(str, Enum):
    OK = "ok"
    EXCEPTION = "exception"
    DEADLINE = "deadline"
    SESSION_UNQUALIFIED = "session_unqualified"
    TX_ACTIVE = "tx_active"
    RECEIVE_UNAVAILABLE = "receive_unavailable"
    RECEIVE_ACTIVE = "receive_active"
    VARAC_UNVERIFIED = "varac_unverified"
    VARAC_ACTIVE = "varac_active"
    SAMPLE_UNQUALIFIED = "sample_unqualified"
    PTT_BUSY = "ptt_busy"
    QUEUE_BUSY = "queue_busy"
    TIMEOUT = "timeout"
    INVALIDATED = "invalidated"
    FRESH_HIT = "fresh_hit"
    MISS = "miss"


class Mode(str, Enum):
    COMMAND = "command"
    PERIODIC = "periodic"


MAX_GROUPS = 128
MAX_COUNT = 2_147_483_647
MAX_TOTAL_MS = 1e15
MIN_FLUSH_SECONDS = 30.0
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "enabled"})


@dataclass
class _Totals:
    count: int = 0
    wall_ms: float = 0.0
    thread_cpu_ms: float = 0.0
    queue_wait_ms: float = 0.0


class CoordinationDiagnostics:
    """Aggregate completed stages; invalid dimensions are rejected.

    Snapshot covers the current, not-yet-flushed interval. Once the group cap
    is reached, new dimensions are dropped until the next flush. Existing
    groups continue to accumulate. No caller-provided strings are emitted.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get("CP_COORDINATION_DIAGNOSTICS", "").strip().lower() in _TRUE_VALUES
        self._groups: dict[tuple[Stage, Result, int, Mode], _Totals] = {}
        self._lock = threading.Lock()
        self._last_flush = 0.0
        if self.enabled:
            try:
                self._last_flush = time.monotonic()
            except Exception:
                self.enabled = False

    def span(self, stage: Stage, radio_id: int, *, mode: Mode, queue_wait_ms: float = 0.0) -> "_Span":
        return _Span(self, stage, radio_id, mode, queue_wait_ms)

    @staticmethod
    def _valid(stage: Stage, result: Result, radio_id: int, mode: Mode, *times: float) -> bool:
        return (isinstance(stage, Stage) and isinstance(result, Result) and isinstance(mode, Mode)
                and type(radio_id) is int and 0 < radio_id <= 2_147_483_647
                and all(type(value) in (int, float) and 0 <= value <= MAX_TOTAL_MS and math.isfinite(value)
                        for value in times))

    def record(self, stage: Stage, result: Result, radio_id: int, *, wall_ms: float,
               thread_cpu_ms: float, mode: Mode, queue_wait_ms: float = 0.0) -> bool:
        if not self.enabled:
            return False
        if not self._valid(stage, result, radio_id, mode, wall_ms, thread_cpu_ms, queue_wait_ms):
            return False
        with self._lock:
            key = (stage, result, radio_id, mode)
            totals = self._groups.get(key)
            if totals is None:
                if len(self._groups) >= MAX_GROUPS:
                    return False
                totals = self._groups[key] = _Totals()
            totals.count = min(MAX_COUNT, totals.count + 1)
            totals.wall_ms = min(MAX_TOTAL_MS, totals.wall_ms + wall_ms)
            totals.thread_cpu_ms = min(MAX_TOTAL_MS, totals.thread_cpu_ms + thread_cpu_ms)
            totals.queue_wait_ms = min(MAX_TOTAL_MS, totals.queue_wait_ms + queue_wait_ms)
        self.flush()
        return True

    def snapshot(self) -> dict[tuple[Stage, Result, int, Mode], dict[str, int | float]]:
        with self._lock:
            return {key: vars(value).copy() for key, value in self._groups.items()}

    def flush(self, *, force: bool = False) -> bool:
        """Publish aggregates; force is for controlled benchmark/test teardown."""
        if not self.enabled:
            return False
        with self._lock:
            now = time.monotonic()
            if not self._groups or (not force and now - self._last_flush < MIN_FLUSH_SECONDS):
                return False
            groups, self._groups = self._groups, {}
            self._last_flush = now
        for (stage, result, radio_id, mode), totals in groups.items():
            try:
                perf_metrics.emit_span(
                    "coordination.aggregate", totals.wall_ms,
                    meta={"stage": stage.value, "result": result.value, "radio_id": radio_id,
                          "mode": mode.value, "count": totals.count, "thread_cpu_ms": totals.thread_cpu_ms,
                          "queue_wait_ms": totals.queue_wait_ms},
                )
            except Exception:
                # Diagnostics must never change coordination behavior.
                pass
        return True


class _Span:
    def __init__(self, owner: CoordinationDiagnostics, stage: Stage, radio_id: int, mode: Mode,
                 queue_wait_ms: float) -> None:
        self._owner = owner
        self._stage = stage
        self._radio_id = radio_id
        self._mode = mode
        self._queue_wait_ms = queue_wait_ms
        self.result = Result.OK
        self._start = None

    def __enter__(self) -> "_Span":
        if self._owner.enabled:
            try:
                self._start = (time.perf_counter_ns(), time.thread_time_ns())
            except Exception:
                self._start = None
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._start is not None:
            try:
                wall = max(0, time.perf_counter_ns() - self._start[0]) / 1_000_000
                cpu = max(0, time.thread_time_ns() - self._start[1]) / 1_000_000
                self._owner.record(self._stage, Result.EXCEPTION if exc_type else self.result,
                                   self._radio_id, wall_ms=wall, thread_cpu_ms=cpu, mode=self._mode,
                                   queue_wait_ms=self._queue_wait_ms)
            except Exception:
                # The instrumented work and its exception retain their semantics.
                pass
        return False


# Shared per-process aggregate; only startup environment enables collection.
diagnostics = CoordinationDiagnostics()
