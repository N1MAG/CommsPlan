"""Pure, bounded presentation of endpoint evidence; never used as safety proof."""
from __future__ import annotations

import time
import math
from collections.abc import Mapping


from freqinout.core.endpoint_display_evidence import project_endpoint_display


def application_display_text(name, observed, *, target=None, mode=None, state="current") -> str:
    """Actual app readbacks, with exceptions instead of routine confirmation copy."""
    parts = [str(name)]
    if mode:
        parts.append(str(mode))
    def hz(value):
        try:
            number = float(value)
            return int(number) if math.isfinite(number) else None
        except (TypeError, ValueError, OverflowError):
            return None
    actual, desired = hz(observed), hz(target)
    if actual is not None:
        parts.append(f"{actual} Hz")
        if state == "current" and desired is not None and actual != desired:
            parts.append(f"configured {desired} Hz")
    elif not mode:
        parts.append("Not connected" if state == "unavailable" else "Not reported")
    if state != "current" and (actual is not None or mode):
        parts.append("unavailable · last confirmed" if state == "unavailable" else "last confirmed")
    return " · ".join(parts)


def varac_display_text(status, *, current: bool, now_monotonic=None) -> str:
    """Render the shared informational VarAC projection without I/O."""
    from freqinout.core.varac_status_view import project_varac_status
    view = project_varac_status(status, current=current, now_monotonic=now_monotonic)
    return "VarAC · " + view.label


def display_activity_text(evidence, *, net=False) -> str:
    """Positive activity only; never turn missing capability into Idle or RX."""
    states = evidence.get("display_field_states") or {}
    labels = []
    if states.get("ptt_active") == "current" and evidence.get("ptt_active"):
        labels.append("TX")
    # Generic JS8/FLDigi busy may include transmissions and is not receive proof.
    if states.get("rx_active") == "current" and evidence.get("rx_active"):
        labels.append("RX")
    if net:
        labels.append("NET")
    return " · ".join(labels)


def fldigi_receive_active(evidence, *, now_wall_time=None) -> bool:
    """Recent positively classified RX-log evidence, never generic busy."""
    if evidence.get("display_state") != "current" or not evidence.get("fldigi_activity_known"):
        return False
    if not evidence.get("fldigi_busy"):
        return False
    if evidence.get("fldigi_receive_reason") not in {"text", "callsign", "flmsg", "flamp"}:
        return False
    try:
        checked = float(evidence.get("fldigi_receive_checked_wall_time") or 0)
        age = float(evidence.get("fldigi_receive_age_s"))
        now = time.time() if now_wall_time is None else float(now_wall_time)
        return checked > 0 and math.isfinite(age) and 0 <= now - checked and 0 <= age + now - checked <= 5
    except (TypeError, ValueError, OverflowError):
        return False
