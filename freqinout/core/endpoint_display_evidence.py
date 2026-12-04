"""Pure cached observation retention; no endpoint or GUI I/O."""
from collections.abc import Mapping
import time

def project_endpoint_display(evidence: Mapping, *, now_monotonic=None, ttl_s=30.0,
                             frequency_field=None) -> dict:
    """Retain observations during normal polling, with independent field freshness.

    The worker owns immutable history. This projection performs no reads and
    never changes stale/generation/PTT safety evidence in the original mapping.
    """
    row = dict(evidence or {})
    invalidated = bool(row.get("invalidated"))
    observations = row.get("display_observations") or {}
    if row.get("closed") or (invalidated and not observations):
        return {"display_state": "invalidated", "display_field_states": {},
                "display_observations": {}, "endpoint_key": row.get("endpoint_key")}
    now = time.monotonic() if now_monotonic is None else float(now_monotonic)
    # Compatibility for detached/older cached publishers, never stale fallback.
    if not observations and row.get("generation") and not row.get("stale", True):
        observations = {
            key: {"value": row[key], "collected_monotonic": row.get("collected_monotonic", 0)}
            for key in ("frequency_hz", "ptt_active", "vfo", "js8_frequency_hz",
                        "js8_offset_hz", "js8_busy", "fldigi_mode", "fldigi_offset_hz",
                        "fldigi_available", "varac_status")
            if row.get(key) is not None and (key != "ptt_active" or row.get("ptt_known"))
        }
    errors = row.get("errors") or {}
    states = {}
    for key, observation in observations.items():
        if not isinstance(observation, Mapping):
            continue
        try:
            stamp = float(observation.get("collected_monotonic") or 0)
            current = stamp > 0 and 0 <= now - stamp <= ttl_s
        except (TypeError, ValueError, OverflowError):
            current = False
        if invalidated and not current:
            continue
        row[key] = observation.get("value")
        domain = ("fldigi" if key.startswith("fldigi") else "js8" if key.startswith("js8")
                  else "varac" if key == "varac_status" else "rig")
        failed = any(str(error).lower() in {"poll", "timeout"} or domain in str(error).lower()
                     for error in errors)
        if key in {"js8_busy", "varac_status"} and "companion_busy" in errors:
            failed = True
        availability = observations.get("fldigi_available")
        if (key.startswith("fldigi") and isinstance(availability, Mapping)
                and availability.get("value") is False):
            failed = True
        # Command invalidation fences PTT and other observations. A recent
        # frequency read still describes the connection for display purposes.
        dial = key in {"frequency_hz", "js8_frequency_hz"}
        states[key] = "unavailable" if failed else "current" if current and (dial or not invalidated) else "delayed"
    for key in ("frequency_hz", "js8_frequency_hz", "js8_offset_hz", "fldigi_mode",
                "fldigi_offset_hz", "vfo", "ptt_active", "js8_busy", "varac_status"):
        if key not in states:
            row.pop(key, None)
    frequency_states = [states[key] for key in ("frequency_hz", "js8_frequency_hz") if key in states]
    row["display_state"] = (states.get(frequency_field, "unavailable") if frequency_field else
                            "current" if "current" in frequency_states else
                            "unavailable" if "unavailable" in frequency_states else
                            "delayed" if frequency_states else "unavailable")
    row["display_field_states"] = states
    row["display_observations"] = observations
    return row
