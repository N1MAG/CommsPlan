"""Read-only frequency discovery publications. Call loaders on a worker only.

Reference content is versioned separately from station-owned catalog records.
Filters precede paging, and opening a catalog never creates or seeds a database.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import sys
from typing import Iterable
from urllib.parse import urlsplit

from freqinout.core.resource_catalog_models import (
    CatalogSource, FrequencyReferenceDetails, FrequencyResource, PublisherReference,
    ResourceCatalogSnapshot, ResourceUsage,
)
from freqinout.core.resource_catalog_store import MAX_RESULTS, ResourceCatalogStore
from freqinout.core.sqlite_utils import table_exists


def _token(value: object) -> str:
    return str(value or "").replace(" ", "").upper()


def _tokens(values: Iterable[str] | str) -> tuple[str, ...]:
    if isinstance(values, str):
        values = (values,)
    return tuple(dict.fromkeys(_token(v) for v in values if v))[:100]


def safe_publisher_url(value: str) -> str:
    """Only explicit HTTP(S) links; never local paths, credentials or commands."""
    value = str(value or "")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        port = parts.port
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return ""
    except ValueError:
        return ""
    return str(value)


@lru_cache(maxsize=1)
def _reference_payload() -> dict:
    base = Path(getattr(sys, "_MEIPASS", "") or Path(__file__).resolve().parents[2])
    path = base / "assets" / "frequency_discovery_us.json"
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Frequency reference payload exceeds its size limit")
    data = json.loads(path.read_text(encoding="utf-8"))
    regional_path = base / "assets" / "regional_frequency_discovery_us.json"
    if regional_path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Regional reference payload exceeds its size limit")
    regional = json.loads(regional_path.read_text(encoding="utf-8"))
    if regional.get("version") != 1 or not isinstance(regional.get("sources"), list) or not isinstance(regional.get("frequencies"), list):
        raise ValueError("Invalid regional reference collection")
    data["sources"] = [*data["sources"], *regional["sources"]]
    data["frequencies"] = [*data["frequencies"], *regional["frequencies"]]
    for key, maximum in (("states", 100), ("sources", 100), ("frequencies", 2000), ("publisher_references", 3000)):
        if not isinstance(data.get(key), list) or len(data[key]) > maximum:
            raise ValueError(f"Invalid bounded reference collection: {key}")
    source_keys = {item["key"] for item in data["sources"]}
    if len(source_keys) != len(data["sources"]):
        raise ValueError("Duplicate frequency reference source identity")
    keys = set()
    for item in data["frequencies"]:
        if item["key"] in keys or item["source_key"] not in source_keys:
            raise ValueError("Invalid frequency reference identity")
        keys.add(item["key"])
        if item.get("resource_kind") == "band_range":
            if type(item.get("lower_hz")) is not int or type(item.get("upper_hz")) is not int or not 0 < item["lower_hz"] < item["upper_hz"] or item.get("frequency_hz") is not None:
                raise ValueError("Band-plan ranges require exact bounds and no invented dial")
        elif type(item["frequency_hz"]) is not int or item["frequency_hz"] <= 0:
            raise ValueError("Frequency references require positive integer Hz")
    for item in (*data["sources"], *data["publisher_references"]):
        if not safe_publisher_url(item["url"]):
            raise ValueError("Unsafe frequency publisher link")
    return data


def _sources(conn, keys=None) -> dict[str, CatalogSource]:
    if conn is None or not table_exists(conn, "resource_catalog_sources"):
        return {}
    if keys is None:
        rows = conn.execute("SELECT * FROM resource_catalog_sources ORDER BY label,source_key LIMIT 200")
    else:
        keys = tuple(dict.fromkeys(keys))
        if not keys: return {}
        rows = conn.execute(f"SELECT * FROM resource_catalog_sources WHERE source_key IN ({','.join('?' for _ in keys)})", keys)
    return {row["source_key"]: CatalogSource(**dict(row)) for row in rows}


def _usage(conn, keys, targets) -> dict[str, ResourceUsage]:
    counts = {key: Counter() for key in keys}
    if conn is not None and counts:
        for table, column, label in targets:
            if not table_exists(conn, table):
                continue
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                continue
            keys = tuple(counts)
            for start in range(0, len(keys), 500):
                batch = keys[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                for row in conn.execute(f"SELECT {column},COUNT(*) FROM {table} WHERE {column} IN ({placeholders}) GROUP BY {column}", batch):
                    counts[row[0]][label] += row[1]
    return {key: ResourceUsage(key, sum(value.values()), value) for key, value in counts.items()}


def _geography(country: str, areas, selected, national: bool) -> bool:
    if not areas and country == "US":
        return bool(national)
    return not selected or bool(set(areas) & set(selected))


def _areas(*values):
    """Recognize exact explicit geographic field values, never body fragments."""
    result = []
    for row in _reference_payload()["states"]:
        if any(str(v or "").upper() in {row["code"], "US-" + row["code"], row["name"].upper()} for v in values):
            result.append(row["code"])
    return tuple(result)


def _reference_areas(provenance, jurisdiction, coverage):
    """Retain typed source geography only while the saved copy keeps it."""
    try:
        if len(str(provenance or "")) > 65536:
            return ()
        origin = json.loads(provenance or "{}")
        if not isinstance(origin, dict) or origin.get("type") != "commsplan-frequency-reference" or origin.get("version") != 1:
            return ()
        if (origin.get("reference_jurisdiction") or "") != (jurisdiction or "") or (origin.get("reference_coverage") or "") != (coverage or ""):
            return ()
        states = origin.get("states", [])
        valid = {row["code"] for row in _reference_payload()["states"]}
        return tuple(state for state in states if isinstance(state, str) and state in valid) if isinstance(states, list) else ()
    except (ValueError, TypeError):
        return ()


def _mode_matches(mode: str, application: str, selected) -> bool:
    candidates = {_token(mode), _token(application), *(_token(m) for m in mode.split("/"))}
    if "SSB" in selected:
        candidates |= {"SSB"} if candidates & {"USB", "LSB", "SSB"} else set()
    if "JS8" in selected and "JS8CALL" in candidates:
        candidates.add("JS8")
    if "FM" in selected and "NBFM" in candidates:
        candidates.add("FM")
    return not selected or bool(candidates & set(selected))


def _band_matches(band: str, hz: int, selected) -> bool:
    return not selected or _token(band) in selected or ("HF" in selected and 1_800_000 <= hz < 30_000_000)


def _publisher_rows(data, *, states, include_national, search="", kinds=None):
    rows = []
    for item in data["publisher_references"]:
        if kinds and item["kind"] not in kinds:
            continue
        if not _geography(item.get("country", ""), item.get("states", ()), states, include_national):
            continue
        if search and search.casefold() not in " ".join(str(item.get(k) or "") for k in ("label", "coverage", "notes")).casefold():
            continue
        fields = {k: v for k, v in item.items() if k in PublisherReference.__dataclass_fields__}
        fields["states"] = tuple(fields.get("states", ()))
        rows.append(PublisherReference(**fields))
    return tuple(sorted(rows, key=lambda r: (r.label.casefold(), r.key)))


def _state_sql(column: str, states, national, params):
    names = {r["code"]: r["name"].upper() for r in _reference_payload()["states"]}
    values = [v for state in states for v in (state, "US-" + state, names.get(state, state))]
    if national:
        values.append("US")
    params.extend(values)
    return f"UPPER(COALESCE({column},'')) IN ({','.join('?' for _ in values)})"


def _literal(value):
    return "%" + str(value).casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _frequency_predicates(*, search, service, active, collection, states, bands, modes, purpose, source, include_national):
    clauses, params = ["1=1"], []
    if service:
        clauses.append("f.service=?"); params.append(str(service).upper())
    if active is not None:
        clauses.append("f.active=? AND f.retired=?"); params.extend((int(active), int(not active)))
    if collection == "mine":
        clauses.append("s.source_kind IN ('station','imported')")
    if collection == "groups" or purpose.casefold() == "group":
        clauses.append("f.service='AMATEUR' AND COALESCE(f.receive_hz,f.center_hz)>=1800000 AND COALESCE(f.receive_hz,f.center_hz)<30000000 AND EXISTS (SELECT 1 FROM frequency_resource_group_links g WHERE g.frequency_resource_key=f.frequency_resource_key)")
    if collection in {"calling", "regional"} or (purpose and purpose.casefold() != "group"):
        clauses.append("0")  # Legacy notes cannot establish a typed reference purpose.
    if source:
        clauses.append("f.source_key=?"); params.append(source)
    if states:
        geographic = "(" + _state_sql("f.jurisdiction", states, False, params) + " OR " + _state_sql("f.coverage", states, False, params) + " OR CP_REFERENCE_AREA(f.provenance,f.jurisdiction,f.coverage)=1)"
        if include_national:
            # Country alone is not a statement of nationwide applicability.
            geographic = f"({geographic} OR (f.jurisdiction='US' AND f.coverage='US'))"
        clauses.append(geographic)
    elif not include_national:
        clauses.append("NOT (COALESCE(f.jurisdiction,'')='US' AND COALESCE(f.coverage,'')='US')")
    if bands:
        choices = ["UPPER(REPLACE(COALESCE(f.band,''),' ',''))=?" for _ in bands]
        params.extend(bands)
        if "HF" in bands:
            choices.append("COALESCE(f.receive_hz,f.center_hz) BETWEEN 1800000 AND 29999999")
        clauses.append("(" + " OR ".join(choices) + ")")
    if modes:
        expanded = set(modes)
        if "SSB" in modes: expanded.update(("USB", "LSB"))
        if "JS8" in modes: expanded.add("JS8CALL")
        if "FM" in modes: expanded.add("NBFM")
        normalized = "'/' || UPPER(REPLACE(COALESCE(f.mode,''),' ','')) || '/'"
        clauses.append("(" + " OR ".join(f"{normalized} LIKE ?" for _ in expanded) + ")")
        params.extend(f"%/{mode}/%" for mode in sorted(expanded))
    if search:
        fields = ("f.label", "f.band", "f.channel", "f.locality", "f.coverage", "f.notes", "s.label")
        alternatives = [f"LOWER(COALESCE({f},'')) LIKE ? ESCAPE '\\'" for f in fields]
        params.extend([_literal(search)] * len(fields))
        hz = _search_hz(search)
        if hz is not None:
            alternatives.append("(f.receive_hz=? OR f.center_hz=? OR f.transmit_hz=?)")
            params.extend((hz, hz, hz))
        clauses.append("(" + " OR ".join(alternatives) + ")")
    return " AND ".join(clauses), params


def _search_hz(search):
    from decimal import Decimal, InvalidOperation
    text = str(search).casefold().replace(",", "").strip()
    factor = 1_000_000 if text.endswith("mhz") or "." in text else 1
    text = text.removesuffix("mhz").removesuffix("hz").strip()
    try:
        value = Decimal(text) * factor
        return int(value) if value.is_finite() and value == value.to_integral_value() else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def load_frequency_discovery_snapshot(store: ResourceCatalogStore, *, frequency_search="", frequency_service=None,
        frequency_active=True, frequency_offset=0, collection="all", states=(), bands=(), modes=(),
        purpose="", source="", include_national=True, local_only=False, cancelled=lambda: False) -> ResourceCatalogSnapshot:
    if cancelled():
        from concurrent.futures import CancelledError
        raise CancelledError()
    data = _reference_payload()
    purpose = str(purpose or "").strip()
    if collection not in {"all", "calling", "groups", "regional", "mine"}:
        raise ValueError("Choose a supported frequency collection")
    states, bands, modes = _tokens(states), _tokens(bands), _tokens(modes)
    offset = max(0, min(int(frequency_offset), 100000))
    search = str(frequency_search or "").strip()[:512]
    details, resources = {}, []
    sources = {}
    for item in data["sources"]:
        key = "discovery-source:" + item["key"]
        sources[key] = CatalogSource(key, item["label"], "bundled", jurisdiction="US", version=data["version"],
            source_uri=item["url"], last_verified_utc=item["checked"], read_only=True)
    if collection in {"all", "calling", "regional"} and frequency_active is not False:
        for item in data["frequencies"]:
            item_collection = item.get("collection", "calling")
            if collection != "all" and collection != item_collection: continue
            kind = item.get("resource_kind", "simplex")
            hz = item.get("frequency_hz")
            if local_only and (kind == "band_range" or hz is None or not 30_000_000 <= hz < 3_000_000_000): continue
            if frequency_service and item["service"] != frequency_service: continue
            if not _geography(item["country"], item["states"], states, include_national): continue
            if not _band_matches(item["band"], hz or item.get("lower_hz") or 0, bands): continue
            if not _mode_matches(item["mode"], item["application"], modes): continue
            if purpose and item["purpose"].casefold() != purpose.casefold(): continue
            source_key = "discovery-source:" + item["source_key"]
            if source and source_key != source: continue
            publisher = sources[source_key]
            notes = item["notes"]
            corroborations = [row for row in data["frequencies"] if row.get("corroborates_key") == item["key"]]
            if corroborations:
                notes += "\nRegional confirmations:\n" + "\n".join(
                    f"{sources['discovery-source:' + row['source_key']].label} · {sources['discovery-source:' + row['source_key']].source_uri}: {row['notes']}"
                    for row in corroborations)
            numeric = " ".join(str(value) + " " + f"{value/1e6:g}" for value in (hz, item.get("lower_hz"), item.get("upper_hz")) if value is not None)
            haystack = f"{item['label']} {item['band']} {item['mode']} {item['application']} {numeric} {publisher.label} {notes}"
            numeric_search = _search_hz(search)
            if search:
                if numeric_search is not None:
                    if numeric_search not in tuple(v for v in (hz, item.get("lower_hz"), item.get("upper_hz")) if v is not None): continue
                elif search.casefold() not in haystack.casefold(): continue
            key = "discovery-frequency:" + item["key"]
            jurisdiction = item["states"][0] if len(item["states"]) == 1 else item["country"]
            coverage = "US" if item["country"] == "US" and not item["states"] else item.get("coverage")
            provenance = json.dumps(dict(type="commsplan-frequency-reference", version=1, reference_frequency_hz=hz,
                                          states=item["states"], reference_jurisdiction=jurisdiction, reference_coverage=coverage,
                                          publisher=publisher.label, url=publisher.source_uri, checked=publisher.last_verified_utc,
                                          revision=next(s.get("revision") for s in data["sources"] if s["key"] == item["source_key"])), sort_keys=True)
            resource = FrequencyResource(key, source_key, kind, item["service"], item["label"],
                jurisdiction=jurisdiction, coverage=coverage,
                band=item["band"], receive_hz=hz, lower_hz=item.get("lower_hz"), upper_hz=item.get("upper_hz"), mode=item["mode"],
                notes=notes, provenance=provenance, content_version=data["version"],
                content_hash=hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest())
            resources.append(resource)
            details[key] = FrequencyReferenceDetails(publisher.label, publisher.source_uri or "", item.get("checked", publisher.last_verified_utc),
                json.loads(provenance)["revision"], item["country"], tuple(item["states"]), item_collection, item["application"],
                item["purpose"], item["meaning"], notes, True)
    if collection == "all":
        visible_keys = {r.frequency_resource_key for r in resources}
        corroborating = {"discovery-frequency:" + item["key"] for item in data["frequencies"]
            if item.get("corroborates_key") and "discovery-frequency:" + item["corroborates_key"] in visible_keys}
        resources = [row for row in resources if row.frequency_resource_key not in corroborating]
    reference_count = len(resources)
    canonical_offset = max(0, offset - reference_count)
    conn = store._read_connection()
    canonical_total = 0
    usage = {}
    try:
        if conn is not None:
            conn.create_function("CP_REFERENCE_AREA", 3,
                lambda provenance, jurisdiction, coverage: int(bool(set(states).intersection(_reference_areas(provenance, jurisdiction, coverage)))), deterministic=True)
            conn.set_progress_handler(lambda: int(cancelled()), 1000)
            conn.execute("BEGIN")
            if resources and table_exists(conn, "frequency_resources"):
                # Public imports use opaque keys. A collision must never turn a
                # read-only publisher row into a mutable station-owned object.
                keys = [r.frequency_resource_key for r in resources]
                conflict = conn.execute(f"SELECT 1 FROM frequency_resources WHERE frequency_resource_key IN ({','.join('?' for _ in keys)}) LIMIT 1", keys).fetchone()
                source_keys = [r.source_key for r in resources]
                source_conflict = conn.execute(f"SELECT 1 FROM resource_catalog_sources WHERE source_key IN ({','.join('?' for _ in source_keys)}) LIMIT 1", source_keys).fetchone()
                if conflict or source_conflict:
                    raise ValueError("An imported catalog key conflicts with a bundled reference. Choose My frequencies to review the imported records; no reference was changed.")
            sources.update(_sources(conn))
            if table_exists(conn, "frequency_resources"):
                conn.create_collation("CP_DISCOVERY", lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()))
                where, params = _frequency_predicates(search=search, service=frequency_service, active=frequency_active,
                    collection=collection, states=states, bands=bands, modes=modes, purpose=purpose, source=source, include_national=include_national)
                if local_only:
                    where += " AND COALESCE(f.receive_hz,f.center_hz) BETWEEN 30000000 AND 2999999999 AND f.resource_kind<>'band_range'"
                base = " FROM frequency_resources f JOIN resource_catalog_sources s ON s.source_key=f.source_key WHERE " + where
                canonical_total = conn.execute("SELECT COUNT(*)" + base, params).fetchone()[0]
                reference_count = len(resources)
                canonical_offset = max(0, offset - reference_count)
                canonical_rows = list(conn.execute("SELECT f.*" + base + " ORDER BY f.label COLLATE CP_DISCOVERY,f.frequency_resource_key LIMIT ? OFFSET ?", (*params, MAX_RESULTS + reference_count, canonical_offset)))
                sources.update(_sources(conn, [row["source_key"] for row in canonical_rows]))
                for row in canonical_rows:
                    resource = store._frequency_from_row(row)
                    resources.append(resource)
                    publisher = sources.get(resource.source_key)
                    jurisdiction = resource.jurisdiction or (publisher.jurisdiction if publisher else "") or ""
                    areas = _areas(jurisdiction, resource.coverage)
                    origin = {}
                    try:
                        parsed = json.loads(resource.provenance or "{}")
                        if isinstance(parsed, dict) and parsed.get("type") == "commsplan-frequency-reference" and parsed.get("version") == 1:
                            origin = parsed
                    except (ValueError, TypeError):
                        pass
                    areas = _reference_areas(resource.provenance, resource.jurisdiction, resource.coverage) or areas
                    details[resource.frequency_resource_key] = FrequencyReferenceDetails(
                        origin.get("publisher") or (publisher.label if publisher else "Unknown source"),
                        safe_publisher_url(origin.get("url") or (publisher.source_uri or "" if publisher else "")),
                        origin.get("checked") or (publisher.last_verified_utc if publisher else None),
                        origin.get("revision") or (publisher.version if publisher else None),
                        "US" if jurisdiction == "US" or areas else "", areas, "groups" if collection == "groups" else "mine",
                        meaning="Band-plan range" if resource.resource_kind == "band_range" else "Published frequency",
                        notes=("Station copy of a published reference; current values are operator-owned. " if origin else "") + (resource.notes or ""))
            total = canonical_total + reference_count
            start = offset - canonical_offset
            resources = sorted(resources, key=lambda r: (r.label.casefold(), r.frequency_resource_key))[start:start + MAX_RESULTS]
            usage = _usage(conn, [r.frequency_resource_key for r in resources],
                (("net_directory_sessions", "frequency_resource_key", "directory_sessions"), ("local_net_schedules", "frequency_resource_key", "local_net_schedules")))
        else:
            total = len(resources)
            resources = sorted(resources, key=lambda r: (r.label.casefold(), r.frequency_resource_key))[offset:offset + MAX_RESULTS]
    finally:
        if conn is not None: conn.close()
    if cancelled():
        from concurrent.futures import CancelledError
        raise CancelledError()
    for resource in resources:
        usage.setdefault(resource.frequency_resource_key, ResourceUsage(resource.frequency_resource_key, 0))
    links = _publisher_rows(data, states=states, include_national=include_national, search=search) if collection == "regional" else ()
    return ResourceCatalogSnapshot(sources, tuple(resources), (), {}, usage, {}, {}, discovery_details={r.frequency_resource_key: details[r.frequency_resource_key] for r in resources},
        publisher_references=links, discovery_states=tuple((r["code"], r["name"]) for r in data["states"]), frequency_total=total)


def load_net_discovery_snapshot(store: ResourceCatalogStore, *, search="", active=True, states=(), bands=(), modes=(),
                                purpose="", include_national=True, offset=0, selected_entry_key=None,
                                cancelled=lambda: False) -> ResourceCatalogSnapshot:
    """One coherent read; no frequency-query dependency on directory tree loads."""
    data = _reference_payload()
    from freqinout.core.bundled_net_discovery import matching_bundled_entries
    from freqinout.core.local_net_workspace_service import profile_identity
    identity = profile_identity(store.db_path) if store.db_path.exists() else None
    states, bands, modes = _tokens(states), _tokens(bands), _tokens(modes)
    offset = max(0, min(int(offset), 100000))
    entries, sessions, frequencies, metadata = (), {}, {}, {}
    sources, total, session_counts, detail_key = {}, 0, {}, None
    conn = store._read_connection()
    try:
        if conn is not None:
            purpose_word = re.compile(r"\b" + re.escape(str(purpose).strip()) + r"\b", re.IGNORECASE) if purpose else None
            conn.create_function("CP_DIRECTORY_PURPOSE", 1,
                lambda value: int(bool(purpose_word and purpose_word.search(str(value or "")))), deterministic=True)
            def directory_mode(mode, provenance):
                try:
                    origin = json.loads(provenance or "{}")
                    application = origin.get("application", "") if isinstance(origin, dict) else ""
                except (ValueError, TypeError):
                    application = ""
                return int(_mode_matches(mode or "", application, modes))
            conn.create_function("CP_DIRECTORY_MODE", 2, directory_mode, deterministic=True)
            conn.set_progress_handler(lambda: int(cancelled()), 1000)
            conn.execute("BEGIN")
            conn.create_collation("CP_NET_DISCOVERY", lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()))
            bundle, reference_entries = matching_bundled_entries(conn, search=search, active=active,
                states=states, bands=bands, modes=modes, purpose=purpose, include_national=include_national)
            canonical_offset = max(0, offset - len(reference_entries))
            sources = _sources(conn)
            if table_exists(conn, "net_directory_entries"):
                clauses, params = ["1=1"], []
                managed = tuple(e.net_entry_key for e in bundle.entries)
                if managed:
                    clauses.append(f"e.net_entry_key NOT IN ({','.join('?' for _ in managed)})")
                    params.extend(managed)
                if active is not None: clauses.append("e.active=? AND e.retired=?"); params.extend((int(active), int(not active)))
                if search:
                    clauses.append("(" + " OR ".join(f"LOWER(COALESCE(e.{field},'')) LIKE ? ESCAPE '\\'" for field in ("name", "description", "scope", "contact_info")) + ")")
                    params.extend([_literal(search)] * 4)
                if states:
                    geographic = _state_sql("e.scope", states, include_national, params)
                    clauses.append(f"({geographic} OR e.scope='international')" if include_national else geographic)
                elif not include_national: clauses.append("COALESCE(e.scope,'') NOT IN ('US','international')")
                if purpose:
                    # Match the published purpose text, including descriptive
                    # phrases. This does not infer a net category from its name.
                    clauses.append("CP_DIRECTORY_PURPOSE(e.description)=1")
                if bands or modes:
                    choices, choice_params = _frequency_predicates(search="", service=None, active=True, collection="all", states=(), bands=bands, modes=(), purpose="", source="", include_national=True)
                    choices = choices.replace("f.mode", "COALESCE(NULLIF(ns.mode,''),f.mode)")
                    if modes:
                        choices += " AND CP_DIRECTORY_MODE(COALESCE(NULLIF(ns.mode,''),f.mode),f.provenance)=1"
                    clauses.append("EXISTS (SELECT 1 FROM net_directory_sessions ns JOIN frequency_resources f ON f.frequency_resource_key=ns.frequency_resource_key WHERE ns.net_entry_key=e.net_entry_key AND ns.active=1 AND ns.retired=0 AND " + choices + ")")
                    params.extend(choice_params)
                where = " AND ".join(clauses)
                total = conn.execute("SELECT COUNT(*) FROM net_directory_entries e WHERE " + where, params).fetchone()[0]
                entries = tuple(store._entry_from_row(r) for r in conn.execute("SELECT e.* FROM net_directory_entries e WHERE " + where + " ORDER BY e.name COLLATE CP_NET_DISCOVERY,e.net_entry_key LIMIT ? OFFSET ?", (*params, MAX_RESULTS + len(reference_entries), canonical_offset)))
                sources.update(_sources(conn, [e.source_key for e in entries]))
                detail_key = selected_entry_key if selected_entry_key in {e.net_entry_key for e in entries} else entries[0].net_entry_key if entries else None
                for entry in entries:
                    session_counts[entry.net_entry_key] = conn.execute("SELECT COUNT(*) FROM net_directory_sessions WHERE net_entry_key=?", (entry.net_entry_key,)).fetchone()[0]
                    sessions[entry.net_entry_key] = tuple(store._session_from_row(r) for r in conn.execute("SELECT * FROM net_directory_sessions WHERE net_entry_key=? ORDER BY retired,active DESC,local_start_time,net_session_key LIMIT ?", (entry.net_entry_key, 200 if entry.net_entry_key == detail_key else 1)))
                    source = sources.get(entry.source_key)
                    scope = entry.scope or ""
                    areas = _areas(scope)
                    metadata[entry.net_entry_key] = FrequencyReferenceDetails(source.label if source else "Unknown source", source.source_uri or "" if source else "",
                        entry.last_verified_utc, source.version if source else None, "US" if scope == "US" or areas else "", areas,
                        purpose=entry.description or "")
                frequency_keys = {s.frequency_resource_key for values in sessions.values() for s in values if s.frequency_resource_key}
                # Retain a bounded initial picker catalog and every frequency referenced on this page.
                for r in conn.execute("SELECT * FROM frequency_resources WHERE active=1 AND retired=0 ORDER BY label LIMIT 200"):
                    item = store._frequency_from_row(r); frequencies[item.frequency_resource_key] = item
                for key in frequency_keys:
                    row = conn.execute("SELECT * FROM frequency_resources WHERE frequency_resource_key=?", (key,)).fetchone()
                    if row: frequencies[key] = store._frequency_from_row(row)
                sources.update(_sources(conn, [f.source_key for f in frequencies.values()] + [s.source_key for values in sessions.values() for s in values]))
            entry_usage = _usage(conn, [e.net_entry_key for e in entries], (("net_directory_sessions", "net_entry_key", "directory_sessions"), ("local_net_schedules", "net_entry_key", "local_net_schedules")))
            session_usage = _usage(conn, [s.net_session_key for values in sessions.values() for s in values], (("local_net_schedules", "net_session_key", "local_net_schedules"), ("net_schedule", "net_session_key", "hf_schedules"), ("net_schedule_tab", "net_session_key", "hf_schedules")))
            frequency_usage = _usage(conn, list(frequencies), (("net_directory_sessions", "frequency_resource_key", "directory_sessions"), ("local_net_schedules", "frequency_resource_key", "local_net_schedules")))
        else:
            entry_usage, session_usage, frequency_usage = {}, {}, {}
            bundle, reference_entries = matching_bundled_entries(search=search, active=active,
                states=states, bands=bands, modes=modes, purpose=purpose, include_national=include_national)
            canonical_offset = 0
        total += len(reference_entries)
        start = offset - canonical_offset
        entries = tuple(sorted((*entries, *reference_entries), key=lambda e: (e.name.casefold(), e.net_entry_key))[start:start + MAX_RESULTS])
        for key, value in bundle.sources.items():
            sources.setdefault(key, value)
        for entry in entries:
            key = entry.net_entry_key
            if entry in reference_entries:
                session_counts[key] = len(bundle.sessions_by_entry[key])
                sessions[key] = bundle.sessions_by_entry[key][:200]
                metadata[key] = bundle.entry_metadata[key]
                for session in sessions[key]:
                    frequency = next((f for f in bundle.frequencies if f.frequency_resource_key == session.frequency_resource_key), None)
                    if frequency is not None:
                        frequencies[frequency.frequency_resource_key] = frequency
        detail_key = selected_entry_key if selected_entry_key in {e.net_entry_key for e in entries} else entries[0].net_entry_key if entries else None
        visible = {e.net_entry_key for e in entries}
        sessions = {key: value for key, value in sessions.items() if key in visible}
        # Merged sorting may change the page's selected canonical entry. Load
        # that entry's detail before declaring directory_detail_key complete.
        if conn is not None and detail_key is not None and detail_key not in {e.net_entry_key for e in reference_entries}:
            sessions[detail_key] = tuple(store._session_from_row(r) for r in conn.execute(
                "SELECT * FROM net_directory_sessions WHERE net_entry_key=? ORDER BY retired,active DESC,local_start_time,net_session_key LIMIT 200", (detail_key,)))
            for session in sessions[detail_key]:
                if session.frequency_resource_key and session.frequency_resource_key not in frequencies:
                    row = conn.execute("SELECT * FROM frequency_resources WHERE frequency_resource_key=?", (session.frequency_resource_key,)).fetchone()
                    if row:
                        frequency = store._frequency_from_row(row)
                        frequencies[frequency.frequency_resource_key] = frequency
            sources.update(_sources(conn, [s.source_key for values in sessions.values() for s in values] + [f.source_key for f in frequencies.values()]))
        if conn is not None:
            session_usage = _usage(conn, [s.net_session_key for values in sessions.values() for s in values],
                (("local_net_schedules", "net_session_key", "local_net_schedules"), ("net_schedule", "net_session_key", "hf_schedules"), ("net_schedule_tab", "net_session_key", "hf_schedules")))
    finally:
        if conn is not None: conn.close()
    if identity is not None and profile_identity(store.db_path) != identity:
        raise RuntimeError("The profile changed while loading meetings. Refresh the directory.")
    return ResourceCatalogSnapshot(sources, tuple(frequencies.values()), entries, sessions, frequency_usage, entry_usage, session_usage,
        publisher_references=_publisher_rows(data, states=states, include_national=include_national, search=search, kinds={"net_directory"}),
        discovery_states=tuple((r["code"], r["name"]) for r in data["states"]), directory_total=total, entry_metadata=metadata,
        directory_detail_key=detail_key, session_counts=session_counts, profile_identity=identity)


@dataclass(frozen=True)
class LocalFrequencyPage:
    rows: tuple[FrequencyResource, ...]
    total: int
    profile_identity: tuple[str, int, int] | None
    reference_keys: frozenset[str]


def load_local_frequency_page(store: ResourceCatalogStore, search="", service=None, offset=0) -> LocalFrequencyPage:
    """Local plans share the full discovery query, not a post-page HF exclusion."""
    from freqinout.core.local_net_workspace_service import profile_identity
    identity = profile_identity(store.db_path) if store.db_path.exists() else None
    snapshot = load_frequency_discovery_snapshot(store, frequency_search=search, frequency_service=service,
        frequency_offset=offset, local_only=True)
    if identity is not None and profile_identity(store.db_path) != identity:
        raise RuntimeError("The profile changed while loading frequencies. Reopen the picker.")
    return LocalFrequencyPage(snapshot.frequencies, snapshot.frequency_total or 0, identity,
        frozenset(key for key, value in snapshot.discovery_details.items() if value.reference_only))


def adopt_reference_frequencies(store: ResourceCatalogStore, resources, expected_identity) -> tuple[FrequencyResource, ...]:
    """Explicit Choose/Add creates only selected station copies, atomically.

    Browsing never calls this operation. Repeated selection reuses an existing
    station copy without resetting operator edits, retirements or accepted plans.
    """
    import uuid
    from freqinout.core.local_net_workspace_service import _CatalogConnectionStore, profile_identity
    from freqinout.core.resource_catalog_store import STATION_MANUAL_SOURCE_KEY
    if expected_identity is None or profile_identity(store.db_path) != tuple(expected_identity):
        raise RuntimeError("The profile changed. Reopen the frequency picker before selecting.")
    selected = tuple(resources)
    if len(selected) > 2000:
        raise ValueError("Choose no more than 2000 frequencies")
    references = {}
    if any(r.frequency_resource_key.startswith("discovery-frequency:") for r in selected):
        references = {r.frequency_resource_key: r for collection in ("calling", "regional")
            for r in load_frequency_discovery_snapshot(store, collection=collection).frequencies}
    # This operation adopts into an initialized profile only. SQLite's default
    # create mode would recreate a vanished profile between validation and open.
    conn = sqlite3.connect(f"{store.db_path.resolve().as_uri()}?mode=rw", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    result, seen = [], set()
    try:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if profile_identity(store.db_path) != tuple(expected_identity):
                raise RuntimeError("The profile changed. Reopen the frequency picker before selecting.")
            target = _CatalogConnectionStore(store.db_path, conn, writable=True)
            for resource in selected:
                reference = references.get(resource.frequency_resource_key)
                if reference is not None:
                    if reference != resource:
                        raise ValueError("The published reference changed. Refresh before selecting.")
                    target.ensure_station_source()
                    key = "frequency_local_reference:" + str(uuid.uuid5(uuid.NAMESPACE_URL, resource.frequency_resource_key))
                    current = target.get_frequency(key)
                    if current is not None:
                        try: origin = json.loads(current.provenance or "{}").get("origin_key")
                        except (ValueError, AttributeError): origin = None
                        if current.source_key != STATION_MANUAL_SOURCE_KEY or origin != resource.frequency_resource_key:
                            raise ValueError("A station frequency identity conflicts with this reference; no selection was changed.")
                        operating_fields = ("resource_kind", "service", "band", "lower_hz", "upper_hz",
                            "receive_hz", "transmit_hz", "center_hz", "offset_hz", "mode", "bandwidth_hz", "tone")
                        if any(getattr(current, name) != getattr(resource, name) for name in operating_fields):
                            raise ValueError("Your saved copy has different radio values. Select that station frequency directly to review and use it; your edits were preserved.")
                    else:
                        origin = json.loads(resource.provenance or "{}")
                        origin["origin_key"] = resource.frequency_resource_key
                        current = target.create_frequency(replace(resource, frequency_resource_key=key,
                            source_key=STATION_MANUAL_SOURCE_KEY, provenance=json.dumps(origin, sort_keys=True),
                            content_hash=None, content_version=None, version_hash=None))
                else:
                    current = target.get_frequency(resource.frequency_resource_key)
                    if current != resource:
                        raise ValueError("A selected frequency changed. Refresh before selecting.")
                if current is None or current.retired or not current.active or current.resource_kind == "band_range":
                    raise ValueError("Choose a listed channel frequency; the existing record was preserved.")
                if current.frequency_resource_key not in seen:
                    result.append(current); seen.add(current.frequency_resource_key)
            if profile_identity(store.db_path) != tuple(expected_identity):
                raise RuntimeError("The profile changed before selection completed; no references were committed.")
        return tuple(result)
    finally:
        conn.close()
