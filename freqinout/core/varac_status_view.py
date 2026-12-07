"""Cache-only presentation of one configured VarAC instance's evidence.

This projection is informational. It does not grant transmit, tuning, modem,
or RF authority; safety decisions continue to use their own fresh evidence.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import time


@dataclass(frozen=True)
class VaracStatusView:
    state: str
    label: str
    detail: str
    running: bool | None
    positive_activity: bool
    checked_monotonic: float


def _stamp(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) and result > 0 else 0.0


def _identity(value: object) -> bool:
    return (isinstance(value, tuple) and len(value) == 2
            and type(value[0]) is int and value[0] > 0
            and type(value[1]) in (int, float) and _stamp(value[1]) > 0)


def _activity(status: Mapping) -> tuple[str, bool]:
    """Extract positive source observations without inventing a QSO."""
    reason = str(status.get("reason") or "").strip().lower()
    if status.get("bbs_session_active") is True:
        return "QSO-BBS", True
    if status.get("waiting_for_frequency") is True:
        return "Waiting for frequency", True
    if status.get("db_transfer_active") is True:
        return "Transfer", True
    labels = {"connected": "QSO", "connecting": "Connecting", "incoming": "Incoming",
              "transfer": "Transfer", "file_wait": "Awaiting confirmation",
              "broadcast_incomplete": "Broadcast", "waiting_for_frequency": "Waiting for frequency"}
    if reason in labels:
        return labels[reason], True
    if status.get("connection_active") is True:
        return "QSO", True
    if status.get("connection_attempt_active") is True:
        return "Connecting", True
    if status.get("busy") is True:
        return "Busy", True
    if reason == "transfer_cooldown":
        return "Transfer complete", False
    return "", False


def project_varac_status(status: Mapping | None, *, current: bool = True,
                         now_monotonic: float | None = None, route_error: str = "") -> VaracStatusView:
    """Project immutable, source-qualified status; performs no endpoint I/O."""
    if not isinstance(status, Mapping):
        if route_error:
            return VaracStatusView("route_failure", "Route unavailable",
                                   str(route_error) + " VarAC process identity and status are not currently verified.",
                                   None, False, 0.0)
        return VaracStatusView("unreported", "Not reported", "No VarAC observation is available.", None, False, 0.0)
    now = time.monotonic() if now_monotonic is None else float(now_monotonic)
    process_stamp = _stamp(status.get("process_checked_monotonic"))
    reader_stamp = _stamp(status.get("reader_checked_monotonic"))
    checked = min(process_stamp, reader_stamp) if process_stamp and reader_stamp else max(process_stamp, reader_stamp)
    activity, positive = _activity(status)
    suffix = f" Last reported activity: {activity}; current activity is unverified." if positive else ""
    running_value = status.get("process_running")
    running = running_value if type(running_value) is bool else None
    if not current:
        if route_error:
            return VaracStatusView(
                "route_failure", "Route unavailable",
                str(route_error) + " VarAC process identity and status are not currently verified." + suffix,
                None, positive, checked,
            )
        return VaracStatusView("stale", "Status stale", "VarAC observation is not current." + suffix,
                               running, positive, checked)
    if "process_running" not in status:
        if route_error:
            return VaracStatusView("route_failure", "Route unavailable", str(route_error) + suffix,
                                   None, positive, checked)
        if positive:
            return VaracStatusView("legacy", f"{activity} · unverified",
                                   "Activity was reported without verified process identity.", None, True, checked)
        return VaracStatusView("legacy", "No session reported",
                               "Process identity and monitoring connectivity are unverified.", None, False, checked)
    if not process_stamp:
        return VaracStatusView("identity_unverified", "Identity unverified",
                               "A fresh VarAC process observation is unavailable." + suffix,
                               running, positive, checked)
    if not 0 <= now - process_stamp <= 30:
        return VaracStatusView("stale", "Status stale", "VarAC process observation is stale." + suffix,
                               running, positive, checked)
    if running is False:
        return VaracStatusView("absent", "Not running", "The configured VarAC process was not found." + suffix,
                               False, positive, checked)
    if running is None or not _identity(status.get("process_identity")):
        return VaracStatusView("identity_unverified", "Identity unverified",
                               "The configured VarAC process identity could not be verified." + suffix,
                               running, positive, checked)
    if route_error:
        return VaracStatusView("route_failure", "Route unavailable", str(route_error) + suffix,
                               True, positive, checked)
    if status.get("reader_available") is not True or not reader_stamp or not 0 <= now - reader_stamp <= 30:
        return VaracStatusView("reader_unavailable", "Running · no status",
                               "VarAC is running, but its configured status source is unavailable or stale." + suffix,
                               True, positive, checked)
    if activity:
        return VaracStatusView("active" if positive else "connected", activity,
                               "Activity from the configured VarAC status source; modem and RF readiness are not established.",
                               True, positive, checked)
    return VaracStatusView("connected", "Connected",
                           "CommsPlan can read the configured running VarAC instance; modem and RF readiness are not established.",
                           True, False, checked)
