"""Immutable, bounded Ops search reads. Call only from a background lane."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
import sqlite3
import threading
import time
from pathlib import Path
from types import MappingProxyType

from .group_utils import normalize_group_name
from .message_summary import normalize_message_source_family
from .intelligence_receipts import receipt_free_scope
from .message_inbox_filters import InboxFilterCriteria, row_matches_workspace_scope
from .message_inbox_query_filter import InboxQueryFilter, projected_filter_row, row_matches_map_context
from .message_projection_store import _projected_message_filter_sql, _projection_callback_expression
from .ops_focus import OpsFocus, OpsFocusSnapshot, OpsFocusSuggestion, build_focus_snapshot, search_focus_suggestions
from .ops_intelligence import SearchBrief, SearchRequest, EvidenceItem, read_search_brief, _message_receipt, _source_families
from .sop_awareness import SopAttentionSnapshot
from .sqlite_utils import connect_sqlite_readonly


@dataclass(frozen=True)
class OpsSearchScope:
    group: str = ""
    source: str = ""
    age_seconds: int = 24 * 60 * 60
    label: str = "Last 24 hours · All groups · All sources"

    def __post_init__(self):
        object.__setattr__(self, "group", normalize_group_name(self.group))
        object.__setattr__(self, "source", str(self.source or "").strip().lower())
        object.__setattr__(self, "age_seconds", max(0, int(self.age_seconds or 0)))


@dataclass(frozen=True)
class OpsSearchRequest:
    text: str
    scope: OpsSearchScope = OpsSearchScope()
    selected: OpsFocus | None = None
    now: float = field(default_factory=time.time)

    def __post_init__(self):
        object.__setattr__(self, "text", " ".join(str(self.text or "").split())[:120])

    @property
    def signature(self):
        """Semantic cache key; a cached publication retains its original clock."""
        return (self.text.casefold(), self.scope, self.selected)


@dataclass(frozen=True)
class OpsSearchPublication:
    request: OpsSearchRequest
    focus: OpsFocus | None
    context: OpsFocusSnapshot | None
    brief: SearchBrief
    checked_at: float
    context_error: str = ""


def _check(cancel, deadline):
    if cancel is not None and cancel.is_set():
        raise RuntimeError("Search cancelled")
    if time.monotonic() >= deadline:
        raise TimeoutError("Search exceeded its time budget. Refine the filters and try again.")


def _progress(conn, cancel, deadline):
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline or bool(cancel and cancel.is_set())), 1000)


def read_ops_suggestions(path: Path, text: str, extras=(), cancel: threading.Event | None = None):
    deadline = time.monotonic() + 2.0
    _check(cancel, deadline)
    conn = connect_sqlite_readonly(path, row_factory=sqlite3.Row, timeout=.25)
    try:
        _progress(conn, cancel, deadline)
        result = search_focus_suggestions(conn, str(text).strip().lstrip("@")[:120], extra_entities=tuple(extras), limit=8, read_only=True)
        _check(cancel, deadline)
        # Ordinary words must not be suggested as invented station identities.
        return tuple(item for item in result if item.focus.provenance != "unresolved_callsign"
                     or (re.search(r"[A-Z]", item.focus.canonical_id) and re.search(r"\d", item.focus.canonical_id)))
    finally:
        conn.close()


def exact_focus(text: str, suggestions: tuple[OpsFocusSuggestion, ...]) -> OpsFocus | None:
    query = str(text).strip().casefold().lstrip("@")
    exact = {}
    for suggestion in suggestions:
        focus = suggestion.focus
        original_id = focus.canonical_id
        if focus.kind == "source":
            focus = replace(focus, canonical_id=normalize_message_source_family(focus.canonical_id))
        if focus.provenance == "unresolved_callsign" and not re.search(r"\d", focus.canonical_id):
            continue
        if suggestion.exact_match or query in {focus.display_label.casefold().lstrip("@"), original_id.casefold().lstrip("@")}:
            exact[(focus.kind, focus.canonical_id)] = focus
    known = {key: focus for key, focus in exact.items() if focus.provenance not in {"unresolved_callsign", "typed_grid", "typed_band"}}
    typed = {key: focus for key, focus in exact.items() if focus.provenance in {"typed_grid", "typed_band"}}
    candidates = known or typed or exact
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def read_ops_search(path: Path, request: OpsSearchRequest, extras=(),
                    cancel: threading.Event | None = None, sop: SopAttentionSnapshot | None = None) -> OpsSearchPublication:
    deadline = time.monotonic() + 4.0
    _check(cancel, deadline)
    focus = request.selected
    if focus is None and request.text:
        focus = exact_focus(request.text, read_ops_suggestions(path, request.text, extras, cancel))
    _check(cancel, deadline)
    context = None
    context_error = ""
    conn = connect_sqlite_readonly(path, row_factory=sqlite3.Row, timeout=.25)
    try:
        conn.execute("BEGIN")
        _progress(conn, cancel, min(deadline, time.monotonic() + 2.0))
        if focus is not None:
            try:
                context = build_focus_snapshot(conn, focus, age_seconds=request.scope.age_seconds,
                    group_filter=request.scope.group, source_filter=request.scope.source, now=request.now, read_only=True, exclude_receipts=True,
                    source_families=tuple(_source_families(request.scope.source)) if request.scope.source else (),
                    entity_ids=tuple(_source_families(focus.canonical_id)) if focus.kind == "source" else ())
            except sqlite3.OperationalError as exc:
                _check(cancel, deadline)
                if "index is not ready" not in str(exc):
                    raise
                context_error = str(exc)
        if context is not None:
            context = replace(context, identity=MappingProxyType(dict(context.identity)))
        _check(cancel, deadline)
        if focus is not None and focus.kind in {"callsign", "topic", "event"}:
            # Keep the existing item-aware and SOP evidence semantics intact.
            conn.close()
            conn = None
            query = (request.text.lstrip("@") if request.selected is None else focus.display_label) if focus.kind == "callsign" else focus.canonical_id
            brief = read_search_brief(path, SearchRequest(focus.kind, query, request.scope.group,
                request.scope.source, request.now - request.scope.age_seconds if request.scope.age_seconds else 0.,
                request.scope.label), cancel, sop, deadline=deadline)
        else:
            _progress(conn, cancel, min(deadline, time.monotonic() + 2.0))
            brief = _projection_brief(conn, request, focus)
        _check(cancel, deadline)
        return OpsSearchPublication(request, focus, context, brief, request.now, context_error)
    finally:
        if conn is not None:
            conn.close()


def _projection_brief(conn, request, focus):
    scope = request.scope
    tokens = request.text.split()
    if focus is None and len(tokens) > 12:
        raise ValueError("Use at most 12 search words, or narrow the filters.")
    plan = InboxQueryFilter(InboxFilterCriteria(now_ts=request.now,
        age_filter_seconds=scope.age_seconds, search_query=""),
        selected_sources=None,
        selected_groups=frozenset({scope.group}) if scope.group else None)

    def matches(mapping):
        refs = mapping.get("_external_refs") or ()
        row = projected_filter_row(mapping, refs)
        if not plan.matches_row(row):
            return False
        if focus is None:
            # Match retained content, not internal dataclass/JSON field names.
            haystack = " ".join(str(mapping.get(name) or "") for name in
                ("search_text", "summary", "subject", "body_preview", "from_call", "to_call", "group_name")).casefold()
            return all(token.casefold() in haystack for token in tokens)
        if focus.kind == "group":
            return row_matches_workspace_scope(row, selected_sources=None,
                selected_groups=frozenset({focus.canonical_id}), configured_groups=frozenset())
        if focus.kind == "source":
            return str(mapping.get("source_family") or "").casefold() in _source_families(focus.canonical_id)
        if focus.kind == "geography":
            kind, _, value = focus.canonical_id.partition(":")
            key = {"state": "state_filter", "region": "fema_region_filter", "grid": "grid_filter"}.get(kind)
            if key:
                return row_matches_map_context(row, {key: value})
        if focus.kind == "band":
            values = getattr(row.payload, "entities", {}) or {}
            bands = []
            if isinstance(values, dict):
                for key in ("band", "bands"):
                    value = values.get(key)
                    if isinstance(value, str):
                        bands.append(value)
                    elif isinstance(value, (tuple, list)):
                        bands.extend(part for part in value if isinstance(part, str))
            if any(value.casefold() == focus.canonical_id.casefold() for value in bands):
                return True
        # Band and any future configured place use an explicit literal boundary.
        text = str(mapping.get("search_text") or "") + " " + str(mapping.get("summary") or "")
        return bool(re.search(r"(?<!\w)" + re.escape(focus.display_label) + r"(?!\w)", text, re.I))

    clauses, params = _projected_message_filter_sql(source_family="", source_families=tuple(_source_families(scope.source)) if scope.source else None,
        group_name="", group_names=None, status="", statuses=None, severity="", from_call="", to_call="",
        message_type="", search_text="", received_after_ts=request.now-scope.age_seconds if scope.age_seconds else 0.,
        received_before_ts=0., include_archived=False, include_deleted=False, include_suppressed=False)
    clauses.append(_projection_callback_expression(conn, "ops_search_matches", matches,
        include_external_refs=plan.requires_external_refs) + "=1")
    receipt = receipt_free_scope(conn)
    rows = conn.execute("SELECT p.* FROM message_projection p WHERE p.message_id IN ("
        "SELECT message_id FROM message_projection WHERE " + " AND ".join(clauses) + ") AND " + receipt +
        " ORDER BY COALESCE(NULLIF(p.received_ts,0),p.event_ts,0) DESC,p.message_id DESC LIMIT 201", tuple(params)).fetchall()
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    evidence = tuple(EvidenceItem(str(row['message_id']), str(row['source_family'] or ''),
        _message_receipt(conn, str(row['message_id']), str(row['primary_source_id'] or ''), tables),
        str(row['from_call'] or ''), str(row['group_name'] or ''), str(row['received_utc'] or row['event_utc'] or ''),
        str(row['summary'] or row['subject'] or row['body_preview'] or 'No retained summary')[:1200],
        str(row['status'] or 'Unverified report')) for row in rows[:200])
    coverage = (("Matches all entered words within the selected scope. " if tokens else "Traffic within the selected filters. ") + "Received reports require source review.",)
    return SearchBrief(focus.kind if focus else "keywords", request.text, scope.label, evidence,
        len(rows)>200, coverage, tuple(item.summary for item in evidence[:8]))
