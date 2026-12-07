"""Offline published meetings; browsing is read-only, adoption is explicit.

This provider never seeds a profile or changes an accepted schedule. Publishers
with unresolved clocks/channels are kept out of its bounded runtime payload.
"""
from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

from freqinout.core.resource_catalog_models import (
    CatalogSource, FrequencyResource, NetDirectoryEntry, NetDirectorySession,
    FrequencyReferenceDetails, ResourceCatalogSnapshot,
)

PREFIX = "discovery-session:"
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
ORDINALS = ("first", "second", "third", "fourth", "fifth")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _versioned(record, kind):
    from freqinout.core.resource_catalog_store import ResourceCatalogStore, _hash as catalog_hash
    payload = getattr(ResourceCatalogStore, f"_{kind}_payload")(record)
    content_hash = catalog_hash(payload)
    return replace(record, content_hash=content_hash,
        version_hash=catalog_hash({"content_hash": content_hash, "revision": "1"}),
        **({"content_version": "1"} if kind == "frequency" else {}))


def published_application(provenance):
    try:
        value = json.loads(provenance or "{}")
        return str(value.get("application") or "") if isinstance(value, dict) else ""
    except (ValueError, TypeError):
        return ""


@lru_cache(maxsize=1)
def bundled_meetings():
    """Return immutable models; call from a worker, never a paint/selection path."""
    from freqinout.core.frequency_discovery import safe_publisher_url
    root = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parents[2])
    path = root / "assets/net_discovery_us.json"
    if path.stat().st_size > 2_000_000:
        raise ValueError("Published meetings exceed their size limit")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or len(data["sources"]) > 100 or len(data["entries"]) > 100:
        raise ValueError("Invalid published meeting collection")
    sources, entries, sessions, frequencies, metadata, aliases = {}, [], {}, {}, {}, {}
    for row in data["sources"]:
        key = "discovery-net-source:" + row["key"]
        if key in sources or not safe_publisher_url(row["url"]):
            raise ValueError("Invalid meeting publisher identity/link")
        sources[key] = CatalogSource(key, row["label"], "bundled", jurisdiction=row.get("jurisdiction"),
            source_uri=row["url"], version=row.get("revision"), last_verified_utc=row["checked"], read_only=True)
    for row in data["entries"]:
        key = "discovery-net:" + row["key"]
        source_key = "discovery-net-source:" + row["source_key"]
        source = sources[source_key]
        if key in sessions or len(row["sessions"]) > 30:
            raise ValueError("Invalid meeting identity/bound")
        states = tuple(row.get("states", ()))
        scope = states[0] if len(states) == 1 else "US" if row.get("scope") == "national" else row.get("scope", "unknown")
        description = f"{row['purpose'].capitalize()} · {row['description']}"
        entry = NetDirectoryEntry(key, source_key, row["name"], description, scope,
            last_verified_utc=source.last_verified_utc, content_hash=_hash(row), version_hash=_hash(row))
        entry = _versioned(entry, "entry")
        entries.append(entry)
        aliases[key] = tuple(row.get("legacy_aliases", ()))
        metadata[key] = FrequencyReferenceDetails(source.label, source.source_uri, source.last_verified_utc,
            source.version, row.get("country") or "", states, purpose=row["purpose"],
            notes=row["description"], reference_only=True)
        meetings = []
        for item in row["sessions"]:
            session_key = PREFIX + item["key"]
            if any(session_key == s.net_session_key for values in sessions.values() for s in values) or any(session_key == s.net_session_key for s in meetings):
                raise ValueError("Duplicate published meeting")
            hz = item["frequency_hz"]
            if type(hz) is not int or not 0 < hz < 3_000_000_000:
                raise ValueError("Published meetings require an exact dial frequency")
            ZoneInfo(item["timezone"])
            weekdays = tuple(item.get("weekdays", ()))
            if any(type(day) is not int or day not in range(7) for day in weekdays):
                raise ValueError("Invalid published weekday")
            recurrence = str(item["recurrence"]).lower()
            if recurrence not in {"daily", "weekly", "periodic"} or (recurrence != "daily" and not weekdays):
                raise ValueError("Unsupported publication recurrence")
            # A civil weekday is not a UTC weekday. Keep it in the recurrence
            # description so round trips preserve it without a schema migration.
            recurrence_text = "Daily" if recurrence == "daily" else "Weekly: " + ", ".join(DAYS[d] for d in weekdays)
            if recurrence == "periodic":
                weeks = tuple(item.get("month_weeks", ()))
                if len(weekdays) != 1 or len(weeks) != 1 or type(weeks[0]) is not int or weeks[0] not in range(1, 6):
                    raise ValueError("Review the published ordinal-week rule")
                recurrence_text = f"Monthly: {ORDINALS[weeks[0] - 1]} {DAYS[weekdays[0]]}"
            day_utc = "ALL" if recurrence == "daily" and item["timezone"] == "UTC" else ",".join(DAYS[d] for d in weekdays) if item["timezone"] == "UTC" else None
            frequency_key = "discovery-net-frequency:" + item["key"]
            detail = item.get("mode_details") or ""
            if isinstance(detail, dict):
                detail = "; ".join(f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in detail.items())
            notes = item.get("notes") or ""
            if not isinstance(notes, str):
                notes = "\n".join(notes)
            reference_details = []
            for field, label, unit in (("published_input_hz", "Published repeater input", "Hz"),
                                      ("published_input_tone_hz", "Published input tone", "Hz"),
                                      ("audio_offset_hz", "Published audio offset", "Hz")):
                if item.get(field) is not None:
                    reference_details.append(f"{label}: {item[field]} {unit}")
            notes = "\n".join(part for part in (notes, *reference_details) if part)
            frequency = FrequencyResource(frequency_key, source_key, "channel", item.get("service", row.get("service", "AMATEUR")),
                f"{row['name']} · {hz / 1_000_000:g} MHz", jurisdiction=scope,
                band=item.get("band"), receive_hz=hz, mode=item.get("mode"), notes=notes,
                provenance=json.dumps({"type": "published-net", "publisher": source.label, "url": source.source_uri,
                    "application": item.get("application") or ""}),
                version_hash=_hash(item), content_hash=_hash(item))
            frequency = _versioned(frequency, "frequency")
            frequencies[frequency_key] = frequency
            meetings.append(_versioned(NetDirectorySession(session_key, key, source_key, frequency.service,
                frequency_resource_key=frequency_key, recurrence=recurrence_text, local_start_time=item["start"],
                timezone=item["timezone"], duration_minutes=item.get("duration_minutes"), day_utc=day_utc,
                mode=item.get("mode"), mode_details="\n".join(s for s in (detail, notes) if s),
                effective_start_date=item.get("effective_start_date"),
                content_hash=_hash(item), version_hash=_hash(item)), "session"))
        sessions[key] = tuple(meetings)
    return ResourceCatalogSnapshot(sources, tuple(frequencies.values()), tuple(entries), sessions, {}, {}, {},
        entry_metadata=metadata), aliases


def civil_weekdays(session):
    """Parse only the provider's explicit human-readable weekly recurrence."""
    text = str(session.recurrence or "")
    if not text.startswith("Weekly: "):
        return ()
    labels = tuple(part.strip() for part in text[8:].split(","))
    if not labels or any(label not in DAYS for label in labels):
        raise ValueError("Review the published weekdays")
    return tuple(DAYS.index(label) for label in labels)


def published_monthly_rule(session):
    """Decode only an explicit published ordinal weekday; never infer from UTC."""
    text = str(session.recurrence or "")
    if not text.startswith("Monthly:"):
        return None
    if not text.startswith("Monthly: "):
        raise ValueError("Review the published month-week and weekday")
    parts = text[len("Monthly: "):].split()
    if len(parts) != 2 or parts[0] not in ORDINALS or parts[1] not in DAYS:
        raise ValueError("Review the published month-week and weekday")
    return (DAYS.index(parts[1]),), (ORDINALS.index(parts[0]) + 1,)


def matching_bundled_entries(conn=None, *, search="", active=True, states=(), bands=(), modes=(),
                             purpose="", include_national=True):
    """Filter the bounded publication before paging; never read a live endpoint."""
    import re
    from freqinout.core.frequency_discovery import _band_matches, _mode_matches
    from freqinout.core.sqlite_utils import table_exists
    snapshot, aliases = bundled_meetings()
    frequencies = {f.frequency_resource_key: f for f in snapshot.frequencies}
    legacy_names = set()
    if conn is not None and table_exists(conn, "net_directory_entries"):
        from freqinout.core.resource_catalog_store import ResourceCatalogStore
        from freqinout.core.frequency_discovery import _sources
        entries, sessions, sources, metadata = [], dict(snapshot.sessions_by_entry), dict(snapshot.sources), dict(snapshot.entry_metadata)
        for entry in snapshot.entries:
            raw = conn.execute("SELECT * FROM net_directory_entries WHERE net_entry_key=?", (entry.net_entry_key,)).fetchone()
            if raw is not None:
                current = ResourceCatalogStore._entry_from_row(raw)
                if current.source_key != entry.source_key:
                    continue  # identity collision remains solely canonical
                entry = current
                merged = {s.net_session_key: s for s in sessions[entry.net_entry_key]}
                for row in conn.execute("SELECT * FROM net_directory_sessions WHERE net_entry_key=? LIMIT 200", (entry.net_entry_key,)):
                    item = ResourceCatalogStore._session_from_row(row)
                    if item.net_session_key not in merged or item.source_key == merged[item.net_session_key].source_key:
                        merged[item.net_session_key] = item
                sessions[entry.net_entry_key] = tuple(merged.values())
            entries.append(entry)
        keys = {s.frequency_resource_key for values in sessions.values() for s in values if s.frequency_resource_key}
        for key in keys:
            raw = conn.execute("SELECT * FROM frequency_resources WHERE frequency_resource_key=?", (key,)).fetchone()
            if raw is not None:
                current = ResourceCatalogStore._frequency_from_row(raw)
                published = frequencies.get(key)
                if published is None or current.source_key == published.source_key:
                    frequencies[key] = current
        sources.update(_sources(conn, [e.source_key for e in entries]))
        for entry in entries:
            publisher = sources[entry.source_key]
            metadata[entry.net_entry_key] = replace(metadata[entry.net_entry_key],
                publisher=publisher.label, url=publisher.source_uri or "", checked=publisher.last_verified_utc,
                revision=publisher.version, purpose=entry.description or "")
        snapshot = replace(snapshot, entries=tuple(entries), sessions_by_entry=sessions,
            frequencies=tuple(frequencies.values()), sources=sources, entry_metadata=metadata)
        if table_exists(conn, "legacy_net_resource_map"):
            legacy_names = {str(row[0]).casefold() for row in conn.execute(
                "SELECT DISTINCT e.name FROM net_directory_entries e JOIN legacy_net_resource_map m ON m.net_entry_key=e.net_entry_key")}
    rows = []
    for entry in snapshot.entries:
        if active is not None and (entry.active != active or entry.retired == active):
            continue
        # An alias only suppresses duplicate discovery of an already migrated
        # library entry. It never links identities or changes accepted timing.
        if any(name.casefold() in legacy_names for name in aliases[entry.net_entry_key]):
            continue
        detail = snapshot.entry_metadata[entry.net_entry_key]
        if detail.states:
            if states and not set(states).intersection(detail.states):
                continue
        elif entry.scope in {"US", "international"}:
            if not include_national:
                continue
        elif states:
            continue  # country/unknown scope is not evidence of national reach
        if search and str(search).casefold() not in " ".join((entry.name, entry.description or "", entry.scope or "")).casefold():
            continue
        if purpose and not re.search(r"\b" + re.escape(purpose) + r"\b", entry.description or "", re.I):
            continue
        if bands or modes:
            if not any(s.active and not s.retired and s.frequency_resource_key in frequencies
                and _band_matches(frequencies[s.frequency_resource_key].band or "", frequencies[s.frequency_resource_key].receive_hz or frequencies[s.frequency_resource_key].center_hz or 0, bands)
                and _mode_matches(s.mode or "", published_application(frequencies[s.frequency_resource_key].provenance), modes)
                for s in snapshot.sessions_by_entry[entry.net_entry_key]):
                continue
        rows.append(entry)
    return snapshot, tuple(rows)


def _same_record(current, published):
    from dataclasses import fields
    ignored = {"created_utc", "updated_utc", "content_hash", "version_hash"}
    return current is not None and all(getattr(current, f.name) == getattr(published, f.name)
        for f in fields(published) if f.name not in ignored)


def materialize_bundled_meetings(target, expected, keys):
    """Use caller-owned transaction. Never update or resurrect an existing row."""
    published, _ = bundled_meetings()
    all_sessions = {s.net_session_key: s for rows in published.sessions_by_entry.values() for s in rows}
    expected_sessions = ({s.net_session_key: s for rows in expected.sessions_by_entry.values() for s in rows}
        if hasattr(expected, "sessions_by_entry") else {s.net_session_key: s for s in expected.sessions})
    entries = {e.net_entry_key: e for e in published.entries}
    frequencies = {f.frequency_resource_key: f for f in published.frequencies}
    expected_entries = {e.net_entry_key: e for e in expected.entries}
    expected_frequencies = {f.frequency_resource_key: f for f in expected.frequencies}
    from collections.abc import Mapping
    expected_sources = dict(expected.sources) if isinstance(expected.sources, Mapping) else {s.source_key: s for s in expected.sources}
    for key in tuple(dict.fromkeys(keys)):
        if not key.startswith(PREFIX):
            current = target.get_session(key)
            prior = expected_sessions.get(key)
            if prior is None or not _same_record(current, prior):
                raise ValueError("A selected meeting changed. Refresh before adding it.")
            if current.frequency_resource_key:
                prior_frequency = expected_frequencies.get(current.frequency_resource_key)
                if prior_frequency is None or not _same_record(target.get_frequency(current.frequency_resource_key), prior_frequency):
                    raise ValueError("A selected frequency changed. Refresh before adding it.")
            continue
        session = all_sessions.get(key)
        if session is None or not _same_record(expected_sessions.get(key), session):
            raise ValueError("The published meeting changed. Refresh and review it again.")
        source = published.sources[session.source_key]
        if (not _same_record(expected_entries.get(session.net_entry_key), entries[session.net_entry_key])
                or not _same_record(expected_frequencies.get(session.frequency_resource_key), frequencies[session.frequency_resource_key])
                or not _same_record(expected_sources.get(session.source_key), source)):
            raise ValueError("The published frequency or source changed. Refresh and review it again.")
        current_source = target.get_source(source.source_key)
        if current_source is None:
            target.create_source(source)
        elif not _same_record(current_source, source):
            raise ValueError("The saved publisher differs. Existing records were preserved.")
        for record, get, create in (
            (frequencies[session.frequency_resource_key], target.get_frequency, target.create_frequency),
            (entries[session.net_entry_key], target.get_net_entry, target.create_net_entry),
            (session, target.get_session, target.create_session),
        ):
            identity = getattr(record, "frequency_resource_key", None) if isinstance(record, FrequencyResource) else record.net_entry_key if isinstance(record, NetDirectoryEntry) else record.net_session_key
            current = get(identity)
            if current is None:
                create(record)
            elif not _same_record(current, record):
                raise ValueError("The saved meeting differs. Existing records were preserved.")


def adopt_bundled_meetings(store, snapshot, session_keys):
    """Reviewed HF Add only; prepare canonical identities off the UI thread."""
    from freqinout.core.local_net_workspace_service import _CatalogConnectionStore, profile_identity
    identity = snapshot.profile_identity
    if identity is None or profile_identity(store.db_path) != identity:
        raise RuntimeError("The profile changed. Refresh and review the meeting again.")
    keys = tuple(dict.fromkeys(session_keys))
    if not keys or len(keys) > 200:
        raise ValueError("Choose between one and 200 meetings")
    conn = sqlite3.connect(f"{store.db_path.resolve().as_uri()}?mode=rw", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if profile_identity(store.db_path) != identity:
                raise RuntimeError("The profile changed before preparing the meeting")
            target = _CatalogConnectionStore(store.db_path, conn, writable=True)
            materialize_bundled_meetings(target, snapshot, keys)
            if profile_identity(store.db_path) != identity:
                raise RuntimeError("The profile changed; no meeting was committed")
        return keys
    finally:
        conn.close()
