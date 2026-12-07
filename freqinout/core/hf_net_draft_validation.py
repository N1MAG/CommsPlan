"""Final Save and export validation for the canonical UTC HF Net draft."""

from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any
import json

from freqinout.core.fldigi_tuning import tuning_preset_json
from freqinout.core.operating_group_frequency import (
    US_60M_FREQUENCY_GUIDANCE,
    is_us_60m_frequency_hz,
    normalize_frequency_hz,
)
from freqinout.core.schedule_targeting import (
    SUPPORTED_TARGET_SCOPES,
    TARGET_SCOPE_DEVICE_PROFILE,
    TARGET_SCOPE_STATION,
    normalize_schedule_target_fields,
)


# These are the HF Nets editor choices and Save limits. General station band
# plans or operating-group suggestions can have different purposes and limits.
BAND_ORDER = ("20M", "40M", "80M", "--", "2M", "6M", "10M", "12M", "15M", "17M", "30M", "60M")
MODES = ("Digi", "SSB", "USB", "LSB")
BAND_MODE_LIMITS = {
    ("20M", "Digi"): (14.000, 14.150),
    ("20M", "SSB"): (14.150, 14.350),
    ("40M", "Digi"): (7.000, 7.125),
    ("40M", "SSB"): (7.125, 7.300),
    ("80M", "Digi"): (3.500, 3.600),
    ("80M", "SSB"): (3.600, 4.000),
    ("2M", "Digi"): (144.000, 148.000),
    ("2M", "SSB"): (144.100, 148.000),
    ("6M", "Digi"): (50.000, 54.000),
    ("6M", "SSB"): (50.100, 54.000),
    ("10M", "Digi"): (28.000, 28.300),
    ("10M", "SSB"): (28.300, 29.700),
    ("12M", "Digi"): (24.890, 24.930),
    ("12M", "SSB"): (24.930, 24.990),
    ("15M", "Digi"): (21.000, 21.200),
    ("15M", "SSB"): (21.200, 21.450),
    ("17M", "Digi"): (18.068, 18.110),
    ("17M", "SSB"): (18.110, 18.168),
    ("30M", "Digi"): (10.100, 10.150),
    ("30M", "SSB"): (10.100, 10.150),
}
DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
DAY_OPTIONS = ("ALL", *DAY_NAMES)

_OPTIONAL_TEXT_FIELDS = ("fldigi_mode", "fldigi_offset", "operating_group_frequency_key")


def _text(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    return "" if value is None else str(value).strip()


def _valid_hhmm(value: str) -> bool:
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


def _validate_frequency(frequency: str, band: str, mode: str, prefix: str) -> None:
    # Match the established frequency parsing while preserving the authored
    # value for persistence and exact operating-group key selection.
    value = frequency.replace(" ", "")
    first, separator, rest = value.partition(".")
    value = first + separator + rest.replace(".", "")
    try:
        mhz = float(value)
    except ValueError as exc:
        raise ValueError(f"{prefix}Invalid frequency '{frequency}'.") from exc
    if band == "60M":
        if not is_us_60m_frequency_hz(normalize_frequency_hz(value)):
            raise ValueError(prefix + US_60M_FREQUENCY_GUIDANCE)
        return
    limits = BAND_MODE_LIMITS.get((band, "SSB" if mode in ("USB", "LSB") else mode))
    if limits is not None:
        low, high = limits
        if not low <= mhz <= high:
            raise ValueError(f"{prefix}{band} {mode} frequency must be between {low:.3f} and {high:.3f} MHz.")


def _validate_integer(value: Any, message: str) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(message)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc


def _js8_truthy(value: Any) -> bool:
    if isinstance(value, (bool, int, float)):
        return bool(value)
    return isinstance(value, str) and value.strip().lower() in {"true", "1", "yes", "on"}


def validate_published_hf_calendar(row: Mapping[str, Any], prefix: str = "") -> None:
    """Do not flatten an accepted local ordinal rule by editing UTC fields."""
    if not _text(row, "net_session_key"):
        return
    raw = row.get("accepted_snapshot_json")
    if not raw:
        return
    try:
        snapshot = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return  # Legacy records without readable source calendars remain editable.
    if not isinstance(snapshot, Mapping):
        return
    session = snapshot.get("session", snapshot)
    if not isinstance(session, Mapping):
        return
    recurrence = str(session.get("recurrence") or "")
    if recurrence.startswith("Weekly:") and "," in recurrence:
        raise ValueError(prefix + "This meeting has several published weekdays. Use Local Nets to keep the complete calendar rule.")
    if (recurrence.startswith("Monthly:")
            and str(session.get("timezone") or "UTC").upper() != "UTC"):
        raise ValueError(prefix + "This meeting follows a week of the local month. Use Local Nets to keep that calendar rule; it can fall in a different week after UTC conversion.")


def hf_validation_mode(row: Mapping[str, Any]) -> str:
    """Use source digital intent for limits without changing commanded USB/LSB.

    An edited frequency, band or RF mode must pass ordinary editor limits.
    """
    mode = _text(row, "mode")
    if not _text(row, "net_session_key"):
        return mode
    try:
        raw = row.get("accepted_snapshot_json")
        snapshot = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(snapshot, Mapping):
            return mode
        source_frequency = snapshot.get("frequency_snapshot") or {}
        application = str(snapshot.get("published_application") or "").upper()
        if (application in {"VARAC", "JS8CALL", "FLDIGI", "FLAMP", "FLDIGI/FLAMP"}
                and mode == str(snapshot.get("mode") or source_frequency.get("mode") or "")
                and _text(row, "band") == str(source_frequency.get("band") or "")
                and normalize_frequency_hz(_text(row, "frequency")) == normalize_frequency_hz(snapshot.get("frequency"))):
            return "Digi"
    except (ValueError, TypeError, AttributeError):
        pass
    return mode


def validate_hf_net_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate all nonempty draft rows, returning detached rows in draft order.

    Inputs are canonical UTC records, even when the workspace displays local
    times. This is the full-draft Save check. A row editor can independently
    stage a partial patch, including when another row is incomplete.
    """
    validated = []
    for index, source in enumerate(rows, start=1):
        prefix = f"Row {index}: "
        day = _text(source, "day_utc")
        band = _text(source, "band")
        frequency = _text(source, "frequency")
        start = _text(source, "start_utc")
        end = _text(source, "end_utc")
        name = _text(source, "net_name")
        if not any((day, band, frequency, start, end, name)):
            continue

        validate_published_hf_calendar(source, prefix)

        if day not in DAY_OPTIONS:
            raise ValueError(prefix + "Choose a supported day.")
        recurrence = _text(source, "recurrence") if "recurrence" in source else "Weekly"
        if recurrence == "Monthly":
            recurrence = "Periodic"
        if recurrence not in ("Weekly", "Daily", "Periodic", "Bi-Weekly"):
            raise ValueError(prefix + "Choose a supported recurrence.")
        if recurrence == "Periodic" and day == "ALL":
            raise ValueError(prefix + "Periodic nets require a specific day.")
        if band == "--":
            raise ValueError(prefix + "'--' is not a valid band.")
        if band not in BAND_ORDER:
            raise ValueError(f"{prefix}Unknown band '{band}'.")
        mode = _text(source, "mode")
        if mode not in MODES:
            raise ValueError(f"{prefix}Unknown mode '{mode}'.")
        if not frequency:
            raise ValueError(prefix + "Frequency is required.")
        if not name:
            raise ValueError(prefix + "Net Name is required.")
        _validate_frequency(frequency, band, hf_validation_mode(source), prefix)
        if not _valid_hhmm(start) or not _valid_hhmm(end):
            raise ValueError(prefix + "Invalid time (use HH:MM).")

        early_message = prefix + "Early check-in must be from 0 to 1440 minutes."
        early = _validate_integer(str(source.get("early_checkin", "0")), early_message)
        if not 0 <= early <= 1440:
            raise ValueError(early_message)

        phase = source.get("biweekly_offset_weeks", 0) if recurrence == "Bi-Weekly" else 0
        if recurrence == "Bi-Weekly":
            _validate_integer(phase if phase not in (None, "") else 0,
                              prefix + "Bi-Weekly offset must be an integer.")
        vfo = source.get("vfo", "A")
        if vfo not in ("A", "B"):
            raise ValueError(prefix + "Choose VFO A or B.")

        weeks = source.get("month_weeks", "") if "recurrence" in source else ""
        if recurrence == "Periodic":
            weeks = _text(source, "month_weeks")
            if any(token.strip() not in {"1", "2", "3", "4", "5"} for token in weeks.split(",")):
                raise ValueError(prefix + "Weeks of Month must be 1-5.")

        scope = str(source.get("target_scope") or TARGET_SCOPE_STATION)
        if scope not in SUPPORTED_TARGET_SCOPES:
            raise ValueError(prefix + "Choose a supported target scope.")
        if scope != TARGET_SCOPE_STATION:
            field = "target_device_profile_id" if scope == TARGET_SCOPE_DEVICE_PROFILE else "target_operating_profile_id"
            target_message = prefix + "Choose a valid target for this scope."
            if _validate_integer(source.get(field), target_message) <= 0:
                raise ValueError(target_message)

        row = deepcopy(dict(source))
        row.update(
            day_utc=day, recurrence=recurrence, biweekly_offset_weeks=phase,
            month_weeks=weeks, group_name=_text(source, "group_name"), band=band, mode=mode,
            vfo=vfo, comment=row.get("comment", ""), frequency=frequency, start_utc=start,
            end_utc=end, early_checkin=str(early), net_name=name,
            auto_tune=bool(source.get("auto_tune", False)),
            primary_js8call_group=_text(source, "primary_js8call_group"),
            fldigi_tuning_json=tuning_preset_json(source.get("fldigi_tuning_json")), target_scope=scope,
        )
        for key in _OPTIONAL_TEXT_FIELDS:
            if key in source and source[key] is not None:
                row[key] = str(source[key] or "").strip()
        if row["primary_js8call_group"]:
            row["tx_coordination_js8"] = False
        elif source.get("tx_coordination_js8") is not None:
            row["tx_coordination_js8"] = _js8_truthy(source["tx_coordination_js8"])
        validated.append(normalize_schedule_target_fields(row))
    return validated
