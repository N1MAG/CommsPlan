"""Per-radio SWR fault monitoring and persistent local TX lockout."""

from __future__ import annotations

from dataclasses import dataclass, replace
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QLockFile, QObject, QTimer

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SwrBinding:
    radio_id: int
    name: str
    key: str
    rig: object
    js8: object | None = None
    js8_stop_qualified: bool = True
    stop_owned_varac: Callable[[], bool] | None = None


@dataclass(frozen=True)
class SwrState:
    enabled: bool = False
    threshold: float = 3.0
    armed: bool = False
    fault: dict | None = None
    profile_scope: str | None = None
    # None is a legacy journal whose armed bit did not distinguish idle/TX.
    tx_observed: bool | None = False


def _utc():
    return datetime.now(timezone.utc).isoformat()


class SwrJournal:
    def __init__(self, path: Path):
        self.path = path

    def load(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=.5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS protection (endpoint TEXT PRIMARY KEY, state TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS alerts (
                alert_id TEXT, revision INTEGER, endpoint TEXT, event TEXT,
                PRIMARY KEY(alert_id, revision))""")
            states = {}
            for key, raw in db.execute("SELECT * FROM protection"):
                values = json.loads(raw)
                values.setdefault("tx_observed", None)
                if values["tx_observed"] is not None and type(values["tx_observed"]) is not bool:
                    raise ValueError("Invalid SWR TX observation marker")
                states[key] = SwrState(**values)
            return states

    def save(self, key, state, event=None):
        with closing(sqlite3.connect(self.path, timeout=.5)) as db, db:
            db.execute("INSERT OR REPLACE INTO protection VALUES (?, ?)", (key, json.dumps(vars(state), allow_nan=False)))
            if event is not None:
                db.execute("INSERT OR IGNORE INTO alerts VALUES (?, ?, ?, ?)",
                           (event["alert_id"], event["revision"], key, json.dumps(event, allow_nan=False)))


class SwrProtectionController(QObject):
    """Qt presents cached status. Endpoint workers own telemetry, stops and disk writes."""

    def __init__(self, parent, path, render, invalidate, *, profile_directory=None):
        super().__init__(parent)
        self._journal = SwrJournal(path)
        self._profile_directory = Path(profile_directory) if profile_directory is not None else None
        self._profile_scope = None
        self._render = render
        self._invalidate = invalidate
        self._lock = Lock()
        self._states = {}
        self._status = {}
        self._bindings = {}
        self._workers = {}
        self._pending = {}
        self._requests = {}
        self._confirm_power = {}
        self._zero_power = {}
        self._tx_frequency = {}
        self._last_checked_ptt = {}
        self._persisted_trips = set()
        self._journal_errors = set()
        self._js8_lease_until = {}
        self._js8_sessions = {}
        self._stop_at = {}
        self._retry_at = {}
        self._rendered = None
        self._stopping = False
        self._ready = False
        self._startup_error = ""
        self._writer_lock = None
        self._legacy_writer_lock = None
        self._loader = DaemonSerialExecutor(thread_name_prefix="cp-swr-journal")
        self._load = self._loader.submit(self._load_owned_journal)
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _load_owned_journal(self):
        if self._profile_directory is not None:
            self._profile_scope = sha256(str(self._profile_directory.resolve()).encode("utf-8")).hexdigest()
        from freqinout.core.config_paths import (
            get_legacy_station_state_dir, get_station_state_dir, prepare_station_state_dir,
        )
        from freqinout.core.station_state_migration import acquire_legacy_owner, verify_legacy_state

        if self._journal.path == get_station_state_dir() / "swr-protection.sqlite":
            target = prepare_station_state_dir()
            legacy = get_legacy_station_state_dir()
            self._legacy_writer_lock = acquire_legacy_owner(legacy, "swr-protection.sqlite.lock")
            try:
                verify_legacy_state(legacy, target, section="swr")
            except Exception:
                if self._legacy_writer_lock is not None:
                    self._legacy_writer_lock.unlock()
                    self._legacy_writer_lock = None
                raise
        self._journal.path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self._journal.path) + ".lock")
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            if self._legacy_writer_lock is not None:
                self._legacy_writer_lock.unlock()
                self._legacy_writer_lock = None
            raise RuntimeError("Another CommsPlan process owns the station SWR journal")
        self._writer_lock = lock
        return self._journal.load()

    def set_bindings(self, bindings):
        updated = {binding.radio_id: binding for binding in bindings}
        with self._lock:
            self._bindings = updated
        grouped = {}
        for binding in updated.values():
            if binding.rig is not None:
                binding.rig.swr_tx_blocked = lambda key=binding.key: self.blocked(key)
            if binding.js8 is not None:
                grouped.setdefault(binding.js8, set()).add(binding.key)
        for client, keys in grouped.items():
            client.swr_tx_blocked = lambda keys=frozenset(keys): any(self.blocked(key) for key in keys)

    def blocked(self, key):
        with self._lock:
            state = self._states.get(key, SwrState())
            return (self._stopping or not self._ready or state.fault is not None
                    or key in self._journal_errors or (state.enabled and not state.armed))

    def radio_blocked(self, radio_id):
        with self._lock:
            binding = self._bindings.get(radio_id)
            keys = {b.key for b in self._bindings.values()} if radio_id is None else set()
        return self.blocked(binding.key) if binding is not None else any(self.blocked(key) for key in keys)

    def configure(self, radio_id, enabled, threshold):
        if type(enabled) is bool and math.isfinite(threshold) and 1.1 <= threshold <= 9.9:
            self._request(radio_id, ("configure", enabled, threshold))

    def clear(self, radio_id):
        self._request(radio_id, ("clear",))

    def _request(self, radio_id, request):
        binding = self._bindings.get(radio_id)
        if self._ready and not self._stopping and binding is not None:
            self._requests[binding.key] = request

    def _tick(self):
        if self._load is not None and self._load.done():
            try:
                loaded = self._load.result()
                # Readiness alone is not evidence of TX. Retain recovery for
                # observed TX and ambiguous legacy armed-only journals.
                loaded = {key: replace(state, fault=self._fault(None, state.threshold, None, state.profile_scope))
                          if state.fault is None and (state.tx_observed is True
                              or (state.tx_observed is None and state.armed))
                          else replace(state, tx_observed=False) if state.tx_observed is None and not state.fault else state
                          for key, state in loaded.items()}
                with self._lock:
                    self._states = loaded
                    self._ready = True
            except Exception:
                log.exception("SWR journal unavailable")
                self._startup_error = "SWR journal unavailable · TX locked out"
            self._load = None
        if self._ready:
            for key, future in tuple(self._pending.items()):
                if future.done():
                    del self._pending[key]
                    try:
                        future.result()
                    except Exception:
                        log.exception("SWR worker failed for %s", key)
                        prefix = "TX locked out · " if self._state(key).fault else ""
                        self._set_status(key, prefix + "SWR operation failed · check radio")
            for binding in tuple(self._bindings.values()):
                key = binding.key
                state = self._state(key)
                if key in self._pending or not (state.enabled or state.fault or key in self._requests
                                               or key in self._journal_errors or state.tx_observed is True):
                    continue
                if key not in self._workers:
                    self._workers[key] = DaemonSerialExecutor(thread_name_prefix=f"cp-swr-{binding.radio_id}")
                self._pending[key] = self._workers[key].submit(
                    self._poll, binding, self._requests.pop(key, None),
                )
        with self._lock:
            rows = [{"id": b.radio_id, "name": b.name, "enabled": state.enabled,
                     "threshold": state.threshold,
                     "status": self._display_status(b.key, state),
                     "locked_out": state.fault is not None or bool(self._startup_error) or b.key in self._journal_errors,
                     "can_clear": bool(state.fault) and self._ready}
                    for b, state in ((b, self._states.get(b.key, SwrState())) for b in self._bindings.values())]
        if rows != self._rendered:
            self._rendered = rows
            self._render(rows)

    def _state(self, key):
        with self._lock:
            return self._states.get(key, SwrState())

    def _set_status(self, key, status):
        with self._lock:
            self._status[key] = status

    def _display_status(self, key, state):
        if key in self._journal_errors:
            if state.fault:
                return self._status.get(key, "TX locked out · stop pending") + " · safety journal unavailable"
            return "Safety journal unavailable · radio commands held"
        fallback = ("TX locked out · checking stop outcome" if state.fault
                    else "Checking" if not self._ready or state.enabled else "Off")
        status = self._startup_error or self._status.get(key, fallback)
        if not state.fault and time.monotonic() < self._js8_lease_until.get(key, 0):
            return status + " · JS8 hold may remain until its lease expires"
        return status

    def _publish(self, binding, state):
        with self._lock:
            previous = self._states.get(binding.key, SwrState())
            self._states[binding.key] = state
            if state.fault is not None and previous.fault is None:
                self._status[binding.key] = "TX locked out · stop pending"
            radios = [b.radio_id for b in self._bindings.values() if b.key == binding.key]
        if bool(previous.fault) != bool(state.fault) or previous.armed != state.armed:
            for radio_id in radios:
                self._invalidate(radio_id)

    @staticmethod
    def _fault(ratio, threshold, radio_id, profile_scope=None):
        return {"type": "high_swr" if ratio is not None else "swr_recovery_required",
                "alert_id": uuid4().hex, "revision": 1,
                "radio_id": radio_id, "profile_scope": profile_scope,
                "tripped_at": _utc(), "frequency_hz": None,
                "swr": ratio if ratio is not None and math.isfinite(ratio) else None,
                "swr_overrange": ratio is not None and math.isinf(ratio),
                "threshold": threshold, "locked_out": True, "stop": "pending",
                "js8_hold": "unconfirmed"}

    def _record_tx_observation(self, binding, state, ptt):
        """Endpoint worker persists only transitions, before sampling TX SWR."""
        key = binding.key
        if state.tx_observed is ptt and key not in self._journal_errors:
            return state
        if not ptt and state.tx_observed and not self._clear_readback(binding):
            return state
        updated = replace(state, tx_observed=ptt)
        try:
            self._journal.save(key, updated)
        except Exception:
            log.exception("Could not persist SWR TX observation for %s", key)
            self._set_journal_error(key, True)
            # Continue sampling: a known high-SWR reading must still stop TX.
            return state
        self._publish(binding, updated)
        self._set_journal_error(key, False)
        return updated

    def _set_journal_error(self, key, failed):
        with self._lock:
            changed = (key in self._journal_errors) != failed
            if failed:
                self._journal_errors.add(key)
            else:
                self._journal_errors.discard(key)
            radios = [b.radio_id for b in self._bindings.values() if b.key == key]
        if changed:
            for radio_id in radios:
                self._invalidate(radio_id)

    def _poll(self, binding, request):
        key, rig = binding.key, binding.rig
        state = self._state(key)
        if request and request[0] == "configure":
            _, enabled, threshold = request
            if enabled and not all(callable(getattr(rig, field, None)) for field in
                                   ("get_ptt_checked", "get_swr_ratio", "request_tx_stop")):
                self._set_status(key, "SWR telemetry or stop control unavailable")
                return
            state = replace(state, enabled=enabled, threshold=threshold, armed=enabled,
                            profile_scope=self._profile_scope,
                            tx_observed=True if self._last_checked_ptt.get(key) is True else state.tx_observed)
            self._journal.save(key, state)
            self._publish(binding, state)
        if (not state.enabled and state.fault is None and key not in self._journal_errors
                and state.tx_observed is not True):
            self._set_status(key, "Off")
            return
        if state.enabled and not state.armed:
            state = replace(state, armed=True)
            self._journal.save(key, state)
            self._publish(binding, state)
        try:
            ptt = rig.get_ptt_checked()
            if type(ptt) is not bool:
                raise RuntimeError("Unknown PTT")
        except Exception:
            self._zero_power.pop(key, None)
            self._tx_frequency.pop(key, None)
            if state.fault and state.fault["type"] == "high_swr":
                self._reconcile_fault(binding, state, None)
            else:
                self._set_status(key, "TX locked out · PTT unavailable" if state.fault
                                 else "SWR monitoring unavailable")
            return
        self._last_checked_ptt[key] = ptt
        if request and request[0] == "clear" and state.fault:
            if ptt or not self._clear_readback(binding):
                self._set_status(key, "TX locked out · confirm radio receive before clearing")
                return
            self._save_trip(binding, state)
            event = dict(state.fault, revision=state.fault["revision"] + 1, locked_out=False, cleared_at=_utc())
            state = replace(state, fault=None, tx_observed=False)
            self._journal.save(key, state, event)
            self._publish(binding, state)
            self._persisted_trips.discard(event["alert_id"])
            self._confirm_power.pop(key, None)
            self._zero_power.pop(key, None)
            self._stop_at.pop(key, None)
            self._retry_at.pop(key, None)
        if state.fault:
            self._reconcile_fault(binding, state, ptt)
        elif ptt:
            state = self._record_tx_observation(binding, state, True)
            if not state.enabled:
                self._set_status(key, "Off · TX observed; awaiting receive")
                return
            try:
                ratio = rig.get_swr_ratio()
            except Exception:
                self._set_status(key, "SWR reading unavailable during TX")
                return
            if ratio > state.threshold:
                fault = self._fault(ratio, state.threshold, binding.radio_id, self._profile_scope)
                frequency = self._tx_frequency.get(key)
                if frequency is not None and time.monotonic() - frequency[0] <= 1:
                    fault["frequency_hz"] = frequency[1]
                state = replace(state, fault=fault, tx_observed=True)
                self._publish(binding, state)
                self._reconcile_fault(binding, state, True)
            else:
                self._set_status(key, f"Monitoring · SWR {ratio:.2f}:1")
                self._sample_power(binding)
                read_frequency = getattr(rig, "get_swr_tx_frequency", None)
                now = time.monotonic()
                if callable(read_frequency) and now - self._tx_frequency.get(key, (0, None))[0] >= .75:
                    frequency = read_frequency()
                    self._tx_frequency[key] = (now, frequency if type(frequency) is int and frequency > 0 else None)
        else:
            state = self._record_tx_observation(binding, state, False)
            if state.tx_observed is False:
                self._confirm_power.pop(key, None)
            self._tx_frequency.pop(key, None)
            self._set_status(key, "Monitoring" if state.enabled else "Off")

    def _sample_power(self, binding):
        read = getattr(binding.rig, "get_forward_power_watts", None)
        if callable(read):
            try:
                if read() > 0:
                    self._confirm_power[binding.key] = time.monotonic()
            except Exception:
                # A later failed meter read cannot erase observed RF power.
                # Retain it until checked receive/zero power or explicit clear.
                pass

    def _clear_readback(self, binding):
        validate = getattr(binding.rig, "confirm_swr_clear", None)
        try:
            if callable(validate) and validate() is not True:
                return False
            return (binding.key not in self._confirm_power
                    or binding.rig.get_forward_power_watts() == 0)
        except Exception:
            return False

    def _js8_stop_and_hold(self, binding, fault, *, halt):
        client = binding.js8
        if client is None or not binding.js8_stop_qualified:
            return "unavailable"

        def bound():
            with self._lock:
                # Identity matters: a replacement binding can have the same
                # endpoint key but different ownership or qualification.
                peers = tuple(b for b in self._bindings.values() if b.js8 is client)
                return len(peers) == 1 and peers[0] is binding

        if not bound():
            return "binding ambiguous"
        try:
            if not client.is_running:
                client.start()
            session = client.connection_session

            def current():
                return session is not None and client.connection_session is session and bound()

            def read(command, expected, **params):
                if not current():
                    raise RuntimeError("SWR JS8 binding or connection changed")
                response = client.request(command, expect_types=(expected,), timeout_s=.35,
                                          require_id=True, params=params, before_write=current)
                if not current():
                    raise RuntimeError("SWR JS8 binding or connection changed during readback")
                return response.params

            if read("STATION.VERSION", "STATION.VERSION").get("VERSION") != "4.1.0.521":
                return "unavailable"
            if halt:
                read("RIG.TX_HALT", "RIG.TX_HALT")
            state = read("TX.GET_ENABLED", "TX.ENABLED")
            marker = "CP-SWR-" + fault["alert_id"][:24]
            if state.get("ENABLED") is False and state.get("REASON") != marker:
                return "already off"
            response = read("TX.SET_ENABLED", "TX.ENABLED", ENABLED=False, REASON=marker)
            if (response.get("ENABLED") is False and response.get("REMOTE") is True
                    and response.get("REASON") == marker and response.get("HOLD_S") == 300):
                return "leased"
        except Exception:
            pass
        return "unconfirmed"

    def _save_trip(self, binding, state):
        fault = state.fault
        if fault["alert_id"] not in self._persisted_trips:
            self._journal.save(binding.key, state, fault)
            self._persisted_trips.add(fault["alert_id"])

    def _change_fault(self, binding, state, **changes):
        fault = state.fault
        self._save_trip(binding, state)
        fault = dict(fault, **changes, revision=fault["revision"] + 1, observed_at=_utc())
        state = replace(state, fault=fault)
        self._journal.save(binding.key, state, fault)
        self._publish(binding, state)
        return fault

    def _reconcile_fault(self, binding, state, ptt):
        key, fault = binding.key, state.fault
        now = time.monotonic()
        stop_needed = ptt is True or (ptt is None and fault["type"] == "high_swr")
        send_stop = stop_needed and now >= self._stop_at.get(key, 0)
        if send_stop:
            self._stop_at[key] = now + 1
            try:
                if binding.stop_owned_varac is None or not binding.stop_owned_varac():
                    binding.rig.request_tx_stop()
            except Exception:
                log.warning("SWR stop request failed for %s", key, exc_info=True)
        changes = {}
        session = getattr(binding.js8, "connection_session", None)
        if (send_stop or now >= self._retry_at.get(key, 0)
                or session is not self._js8_sessions.get(key)):
            hold = self._js8_stop_and_hold(binding, fault, halt=send_stop)
            # Never stamp an old receipt with a connection that appeared after
            # verification. A replacement session must trigger a fresh probe.
            self._js8_sessions[key] = session
            self._retry_at[key] = now + (60 if hold in ("leased", "already off") else 5)
            changes["js8_hold"] = hold
            if hold == "leased":
                self._js8_lease_until[key] = time.monotonic() + 300
        self._save_trip(binding, state)
        if ptt is False:
            off = False
            power_at = self._confirm_power.get(key)
            if power_at is not None and (now - power_at <= 3 or fault["stop"] == "rf_off_confirmed"):
                try:
                    off = binding.rig.get_forward_power_watts() == 0 and binding.rig.get_ptt_checked() is False
                except Exception:
                    pass
            self._zero_power[key] = self._zero_power.get(key, 0) + 1 if off else 0
            changes["stop"] = "rf_off_confirmed" if self._zero_power[key] >= 2 else "unconfirmed"
        else:
            self._zero_power.pop(key, None)
            changes["stop"] = "unconfirmed"
        if any(fault.get(k) != v for k, v in changes.items()):
            fault = self._change_fault(binding, state, **changes)
        outcome = "RF-off confirmed" if fault["stop"] == "rf_off_confirmed" else "RF-off unconfirmed"
        if ptt is None:
            outcome += " · PTT unavailable"
        ratio = fault["swr"]
        reading = ("SWR overrange" if fault.get("swr_overrange") else
                   f"SWR {ratio}:1" if ratio is not None else "Restart recovery required")
        self._set_status(key, f"TX locked out · {reading} · {outcome} · JS8 {fault['js8_hold']}")

    def stop(self):
        if self._stopping:
            return
        self._stopping = True
        self._timer.stop()
        for key, worker in self._workers.items():
            binding = next((b for b in self._bindings.values() if b.key == key), None)
            worker.submit(self._disarm_on_shutdown, key, binding)
            worker.shutdown(wait=False)
        self._loader.submit(self._finish_shutdown)
        self._loader.shutdown(wait=False)

    def _finish_shutdown(self):
        for worker in self._workers.values():
            worker.await_termination(3)
        if self._writer_lock is not None and not any(w.thread_alive for w in self._workers.values()):
            self._writer_lock.unlock()
            self._writer_lock = None
            if self._legacy_writer_lock is not None:
                self._legacy_writer_lock.unlock()
                self._legacy_writer_lock = None

    def _disarm_on_shutdown(self, key, binding):
        # This runs after the final SWR poll on the same worker. The marker
        # records an interrupted monitor, so a clean close can clear it even
        # if CAT has already gone away. Preserve latched faults and a TX
        # observation that has not been followed by checked PTT off.
        state = self._state(key)
        if (not state.armed and state.tx_observed is not True) or state.fault is not None:
            return
        if self._last_checked_ptt.get(key) is True or state.tx_observed is True:
            if binding is None:
                return
            try:
                if binding.rig.get_ptt_checked() is not False or not self._clear_readback(binding):
                    return
            except Exception:
                return
        try:
            self._journal.save(key, replace(state, armed=False, tx_observed=False))
        except Exception:
            log.exception("Could not close the SWR monitoring journal for %s", key)

    def is_stopped(self):
        return self._stopping and not self._loader.thread_alive and all(
            not worker.thread_alive for worker in self._workers.values())
