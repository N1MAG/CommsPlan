"""Reviewed timing evidence and selective updates for delivered HF resources.

Only an exact old delivered row can receive a correction. The caller owns the
transaction; accepted schedules and operator-owned resources are never targets.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
from pathlib import Path

from freqinout.core.legacy_resource_projection import update_legacy_resource_fields

TIMING_REVISION = 1
TIMING_REVISION_KEY = "hf_net_library_timing_revision"
MANIFEST_PATH = (
    Path(__file__).resolve().parents[2]
    / "config/net_resources/sitrepnet-time-rules.json"
)
_FIELDS = (
    "net_name",
    "group_name",
    "band",
    "mode",
    "frequency",
    "day_utc",
    "recurrence",
    "month_weeks",
    "start_utc",
    "end_utc",
    "fldigi_mode",
    "fldigi_offset",
    "biweekly_offset_weeks",
    "early_checkin",
    "primary_js8call_group",
    "coverage",
    "comment",
    "fldigi_tuning_json",
)


def _identity(row):
    fields = []
    for key in _FIELDS:
        value = str(row.get(key) or "").strip()
        if key in ("biweekly_offset_weeks", "early_checkin"):
            value = str(row.get(key) or 0)
        elif key == "fldigi_tuning_json":
            value = json.dumps(json.loads(value or "{}"), sort_keys=True, separators=(",", ":"))
        if key == "frequency":
            try:
                value = str(Decimal(value).normalize())
            except InvalidOperation:
                pass
        fields.append(value)
    return tuple(fields)


@lru_cache(maxsize=1)
def _records():
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1 or not isinstance(data.get("records"), list):
        raise ValueError("Unsupported HF library timing evidence.")
    return tuple(data["records"])


def apply_library_time_corrections(conn):
    """Apply verified day/start/end patches in the caller's write transaction."""
    if not conn.in_transaction:
        raise RuntimeError(
            "Library timing corrections require a caller-owned transaction."
        )
    records = _records()
    corrections = [
        r
        for r in records
        if r["status"] == "confirmed"
        and _identity(r["before"]) != _identity(r["after"])
    ]
    existing = [
        dict(zip([c[0] for c in cursor.description], values))
        for cursor in [
            conn.execute(
                "SELECT * FROM net_resources WHERE LOWER(source_type)='builtin'"
            )
        ]
        for values in cursor.fetchall()
    ]
    changed = []
    for row in existing:
        record = next(
            (
                r
                for r in corrections
                if r["file"] == row.get("source_ref")
                and _identity(r["before"]) == _identity(row)
                and row.get("resource_set")
                == r.get(
                    "resource_set",
                    r["before"].get(
                        "resource_set",
                        "Winter" if "summer" not in r["file"] else "Summer",
                    ),
                )
            ),
            None,
        )
        if record is None:
            continue
        patch = {
            key: record["after"][key]
            for key in ("day_utc", "start_utc", "end_utc")
            if row.get(key) != record["after"][key]
        }
        if patch:
            update_legacy_resource_fields(
                conn, int(row["id"]), patch, synchronize=False
            )
            changed.append(int(row["id"]))
    return tuple(changed)


def library_time_review(row):
    """Return detached evidence only for a matching, unmodified delivery row."""
    if str(row.get("source_type") or "").lower() != "builtin":
        return None
    candidates = [
        r
        for r in _records()
        if r["file"] == row.get("source_ref")
        and row.get("resource_set") == ("Summer" if "summer" in r["file"] else "Winter")
    ]
    if not candidates:
        return None
    record = next(
        (
            r
            for r in candidates
            if _identity(row) in (_identity(r["before"]), _identity(r["after"]))
        ),
        None,
    )
    if record is None:
        return {
            "status": "needs_review",
            "note": "Published time basis needs confirmation for this library row.",
            "calendar": None,
            "source_urls": [],
        }
    review = deepcopy(
        {
            key: record.get(key)
            for key in ("status", "note", "calendar", "source_urls", "publisher")
        }
    )
    if _identity(record["before"]) != _identity(record["after"]) and _identity(
        row
    ) == _identity(record["before"]):
        review["status"] = "needs_review"
        review["note"] = "The reviewed library correction has not been applied. " + str(
            review.get("note") or ""
        )
    return review
