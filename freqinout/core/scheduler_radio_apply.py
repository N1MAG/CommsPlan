"""Bounded, resumable radio/modem apply; no Qt, database, sleeps or timers."""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import Event, Lock
from uuid import uuid4
import time
import math
from typing import Callable

from freqinout.core.scheduler_command_safety import apply_fldigi_settings


def _mode(value: object) -> str:
    text = str(value or "").strip().upper().replace("_", "-")
    return {"DIGI": "DATA-U", "DIGITAL": "DATA-U", "DATA": "DATA-U", "DATAU": "DATA-U",
            "PKTUSB": "DATA-U", "USB-D": "DATA-U", "DATA-USB": "DATA-U",
            "DATAL": "DATA-L", "PKTLSB": "DATA-L", "LSB-D": "DATA-L"}.get(text, text)


def expected_traffic_wait(progress: dict) -> bool:
    """Known traffic deferral is informational; missing safety evidence is not."""
    evidence = progress.get("safety_evidence") or {}
    observations = evidence.get("observations") or []
    known_blockers = {"js8_activity", "fldigi_tx", "radio_ptt", "varac_active"}
    return bool(
        progress.get("phase") == "waiting_receive" and not progress.get("blocked")
        and evidence.get("adapters_ready") is True and evidence.get("admission") == "busy"
        and observations
        and all(row.get("fresh") is True and row.get("coverage_ready") is True
                and row.get("reasons_known") is True
                and row.get("unrecognized_blockers", False) is False
                and all(protection.get("kind") in {"exchange", "schedule", "ncs"}
                        for protection in row.get("protections") or ())
                and set(row.get("blockers") or ()) <= known_blockers for row in observations)
        and any(row.get("protections") or row.get("blockers") for row in observations)
    )


def varac_only_uncertainty(evidence: dict) -> bool:
    """Complete fresh resource evidence with only the link state unresolved.

    This qualifies a read-only observation, never mutation or transmit admission.
    """
    rows = evidence.get("observations") or []
    return bool(evidence.get("adapters_ready") is True and rows
        and any("varac_unknown" in row.get("blockers", ()) for row in rows)
        and all(row.get("fresh") is True and row.get("coverage_ready") is True
                and row.get("reasons_known") is True and not row.get("unrecognized_blockers")
                and not row.get("protections")
                and not set(row.get("blockers") or ()) - {"varac_unknown"}
                and (row.get("clear") is True or "varac_unknown" in row.get("blockers", ()))
                for row in rows))


def coordination_wait_kind(progress: dict) -> str:
    """Structured presentation, never safety or deadline authority."""
    try:
        if progress.get("phase") != "waiting_receive" or progress.get("blocked"):
            return ""
        reason = progress.get("deferral_reason")
        rows = (progress.get("safety_evidence") or {}).get("observations") or []
        if (reason in {"tx_coordination_busy", "execution_receive_active"}
                and (progress.get("safety_evidence") or {}).get("adapters_ready") is True
                and rows and all(row.get("fresh") is True and row.get("clear") is True
                    and row.get("coverage_ready") is True and row.get("reasons_known") is True
                    and not row.get("blockers") and not row.get("unrecognized_blockers")
                    and all(item.get("kind") == "exchange" for item in row.get("protections") or ())
                    for row in rows)
                and any(row.get("protections") for row in rows)):
            return "receive"
        if (reason in {"tx_coordination_state_unknown", "tx_coordination_refresh_unavailable",
                       "tx_coordination_refresh_expired", "tx_coordination_binding_unavailable"}
                and all(set(row.get("blockers") or ()) <= {"varac_unknown", "receive_unknown"}
                        and not row.get("unrecognized_blockers")
                        and all(item.get("kind") == "exchange" for item in row.get("protections") or ())
                        for row in rows)):
            return "checking"
        return ""
    except (AttributeError, TypeError, ValueError):
        return ""


@dataclass
class RadioApplyOperation:
    identity: tuple
    radio_id: int | None
    frequency_hz: int
    vfo: str | None
    radio_mode: str | None
    fldigi_mode: str | None
    fldigi_offset: int | None
    apply_radio: bool
    auto_tune: bool
    started_at: float
    timeout_s: float = 60.0
    frequency_tolerance_hz: int = 5
    quiet_verification: bool = False
    companion_required: bool = False
    companion_offset_hz: int | None = None
    attempt_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    _display_wait_checked_at: float | None = field(default=None, init=False)
    _display_targets_match: bool = field(default=False, init=False)
    _cancelled: Event = field(default_factory=Event, init=False, repr=False)
    _step_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _radio_verified: bool = field(default=False, init=False)
    _tune_attempted: bool = field(default=False, init=False)
    _tune_time: float | None = field(default=None, init=False)
    _receive_time: float | None = field(default=None, init=False)
    _admitted_at: float | None = field(default=None, init=False)
    _wait_clock: object | None = field(default=None, init=False, repr=False)
    _wait_credit: float = field(default=0.0, init=False)
    _budget_now: Callable[[], float] = field(default=time.monotonic, init=False, repr=False)
    _observed: dict = field(default_factory=dict, init=False)
    _deferral_reason: str = field(default="", init=False)
    _safety_evidence: dict = field(default_factory=dict, init=False)
    _progress: dict = field(default_factory=lambda: dict(phase="radio", complete=False,
                                                       blocked=False, detail="Applying radio settings", tune_attempted=False), init=False)

    def snapshot(self) -> dict:
        # One atomic reference replacement publishes immutable progress. Never
        # hold a UI-thread lock while a worker is making a bounded endpoint RPC.
        return dict(self._progress)

    def _observe_wait_targets(self, rig, now: float) -> None:
        """Worker-only, rate-limited readback for presentation, never admission.

        A matching target does not grant clearance, complete the operation or
        permit a write. Keep unknown readback visibly pending.
        """
        if self._display_wait_checked_at is not None and 0 <= now - self._display_wait_checked_at < 5.0:
            return
        self._display_wait_checked_at = now
        self._display_targets_match = False
        try:
            if not self._verify_radio(rig):
                return
            if self.fldigi_mode or self.fldigi_offset is not None:
                if not rig.is_fldigi_available():
                    return
                mode, offset = rig.get_fldigi_mode(), rig.get_fldigi_offset()
                self._observed.update(fldigi_mode=mode, fldigi_offset_hz=offset)
                if self.fldigi_mode and str(mode or "").strip().upper() != self.fldigi_mode.strip().upper():
                    return
                if self.fldigi_offset is not None and offset != self.fldigi_offset:
                    return
            self._display_targets_match = True
        except Exception:
            pass

    def _observe_unchanged_targets(self, rig, preflight, now, companion) -> dict | None:
        """Read-only observation, explicitly not admission or apply completion."""
        fence = getattr(preflight, "observation_fence", None)
        if (not self.quiet_verification or self.auto_tune or self._admitted_at is not None
                or self._radio_verified or self._tune_attempted or not callable(fence)):
            return None
        if self._deferral_reason not in {"tx_coordination_state_unknown", "tx_coordination_busy",
                                        "execution_varac_status_unavailable"}:
            return None
        if not varac_only_uncertainty(self._safety_evidence):
            return None
        started = now()
        if fence() is not None:
            return None
        self._display_wait_checked_at = None
        self._observe_wait_targets(rig, started)
        companion_observation = None
        if self._display_targets_match and self.companion_required:
            companion_observation = companion() if callable(companion) else None
            if (companion_observation is None or companion_observation.radio_id != self.radio_id
                    or abs(companion_observation.frequency_hz - self.frequency_hz) > self.frequency_tolerance_hz
                    or (self.companion_offset_hz is not None
                        and companion_observation.offset_hz != self.companion_offset_hz)):
                self._display_targets_match = False
        finished = now()
        if (not self._display_targets_match or not 0 <= finished - started <= 2.0
                or self._cancelled.is_set() or fence() is not None
                or (companion_observation is not None and (not companion_observation.is_current()
                    or not started <= companion_observation.checked_monotonic <= finished))):
            self._display_targets_match = False
            return None
        if companion_observation is not None:
            self._observed.update(js8_freq_hz=companion_observation.frequency_hz,
                js8_offset_hz=companion_observation.offset_hz,
                js8_observation_endpoint=companion_observation.endpoint,
                js8_observation_radio_id=companion_observation.radio_id,
                js8_observation_checked_monotonic=companion_observation.checked_monotonic)
        self._display_wait_checked_at = finished
        result = self._result("observed_targets_match",
            "Current radio and modem targets match; no changes requested. VarAC link clearance remains unverified.")
        # Endpoint lane must not translate this into an applied command result.
        result["observation_only"] = True
        return result

    def cancel(self) -> None:
        self._cancelled.set()
        clock, self._wait_clock = self._wait_clock, None
        if clock is not None:
            try:
                clock.close()
            except Exception:
                pass

    def _wait_sample(self, armed: bool) -> None:
        clock = self._wait_clock
        if clock is None:
            return
        try:
            before = self._budget_now()
            at, credit = clock.start() if armed else clock.stop()
            after = self._budget_now()
            if (not all(math.isfinite(value) for value in (before, at, credit, after))
                    or not before <= at <= after or credit < self._wait_credit
                    or self._admitted_at is None or not 0 <= credit <= after - self._admitted_at + 1e-9):
                raise ValueError("Invalid receive wait clock")
            self._wait_credit = min(credit, max(0.0, after - self._admitted_at))
        except Exception:
            # Accounting failure never extends a control deadline.
            self._wait_clock = None
            self._wait_credit = 0.0
            try:
                clock.close()
            except Exception:
                pass

    def _budget_expired(self, now: float) -> bool:
        if self._admitted_at is None:
            return False
        elapsed = now - self._admitted_at
        return (not math.isfinite(elapsed) or elapsed < self._wait_credit
                or elapsed - self._wait_credit >= self.timeout_s)

    def defer_completion(self, detail: str, *, receive_wait: bool = False) -> dict:
        return self._result("companion", detail, receive_wait=receive_wait)

    def check_safety(self, preflight, now=time.monotonic) -> str | None:
        if self._cancelled.is_set():
            reason = "operation_cancelled"
        elif self._budget_expired(now()):
            reason = "operation_deadline"
        else:
            reason = preflight()
        if reason:
            self._receive_time = None
        self._deferral_reason = str(reason or "")
        self._safety_evidence = {}
        diagnostic = getattr(preflight, "diagnostics", None)
        if callable(diagnostic) and (str(reason or "").startswith("tx_coordination_")
                or reason in {"execution_receive_active", "execution_varac_busy", "execution_varac_status_unavailable"}):
            try:
                value = diagnostic()
                if not isinstance(value, dict):
                    raise ValueError("Invalid coordination detail")
                self._safety_evidence = value
            except Exception:
                self._safety_evidence = {"summary": "Coordination detail unavailable"}
        if reason in {"command_authority_changed", "schedule_occurrence_expired", "operator_schedule_approval_changed"}:
            self.cancel()
        return reason

    def _result(self, phase: str, detail: str, *, complete=False, blocked=False, receive_wait=False) -> dict:
        if ((phase == "waiting_receive" or receive_wait) and self._deferral_reason.startswith("tx_coordination_")
                and self._safety_evidence.get("summary")):
            detail += " · " + str(self._safety_evidence["summary"])
        wait_kind = coordination_wait_kind(dict(phase="waiting_receive" if receive_wait else phase, blocked=blocked,
            deferral_reason=self._deferral_reason, safety_evidence=self._safety_evidence))
        if (wait_kind == "receive" and not self._cancelled.is_set()
                and self._admitted_at is not None
                and self._deferral_reason in {"tx_coordination_busy", "execution_receive_active"}
                and (self._tune_time is None or self._budget_now() - self._tune_time >= 2.0)):
            self._wait_sample(True)
        self._progress = dict(phase=phase, detail=detail, complete=complete,
                              blocked=blocked, tune_attempted=self._tune_attempted,
                              clearance_granted=self._admitted_at is not None,
                              verified_receive_wait_seconds=self._wait_credit,
                              wait_kind=wait_kind,
                              display_targets_match=self._display_targets_match,
                              display_wait_checked_at=self._display_wait_checked_at,
                              safety_evidence=dict(self._safety_evidence),
                              deferral_reason=self._deferral_reason if phase in {"waiting_receive", "observed_targets_match"} or wait_kind else "")
        return {"ok": True, "actual_state": {**self._observed, "radio_apply": self.snapshot()}}

    def advance(self, rig, command, preflight: Callable[[], str | None],
                now: Callable[[], float] = time.monotonic, *, observation_companion=None) -> dict:
        """Perform at most one bounded attempt; caller schedules later attempts.

        The caller owns endpoint serialization and shared-resource reservation.
        Each mutation has a fresh safety/authority fence. Pending is a successful
        *attempt*, never evidence that the complete target has been applied.
        """
        if not self._step_lock.acquire(blocking=False):
            return {"ok": True, "actual_state": {"radio_apply": self.snapshot()}}
        try:
            self._budget_now = now
            # End the yielded interval before any preflight or endpoint I/O.
            self._wait_sample(False)
            if self._cancelled.is_set():
                return self._result("cancelled", "Operation cancelled", blocked=True)
            if self._progress["blocked"] or self._progress["complete"]:
                return {"ok": True, "actual_state": {**self._observed, "radio_apply": self.snapshot()}}
            if self._budget_expired(now()):
                return self._result("blocked", f"Radio/modem apply timed out. Last step: {self._progress['detail']}", blocked=True)

            def guard():
                return self.check_safety(preflight, now)

            reason = guard()
            if reason:
                self._receive_time = None
                if self._cancelled.is_set():
                    return self._result("cancelled", "Operation no longer owns this radio target", blocked=True)
                observation = self._observe_unchanged_targets(rig, preflight, now, observation_companion)
                if observation is not None:
                    return observation
                if (self.quiet_verification and not self.companion_required and self._admitted_at is None
                        and reason == "tx_coordination_busy"
                        and expected_traffic_wait(dict(phase="waiting_receive", safety_evidence=self._safety_evidence))):
                    self._observe_wait_targets(rig, now())
                else:
                    self._display_targets_match = False
                return self._result("waiting_receive", "Waiting for verified receive/safety: " + str(reason))

            if self._admitted_at is None:
                # Waiting on receive/coordination is not a control attempt.
                self._admitted_at = now()
                factory = getattr(preflight, "receive_wait_clock", None)
                try:
                    self._wait_clock = factory() if callable(factory) else None
                except Exception:
                    self._wait_clock = None

            if not self._radio_verified:
                matches = self._verify_radio(rig)
                mode_mismatch = (self._observed.get("radio_mode") is not None
                                 and _mode(self._observed["radio_mode"]) != _mode(self.radio_mode))
                if not self.apply_radio and not matches:
                    actual_hz = self._observed.get("flrig_freq_hz")
                    actual_vfo = self._observed.get("flrig_vfo")
                    if ((actual_hz is not None and abs(actual_hz - self.frequency_hz) > self.frequency_tolerance_hz)
                            or (self.vfo and actual_vfo and actual_vfo.upper() != self.vfo.upper())):
                        return self._result("blocked", "Radio moved before modem correction; review target and resume", blocked=True)
                    if actual_hz is None or (self.vfo and not actual_vfo) or (self.radio_mode and not self._observed.get("radio_mode")):
                        return self._result("radio", "Radio readback unavailable; modem correction pending")
                if self.apply_radio or (not matches and mode_mismatch):
                    if guard():
                        return self._result("radio", "Radio apply waiting for safety", receive_wait=True)
                    setter = getattr(rig, "set_frequency_guarded", None)
                    fence = getattr(preflight, "rig_fence", preflight)
                    applied = (setter(command, lambda: self.check_safety(fence, now))
                               if callable(setter) else rig.set_frequency(command))
                    if not applied:
                        return self._result("radio", "Radio settings could not be applied; retry pending")
                reason = guard()
                if reason:
                    return self._result("radio", "Radio verification pending: " + str(reason), receive_wait=True)
                if not self._verify_radio(rig):
                    return self._result("radio", "Radio frequency, VFO or mode readback does not match; retry pending")
                self._radio_verified = True

            if self.auto_tune and not self._tune_attempted:
                reason = guard()
                if reason:
                    return self._result("waiting_receive", "Tuning waiting for verified receive: " + str(reason))
                # Persist BEFORE the RPC: a lost response must never re-key RF.
                self._tune_attempted = True
                self._tune_time = now()
                if guard():
                    return self._result("cancelled", "Authority changed before tuning; retry explicitly", blocked=True)
                try:
                    tune = getattr(rig, "tune_guarded", None)
                    applied = tune(getattr(preflight, "fence", None)) if callable(tune) else rig.tune()
                    if not applied:
                        return self._result("blocked", "Antenna tuning outcome is unknown; inspect radio before retrying", blocked=True)
                except Exception:
                    return self._result("blocked", "Antenna tuning outcome is unknown; inspect radio before retrying", blocked=True)
                return self._result("waiting_receive", "Radio settings verified; waiting for tuning to finish and verified receive")

            reason = guard()
            if reason:
                self._receive_time = None
                return self._result("waiting_receive", "Radio settings verified; waiting for receive: " + str(reason))
            if self._tune_time is not None:
                # tune() returning does not prove that PTT has asserted/cleared.
                # Wait out initial assertion latency, then require separated,
                # fresh receive observations. No sleep or held worker lane.
                if now() - self._tune_time < 2.0:
                    return self._result("waiting_receive", "Waiting for antenna tuning to settle")
                if self._receive_time is None:
                    self._receive_time = now()
                    return self._result("waiting_receive", "Confirming stable receive after tuning")
                if now() - self._receive_time < 1.0:
                    return self._result("waiting_receive", "Confirming stable receive after tuning")

            if not self._verify_radio(rig):
                return self._result("blocked", "Radio moved from the target during modem apply; review tuning and retry", blocked=True)
            if not rig.is_fldigi_available():
                return self._result("modem", "Radio settings verified; FLDigi is unavailable, modem settings pending")
            current_mode = rig.get_fldigi_mode()
            current_offset = rig.get_fldigi_offset()
            self._observed.update(fldigi_mode=current_mode, fldigi_offset_hz=current_offset)
            if self.fldigi_mode and str(current_mode or "").strip().upper() != self.fldigi_mode.strip().upper():
                reason = guard()
                if reason:
                    return self._result("modem", "FLDigi mode pending: " + str(reason), receive_wait=True)
                if not apply_fldigi_settings(rig, self.fldigi_mode, None, preflight):
                    return self._result("modem", "FLDigi mode apply failed; retry pending")
                # Changing modem can alter carrier; read it again before apply.
                current_offset = rig.get_fldigi_offset()
            if self.fldigi_offset is not None and current_offset != self.fldigi_offset:
                reason = guard()
                if reason:
                    return self._result("modem", "FLDigi offset pending: " + str(reason), receive_wait=True)
                if not apply_fldigi_settings(rig, None, self.fldigi_offset, preflight):
                    return self._result("modem", "FLDigi offset apply failed; retry pending")
            current_mode = rig.get_fldigi_mode()
            current_offset = rig.get_fldigi_offset()
            self._observed.update(fldigi_mode=current_mode, fldigi_offset_hz=current_offset)
            reason = guard()
            if reason:
                return self._result("modem", "FLDigi verification pending: " + str(reason), receive_wait=True)
            if (self.fldigi_mode and str(current_mode or "").strip().upper() != self.fldigi_mode.strip().upper()) or (
                self.fldigi_offset is not None and current_offset != self.fldigi_offset
            ):
                return self._result("modem", "FLDigi mode/offset readback does not match; retry pending")
            self._observed.update(checked_ts=time.time(), flrig_ptt_known=True,
                                  flrig_ptt_active=False, fldigi_available=True)
            return self._result("complete", "Radio and FLDigi settings verified", complete=True)
        except Exception as exc:
            return self._result("modem" if self._radio_verified else "radio", "Readback/apply unavailable; retry pending: " + str(exc))
        finally:
            self._step_lock.release()

    def _verify_radio(self, rig) -> bool:
        frequency = rig.get_vfo_frequency()
        vfo = rig.get_active_vfo() if self.vfo else None
        mode = rig.get_radio_mode() if self.radio_mode else None
        self._observed.update(flrig_freq_hz=frequency, flrig_vfo=vfo, radio_mode=mode)
        return bool(frequency is not None and abs(int(frequency) - self.frequency_hz) <= self.frequency_tolerance_hz
                    and (not self.vfo or str(vfo or "").upper() == self.vfo.upper())
                    and (not self.radio_mode or _mode(mode) == _mode(self.radio_mode)))


def apply_wait_reason(progress: dict) -> str:
    """Translate the actual guard; independent diagnostics cannot replace it."""
    code = str(progress.get("deferral_reason") or "")
    reasons = {
        "execution_varac_status_unavailable": "VarAC connection state is unverified",
        "execution_varac_busy": "VarAC activity or PTT is blocking changes",
        "execution_receive_active": "Receive traffic is active",
        "tx_coordination_refresh_unavailable": "A fresh coordination check could not finish",
        "tx_coordination_refresh_expired": "The coordination check expired before settings could be applied",
        "tx_coordination_binding_unavailable": "This radio's coordination binding is not ready",
        "execution_ptt_unavailable": "Radio PTT could not be verified",
        "swr_tx_lockout": "SWR protection requires receive recovery review",
    }
    if code in reasons:
        if code in {'execution_varac_status_unavailable', 'execution_varac_busy'}:
            from freqinout.core.varac_diagnostics import reason_text
            evidence = (progress.get('safety_evidence') or {}).get('varac_check') or {}
            detail = reason_text(evidence.get('code')) if isinstance(evidence, dict) else ''
            if detail:
                return reasons[code] + ': ' + detail
        return reasons[code]
    if code.startswith("tx_coordination_"):
        summary = str((progress.get("safety_evidence") or {}).get("summary") or "")
        if summary:
            from freqinout.core.varac_diagnostics import reason_text
            details = set()
            from itertools import islice
            rows = (progress.get('safety_evidence') or {}).get('observations', ())
            for row in islice(rows if isinstance(rows, (tuple, list)) else (), 128):
                if not isinstance(row, dict):
                    continue
                values = row.get('varac_diagnostics', ())
                for item in islice(values if isinstance(values, (tuple, list)) else (), 128):
                    if (isinstance(item, dict) and type(item.get('radio_id')) is int
                            and reason_text(item.get('code'))):
                        details.add(f"VarAC (radio {item['radio_id']}): {reason_text(item['code'])}")
            return summary + (' · ' + ' '.join(sorted(details)) if details else '')
    return str(progress.get("detail") or "Waiting for verified receive/safety")
