"""Bounded, read-only evidence briefs. Call only from a background read lane."""
from __future__ import annotations

from dataclasses import dataclass, replace
import datetime as dt
import json
import sqlite3
import threading
import time
from pathlib import Path

from freqinout.core.group_utils import normalize_group_name
from freqinout.core.message_summary import normalize_message_source_family
from freqinout.core.sop_awareness import SopAttentionSnapshot, SopAttentionItem
from freqinout.core.operator_identity import canonical_callsign, resolve_operator_identity
from freqinout.core.sqlite_utils import connect_sqlite_readonly


@dataclass(frozen=True)
class SearchRequest:
    kind: str
    query: str
    group: str = ""
    source: str = ""
    since: float = 0.0
    scope_label: str = "All groups · All sources · retained traffic"


@dataclass(frozen=True)
class EvidenceItem:
    message_id: str
    source_family: str
    source_ref: str
    callsign: str
    group_name: str
    received_utc: str
    summary: str
    status: str


@dataclass(frozen=True)
class SearchBrief:
    kind: str
    query: str
    scope_label: str
    evidence: tuple[EvidenceItem, ...] = ()
    limited: bool = False
    coverage: tuple[str, ...] = ()
    summaries: tuple[str, ...] = ()
    sop_matches: tuple[SopAttentionItem, ...] = ()
    sop_state: str = "pending"


def read_search_brief(path: Path, request: SearchRequest, cancel: threading.Event | None = None, sop: SopAttentionSnapshot | None = None, *, deadline: float | None = None) -> SearchBrief:
    """Exact indexed entity lookup; never initializes schema or reads message files."""
    if request.kind not in {"callsign", "topic", "event"} or not request.query.strip():
        raise ValueError("Choose callsign, topic, or SOP event and enter a value.")
    request = replace(request, group=normalize_group_name(request.group), source=request.source.strip().lower())
    families = _source_families(request.source)
    query = request.query.strip()[:120]
    canonical = canonical_callsign(query) if request.kind == "callsign" else query.lower()
    notes = ["Received reports are evidence, not independently verified facts. Contradictory reports remain visible. Source filters use the canonical primary source."]
    notes.append("Observation references without a canonical link may describe the same report; receipt counts are not independent confirmations. Link resolution covers up to 64 sources per family.")
    deadline = min(deadline, time.monotonic() + 2.0) if deadline is not None else time.monotonic() + 2.0
    conn = connect_sqlite_readonly(path, row_factory=sqlite3.Row, timeout=.25)
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline or bool(cancel and cancel.is_set())), 1000)
    items: dict[str, EvidenceItem] = {}
    limited = False
    source_cache = {}
    try:
        if cancel and cancel.is_set():
            raise RuntimeError("Search cancelled")
        tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        keys = [canonical]
        if request.kind == "callsign" and {"operator_callsign_history", "operator_identities"} <= tables:
            # Multiple historical owners must not be merged into one operator.
            owners = conn.execute("SELECT DISTINCT operator_id FROM operator_callsign_history WHERE callsign=? COLLATE NOCASE LIMIT 2", (canonical,)).fetchall()
            if len(owners) > 1:
                return SearchBrief(request.kind, query, request.scope_label, coverage=("This callsign has multiple recorded owners. Select an operator in Operators before reviewing identity history.",))
            identity = resolve_operator_identity(conn, canonical, schema_ready=True)
            if identity:
                keys.append(identity.operator_id)
                notes.append(f"Recorded identity: {identity.current_callsign}; matching alias: {canonical}.")
        if {"message_projection", "ops_focus_message_entities"} <= tables:
            item_schema = {"message_intelligence_parents", "message_intelligence_items", "message_intelligence_item_topics", "intelligence_item_context_overrides"} <= tables
            from freqinout.core.intelligence_receipts import receipt_free_scope
            receipt_scope = receipt_free_scope(conn)
            if item_schema:
                # Context, visibility and topic predicates are applied before LIMIT.
                child_clauses = ["p.deleted=0", "p.archived=0", "p.inbox_visible=1", "p.received_ts>=?",
                    "ip.body_complete=1", "COALESCE(o.kind,i.context_kind) IN ('real','unknown')",
                    "CASE WHEN o.kind IS NOT NULL THEN o.kind != 'unknown' ELSE i.context_conflicted=0 END"]
                child_clauses.append(receipt_free_scope(conn, item_text="json_extract(i.data_json,'$.text')"))
                child_params: list[object] = [request.since]
                if request.kind == "topic":
                    child_clauses.append("EXISTS (SELECT 1 FROM message_intelligence_item_topics t WHERE t.item_id=i.item_id AND t.topic=? COLLATE NOCASE)")
                    child_params.append(canonical)
                else:
                    child_clauses.append("EXISTS (SELECT 1 FROM ops_focus_message_entities e WHERE e.message_id=p.message_id AND e.kind=? AND e.canonical_id IN (" + ",".join("?" for _ in keys) + ") AND e.deleted=0 AND e.archived=0)")
                    child_params.extend((request.kind, *keys))
                if request.group:
                    child_clauses.append("p.group_name=?")
                    child_params.append(request.group)
                if request.source:
                    child_clauses.append("p.source_family COLLATE NOCASE IN (" + ",".join("?" for _ in families) + ")")
                    child_params.extend(families)
                rows = conn.execute("""SELECT i.item_id,i.data_json,p.message_id,p.source_family,p.primary_source_id,
                    p.from_call,p.group_name,p.received_utc,p.status FROM message_intelligence_items i
                    JOIN message_intelligence_parents ip ON ip.parent_id=i.parent_id
                    JOIN message_projection p ON p.message_id=i.parent_id
                    LEFT JOIN intelligence_item_context_overrides o ON o.revision=(
                        SELECT MAX(revision) FROM intelligence_item_context_overrides WHERE item_id=i.item_id)
                    WHERE """ + " AND ".join(child_clauses) + " ORDER BY p.received_ts DESC,i.item_id LIMIT 201", child_params).fetchall()
                limited = len(rows) > 200
                for row in rows[:200]:
                    data = json.loads(row[1])
                    key = "item:" + str(row[0])
                    receipt = _message_receipt(conn, str(row[2]), str(row[4] or ""), tables)
                    items[key] = EvidenceItem(key, str(row[3] or ""), receipt + "#item:" + str(row[0]), str(row[5] or ""), str(row[6] or ""), str(row[7] or ""), str(data.get("text") or "No retained summary")[:1200], str(row[8] or "Unverified report"))
                if conn.execute("SELECT 1 FROM message_projection p LEFT JOIN message_intelligence_parents ip ON ip.parent_id=p.message_id WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1 AND (ip.parent_id IS NULL OR ip.body_complete=0) LIMIT 1").fetchone():
                    notes.append("Historical item indexing is incomplete; legacy results may lack separated traffic context.")
            placeholders = ",".join("?" for _ in keys)
            clauses = ["e.kind=?", f"e.canonical_id IN ({placeholders})", "e.deleted=0", "e.archived=0", "p.deleted=0", "p.archived=0", "e.received_ts>=?"]
            clauses.append(receipt_scope)
            params: list[object] = [request.kind, *keys, request.since]
            if request.group:
                clauses.extend(("e.group_name=?", "p.group_name=?"))
                params.extend((request.group, request.group))
            if request.source:
                clauses.append("e.source_family COLLATE NOCASE IN (" + ",".join("?" for _ in families) + ")")
                params.extend(families)
                clauses.append("p.source_family COLLATE NOCASE IN (" + ",".join("?" for _ in families) + ")")
                params.extend(families)
            clauses.append("p.received_ts>=?")
            params.append(request.since)
            if item_schema:
                clauses.append("NOT EXISTS (SELECT 1 FROM message_intelligence_parents ip WHERE ip.parent_id=p.message_id)")
            rows = conn.execute("SELECT DISTINCT p.message_id,p.source_family,p.primary_source_id,p.from_call,p.group_name,p.received_utc,p.summary,p.subject,p.status FROM ops_focus_message_entities e JOIN message_projection p ON p.message_id=e.message_id WHERE " + " AND ".join(clauses) + " ORDER BY e.received_ts DESC LIMIT 201", params).fetchall()
            if rows and not item_schema:
                notes.append("Historical item indexing is incomplete; legacy results may lack separated traffic context.")
            limited = limited or len(rows) > 200
            for row in rows[:200]:
                item = EvidenceItem(str(row[0]), str(row[1] or ""), _message_receipt(conn, str(row[0]), str(row[2] or ""), tables), str(row[3] or ""), str(row[4] or ""), str(row[5] or ""), str(row[6] or row[7] or "No retained summary")[:1200], str(row[8] or "Unverified report"))
                items[item.message_id] = item
            if "ops_focus_backfill_state" in tables:
                states = conn.execute("SELECT complete FROM ops_focus_backfill_state LIMIT 8").fetchall()
                if not states or any(not row[0] for row in states):
                    notes.append("Historical entity indexing is incomplete; results may omit retained traffic.")
        else:
            notes.append("Message entity index is not available yet. Search does not build it.")
        # Observation topics use indexed exact labels. Common canonical variants
        # include ingest's title-case labels; arbitrary case variants are not scanned.
        if "observation_projection" in tables and request.kind != "event":
            params = []
            if request.kind == "callsign":
                match = "o.from_call=?"
                params.append(canonical)
                notes.append("Observation callsigns match the entered callsign only; historical aliases are not inferred.")
                join = ""
            elif "observation_projection_topics" in tables:
                variants = tuple(dict.fromkeys((query, canonical, query.title(), query.upper())))
                match = "t.topic IN (" + ",".join("?" for _ in variants) + ")"
                params.extend(variants)
                join = " JOIN observation_projection_topics t ON t.observation_id=o.observation_id"
            else:
                match = "0"
                join = ""
                notes.append("Observation topic index is unavailable.")
            safe_json = "CASE WHEN json_valid(o.provenance_json) THEN o.provenance_json ELSE '{}' END"
            override = ""
            if "intelligence_item_context_overrides" in tables:
                join += f" LEFT JOIN intelligence_item_context_overrides io ON io.revision=(SELECT MAX(revision) FROM intelligence_item_context_overrides WHERE item_id=json_extract({safe_json}, '$.item_id'))"
                override = "io.kind, "
            clauses = [match, "(?=0 OR julianday(o.received_utc)>=julianday(?,'unixepoch'))",
                       f"COALESCE(json_extract({safe_json}, '$.body_complete'),1)=1",
                       f"COALESCE({override}json_extract({safe_json}, '$.traffic_context.kind'), CASE WHEN o.exercise_flag THEN 'exercise' ELSE 'unknown' END) IN ('real','unknown')",
                       (f"CASE WHEN io.kind IS NOT NULL THEN io.kind != 'unknown' ELSE COALESCE(json_extract({safe_json}, '$.traffic_context.conflicted'),0)=0 END" if override else f"COALESCE(json_extract({safe_json}, '$.traffic_context.conflicted'),0)=0")]
            # Suppress known message-derived observations before the bound, even
            # when the canonical parent is archived or deleted. The post-read
            # link resolver handles family aliases and additional file forms.
            base_ref = "CASE WHEN instr(o.source_ref,'#item:')>0 THEN substr(o.source_ref,1,instr(o.source_ref,'#item:')-1) ELSE o.source_ref END"
            if "message_projection" in tables:
                clauses.append(f"NOT EXISTS (SELECT 1 FROM message_projection linked WHERE linked.message_id=({base_ref}))")
            if {"message_external_refs", "message_sources", "message_projection"} <= tables:
                aliases = (("js8", "js8call"), ("spotter", "fiospotter", "js8spotter", "sitrep"),
                           ("commstat", "commstat_rf"), ("mesh", "meshcore", "meshtastic", "local_mesh"),
                           ("bbs", "varac_bbs", "bbs_archive"), ("nbems", "flmsg", "flamp", "fastlight"))
                same_family = ["s.source_family=o.source_family COLLATE NOCASE"]
                for family in aliases:
                    values = ",".join("'" + value + "'" for value in family)
                    same_family.append(f"(lower(s.source_family) IN ({values}) AND lower(o.source_family) IN ({values}))")
                clauses.append(f"""NOT EXISTS (SELECT 1 FROM message_external_refs r
                    JOIN message_sources s ON s.source_id=r.source_id
                    JOIN message_projection linked ON linked.message_id=r.message_id
                    WHERE ({' OR '.join(same_family)}) AND
                    ((r.external_kind='spotter_message' AND ({base_ref})='spotter_traffic:'||r.external_key)
                     OR (r.external_kind='commstat_artifact' AND ({base_ref})='commstat_artifacts:'||r.external_key)
                     OR (r.external_kind='local_ncs_report' AND ({base_ref})='local_operator_reports:'||r.external_key)
                     OR (r.external_kind IN ('js8_message','varac_message') AND ({base_ref})=r.external_kind||':'||r.external_key)
                     OR (r.external_kind LIKE '%_file' AND ({base_ref})='file:'||r.external_path)))""")
            from freqinout.core.intelligence_receipts import contains_rrsr
            conn.create_function('mi_rrsr', -1, contains_rrsr, deterministic=True)
            clauses.append("NOT mi_rrsr(o.summary,o.subject)")
            params.extend((request.since, request.since))
            if request.source:
                clauses.append("o.source_family COLLATE NOCASE IN (" + ",".join("?" for _ in families) + ")")
                params.extend(families)
            rows = conn.execute("SELECT DISTINCT o.observation_id,o.source_family,o.source_ref,o.from_call,o.groups_json,o.received_utc,o.summary,o.subject,o.status FROM observation_projection o" + join + " WHERE " + " AND ".join(clauses) + " ORDER BY julianday(o.received_utc) DESC LIMIT 201", params).fetchall()
            limited = limited or len(rows) > 200
            if request.group and len(rows) > 200:
                notes.append("Observation group filtering covers the latest 200 matching candidates; older scoped reports may be omitted.")
            for row in rows[:200]:
                ref = str(row[2] or "")
                # Message-derived observations are not a second independent report,
                # including when canonical retention/deletion policy hid the message.
                # A derived receipt cannot resurrect an archived or deleted report.
                if _linked_message(conn, ref, str(row[1] or ""), tables, source_cache):
                    continue
                try:
                    groups = json.loads(row[4] or "[]")
                    if not isinstance(groups, list):
                        raise ValueError("Expected a group list")
                except (ValueError, TypeError):
                    groups = []
                    if "Some observation group labels could not be read." not in notes:
                        notes.append("Some observation group labels could not be read.")
                if request.group and request.group not in {normalize_group_name(g) for g in groups}:
                    continue
                key = "observation:" + str(row[0])
                items[key] = EvidenceItem(key, str(row[1] or ""), ref, str(row[3] or ""), (request.group or (str(groups[0]) if groups else "")), str(row[5] or ""), str(row[6] or row[7] or "No retained summary")[:1200], str(row[8] or "Unverified report"))
        elif request.kind == "event":
            notes.append("Event search covers indexed message event labels. Observation event history and incident confirmation are not available in this slice.")
        if cancel and cancel.is_set():
            raise RuntimeError("Search cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Search exceeded its time budget")
        evidence = tuple(sorted(items.values(), key=lambda item: _received_epoch(item.received_utc), reverse=True)[:200])
        limited = limited or len(items) > 200
        summaries = tuple(f"{item.callsign or item.source_family} · {item.received_utc} · {item.summary[:280]}" for item in evidence[:8])
        notes.append("An empty result means no matching indexed evidence in this scope; it does not establish absence of an event.")
        if any(item.source_ref.startswith("source:") for item in evidence):
            notes.append("Some messages lack receipt identifiers; source: entries identify their source only.")
        matches = tuple(item for item in (sop.items if sop else ())
            if (not request.group or item.group_name.upper() == request.group.upper())
            and canonical.casefold() in (item.label + " " + item.description).casefold())[:8]
        if sop and sop.state != "fresh":
            notes.append(f"SOP instruction coverage is {sop.state}; matches use the last published reminder details.")
        return SearchBrief(request.kind, query, request.scope_label, evidence, limited, tuple(notes), summaries,
            matches, sop.state if sop else "pending")
    finally:
        conn.close()


def _source_families(source: str) -> tuple[str, ...]:
    normalized = normalize_message_source_family(source)
    if source == "nbems":
        return ("nbems", "flmsg", "flamp", "fastlight")
    return {
        "js8": ("js8", "js8call"), "spotter": ("spotter", "fiospotter", "js8spotter", "sitrep"),
        "commstat": ("commstat", "commstat_rf"), "mesh": ("mesh", "meshcore", "meshtastic", "local_mesh"),
        "bbs": ("bbs", "varac_bbs", "bbs_archive"),
    }.get(normalized, (normalized,))


def _message_receipt(conn, message_id: str, source_id: str, tables: set[str]) -> str:
    if "message_external_refs" in tables:
        row = conn.execute("SELECT external_kind,external_key FROM message_external_refs WHERE message_id=? AND source_id=? ORDER BY id LIMIT 1", (message_id, source_id)).fetchone()
        if row:
            prefix = {"spotter_message": "spotter_traffic", "commstat_artifact": "commstat_artifacts"}.get(row[0], row[0])
            return f"{prefix}:{row[1]}"
    return f"source:{source_id}" if source_id else f"canonical:{message_id}"


def _linked_message(conn, ref: str, family: str, tables: set[str], source_cache: dict) -> bool:
    ref = ref.split('#item:', 1)[0]
    if "message_projection" not in tables or not ref:
        return False
    if conn.execute("SELECT 1 FROM message_projection WHERE message_id=? LIMIT 1", (ref,)).fetchone():
        return True
    if not {"message_external_refs", "message_sources"} <= tables:
        return False
    prefix, _, key = ref.partition(":")
    kind = {"spotter_traffic": "spotter_message", "commstat_artifacts": "commstat_artifact", "js8_message": "js8_message", "varac_message": "varac_message"}.get(prefix)
    if prefix == "file" and key:
        for file_kind in tuple(f"{candidate}_file" for candidate in _source_families(family)):
            if conn.execute("SELECT 1 FROM message_external_refs r JOIN message_projection p ON p.message_id=r.message_id WHERE r.external_kind=? AND r.external_path=? LIMIT 1", (file_kind, key)).fetchone():
                return True
        return False
    if not kind or not key:
        return False
    families = _source_families(family)
    if families not in source_cache:
        source_cache[families] = tuple(row[0] for row in conn.execute("SELECT source_id FROM message_sources WHERE source_family COLLATE NOCASE IN (" + ",".join("?" for _ in families) + ") LIMIT 64", families))
    sources = source_cache[families]
    if not sources:
        return False
    return bool(conn.execute("SELECT 1 FROM message_external_refs r JOIN message_projection p ON p.message_id=r.message_id WHERE r.source_id IN (" + ",".join("?" for _ in sources) + ") AND r.external_kind=? AND r.external_key=? LIMIT 1", (*sources, kind, key)).fetchone())



def _received_epoch(value: str) -> float:
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return 0.0


def save_guidance_preference(path: Path, enabled: bool) -> bool:
    """Worker-only, one existing setting key; no schema or global settings reload."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=rw", uri=True, timeout=.25)
    try:
        conn.execute("PRAGMA busy_timeout=250")
        with conn:
            conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", ("controlfreq_sop_guidance", json.dumps(bool(enabled))))
        return True
    finally:
        conn.close()
