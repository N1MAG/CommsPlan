"""Worker-owned, best-effort scheduling for FLDigi RX pane clearing.

The caller owns worker serialization, bounded RPCs, schedule resolution and all
traffic/identity checks. No pane contents are read or retained here.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Callable, Hashable


@dataclass(frozen=True)
class RxClearConfig:
    inactivity_hours: int = 0
    daily_enabled: bool = False
    daily_lead_minutes: int = 5
    generation: Hashable = 0

    def __post_init__(self) -> None:
        if self.inactivity_hours not in (0, 3, 6, 9, 12, 24, 48):
            raise ValueError("unsupported inactivity interval")
        if self.daily_lead_minutes not in (5, 10, 15):
            raise ValueError("unsupported daily lead")


@dataclass(frozen=True)
class RxClearTransition:
    state: str
    reason: str
    occurrence: str
    generation: Hashable
    daily_date: str
    start_utc: datetime | None


@dataclass(frozen=True)
class RxClearResult:
    status: str
    reasons: tuple[str, ...] = ()
    length: int | None = None
    transitions: tuple[RxClearTransition, ...] = ()


class RxClearState:
    """One instance per radio, called only by its serialized worker.

    ``session`` must identify the endpoint and verified native process. The
    caller must flag any missed coverage, sleep/wake or observed traffic; merely
    calling this method after a long gap does not establish continuous coverage.
    ``ready`` must freshly verify all traffic clearance and ``current`` must
    revalidate settings and captured instance identity immediately before use.
    The journal path is private to this radio and must survive process restarts.
    """

    def __init__(self, radio_id: str, journal_path: str | Path):
        self.radio_id = str(radio_id)
        self.journal_path = Path(journal_path)
        self._session = None
        self._length = None
        self._baseline = None
        self._interval = 0
        self._sample_mono = None
        self._sample_utc = None
        self._transition_reasons: OrderedDict[tuple, str] = OrderedDict()

    def _read_journal(self) -> dict:
        try:
            with self.journal_path.open(encoding="utf-8") as stream:
                raw = stream.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("RX clear journal is too large")
            data = json.loads(raw)
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or data.get("radio") != self.radio_id or not isinstance(data.get("days"), dict):
            raise ValueError("invalid RX clear journal")
        if any(not isinstance(day, str) or not isinstance(record, dict)
               or not isinstance(record.get("status"), str) for day, record in data["days"].items()):
            raise ValueError("invalid RX clear day record")
        return data["days"]

    def _record(self, day: str, occurrence: str, generation: Hashable, status: str,
                start: datetime | None = None) -> None:
        days = self._read_journal()
        days[day] = {"occurrence": str(occurrence), "generation": str(generation), "status": status,
                     "recorded_at": datetime.now(timezone.utc).isoformat()}
        if start is not None:
            days[day]["start"] = start.isoformat()
        days = dict(sorted(days.items())[-400:])
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".rx-clear-", dir=self.journal_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"radio": self.radio_id, "days": days}, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.journal_path)
            directory_fd = os.open(self.journal_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _transition(self, output: list[RxClearTransition], state: str, reason: str,
                    occurrence: str, generation: Hashable, day: str,
                    start: datetime | None) -> None:
        # Do not key on sampled evidence: repeated polling must remain quiet.
        key = (str(occurrence), None if state == "due" else str(generation), state)
        previous = self._transition_reasons.get(key)
        self._transition_reasons[key] = reason
        self._transition_reasons.move_to_end(key)
        if len(self._transition_reasons) > 1024:
            self._transition_reasons.popitem(last=False)
        if previous != reason:
            output.append(RxClearTransition(state, reason, str(occurrence), generation, day, start))

    def _daily(self, config: RxClearConfig, now_utc: datetime,
               daily_start: datetime | None, daily_date: str | None,
               occurrence: str | None, output: list[RxClearTransition], *,
               plan: bool) -> bool:
        if now_utc.utcoffset() is None or (daily_start is not None and daily_start.utcoffset() is None):
            raise ValueError("daily times must be timezone-aware")
        if not config.daily_enabled or not daily_date:
            return False
        days = self._read_journal()
        previous = days.get(daily_date)
        if previous is not None and previous.get("status") == "planned":
            planned_start = datetime.fromisoformat(previous["start"])
            if now_utc >= planned_start:
                old_occurrence = previous["occurrence"]
                old_generation = previous.get("generation", "0")
                if plan:
                    self._record(daily_date, old_occurrence, old_generation, "expired")
                self._transition(output, "expired", "start_passed", old_occurrence,
                                 old_generation, daily_date, planned_start)
                if not plan:
                    return False
                previous = {"status": "expired"}
        handled = (previous is not None and previous.get("status") != "planned") or any(
            occurrence and record.get("occurrence") == occurrence
            and record.get("status") != "planned" for record in days.values()
        )
        if handled or daily_start is None or not occurrence:
            return False
        if now_utc >= daily_start:
            if plan:
                self._record(daily_date, occurrence, config.generation, "expired")
            self._transition(output, "expired", "start_passed", occurrence,
                             config.generation, daily_date, daily_start)
            return False
        if plan and (previous is None or previous.get("start") != daily_start.isoformat()
                     or previous.get("occurrence") != occurrence):
            self._record(daily_date, occurrence, config.generation, "planned", daily_start)
        due = daily_start - timedelta(minutes=config.daily_lead_minutes) <= now_utc
        if due:
            self._transition(output, "due", "daily", occurrence, config.generation,
                             daily_date, daily_start)
        return due

    def observe_deferred(self, *, config: RxClearConfig, now_utc: datetime,
                         daily_start: datetime | None, daily_date: str | None,
                         occurrence: str | None, reason: str) -> RxClearResult:
        """Observe an early exit without probing or creating a clear attempt."""
        transitions: list[RxClearTransition] = []
        try:
            due = self._daily(config, now_utc, daily_start, daily_date, occurrence,
                              transitions, plan=False)
        except (OSError, ValueError, KeyError, TypeError):
            return RxClearResult("Daily journal unavailable")
        if due:
            self._transition(transitions, "deferred", reason, occurrence,
                             config.generation, daily_date, daily_start)
        return RxClearResult("Waiting for receive clearance", transitions=tuple(transitions))

    def poll(self, *, config: RxClearConfig, now_monotonic: float,
             now_utc: datetime, session: Hashable, length_reader: Callable[[], int],
             clear_request: Callable[[], object], ready: Callable[[], bool],
             current: Callable[[], bool], daily_start: datetime | None = None,
             daily_date: str | None = None, occurrence: str | None = None,
             activity: bool = False, coverage_ok: bool = True,
             defer_reason: Callable[[], str] | None = None) -> RxClearResult:
        if now_utc.utcoffset() is None or (daily_start is not None and daily_start.utcoffset() is None):
            raise ValueError("daily times must be timezone-aware")
        transitions: list[RxClearTransition] = []
        try:
            daily_due = self._daily(config, now_utc, daily_start, daily_date, occurrence,
                                    transitions, plan=True)
        except (OSError, ValueError, KeyError, TypeError):
            return RxClearResult("Daily journal unavailable", transitions=tuple(transitions))

        inactivity_identity = None

        def inactivity_transition(state: str, reason: str) -> None:
            if inactivity_identity is not None:
                self._transition(transitions, state, reason, inactivity_identity,
                                 config.generation, "", None)

        def result(status: str, reasons: tuple[str, ...] = (), length: int | None = None,
                   *, deferred: str | None = None) -> RxClearResult:
            if deferred:
                if deferred == "receive_clearance" and defer_reason is not None:
                    try:
                        deferred = defer_reason() or deferred
                    except Exception:
                        pass
                if daily_due:
                    self._transition(transitions, "deferred", deferred, occurrence,
                                     config.generation, daily_date, daily_start)
                inactivity_transition("deferred", deferred)
            return RxClearResult(status, reasons, length, tuple(transitions))
        if not coverage_ok or session is None:
            self._session = self._length = self._baseline = None
            self._sample_mono = self._sample_utc = None
            return result("Waiting for coverage", deferred="coverage")
        if session != self._session or config.inactivity_hours != self._interval:
            self._session, self._length, self._baseline = session, None, None
            self._interval = config.inactivity_hours
        if self._sample_mono is not None:
            elapsed = now_monotonic - self._sample_mono
            wall_elapsed = (now_utc - self._sample_utc).total_seconds()
            if elapsed < 0 or elapsed > 30 or abs(wall_elapsed - elapsed) > 30:
                self._baseline = self._length = None
        self._sample_mono, self._sample_utc = now_monotonic, now_utc
        try:
            length = length_reader()
            if not isinstance(length, int) or isinstance(length, bool) or length < 0:
                raise ValueError("invalid RX pane length")
        except Exception:
            self._length = self._baseline = None
            return result("Waiting for pane length", deferred="pane_length")
        if self._baseline is None or self._length != length or activity:
            self._baseline = now_monotonic
        self._length = length

        idle_due = bool(config.inactivity_hours and now_monotonic - self._baseline >= config.inactivity_hours * 3600)
        reasons = tuple(reason for reason, due in (("inactivity", idle_due), ("daily", daily_due)) if due)
        if idle_due:
            inactivity_identity = f"inactivity:{self._baseline}"
            inactivity_transition("due", "inactivity")
        if not reasons:
            return result("Idle", length=length)
        try:
            initial_ready = bool(ready())
        except Exception:
            initial_ready = False
        try:
            if activity or not initial_ready or not current() or not ready():
                return result("Waiting for receive clearance", reasons, length, deferred="receive_clearance")
            final_length = length_reader()
            if not isinstance(final_length, int) or isinstance(final_length, bool) or final_length < 0:
                raise ValueError("invalid RX pane length")
            if final_length != length:
                self._length, self._baseline = final_length, now_monotonic
                return result("Pane changed", reasons, final_length, deferred="pane_changed")
            # The last checks guard stale requests after the second bounded read.
            if not current() or not ready():
                return result("Waiting for receive clearance", reasons, final_length, deferred="receive_clearance")
        except Exception:
            self._length = self._baseline = None
            return result("Waiting for receive clearance", reasons, deferred="receive_clearance")
        if "daily" in reasons:
            try:
                self._record(daily_date, occurrence, config.generation, "satisfied_empty" if final_length == 0 else "dispatched")
            except (OSError, ValueError, json.JSONDecodeError):
                return result("Daily journal unavailable", reasons, final_length)
            if final_length == 0:
                self._transition(transitions, "completed", "empty_observed", occurrence,
                                 config.generation, daily_date, daily_start)
        # Consume the inactivity request before any possibly ambiguous RPC.
        self._baseline = now_monotonic
        if final_length == 0:
            inactivity_transition("completed", "empty_observed")
            return result("Pane empty observed", reasons, 0)
        try:
            if not current() or not ready():
                if "daily" in reasons:
                    self._transition(transitions, "unconfirmed", "clearance_lost_after_consumed",
                                     occurrence, config.generation, daily_date, daily_start)
                inactivity_transition("unconfirmed", "clearance_lost_after_consumed")
                return result("Waiting for receive clearance", reasons, final_length, deferred="receive_clearance")
            clear_request()
        except Exception:
            self._length = None
            if "daily" in reasons:
                try:
                    self._record(daily_date, occurrence, config.generation, "unconfirmed")
                except (OSError, ValueError, json.JSONDecodeError):
                    pass  # The pre-dispatch record already consumes this attempt.
                self._transition(transitions, "unconfirmed", "clear_outcome_unconfirmed",
                                 occurrence, config.generation, daily_date, daily_start)
            inactivity_transition("unconfirmed", "clear_outcome_unconfirmed")
            return result("Clear outcome unconfirmed", reasons, final_length)
        self._length = None
        if "daily" in reasons:
            try:
                self._record(daily_date, occurrence, config.generation, "requested")
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        if "daily" in reasons:
            self._transition(transitions, "requested", "clear_requested", occurrence,
                             config.generation, daily_date, daily_start)
        inactivity_transition("requested", "clear_requested")
        return result("Clear requested", reasons, final_length)
