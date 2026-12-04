"""Shared row adaptation and message eligibility for the projected Inbox."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from freqinout.core.message_inbox_filters import (
    InboxFilterCriteria,
    MessageRowLike,
    row_is_unread_for_focus_count,
    row_matches_inbox_criteria,
    row_matches_inbox_focus,
    row_matches_workspace_scope,
    row_search_text,
)
from freqinout.core.message_intel_filters import row_matches_intel_filters
from freqinout.core.message_projection_payload import ProjectedMessagePayload, projected_payload_from_row
from freqinout.core.message_summary import MessageSummary, message_summary_from_row
from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION, US_STATE_ABBR_FROM_NAME
from freqinout.core.traffic_actionability import OperatorTrafficContext, message_matches_traffic_bucket


INBOX_FOCUS_KEYS = ("all", "new", "forms", "spotter", "commstat", "js8call", "mesh", "varac", "bbs", "local_ncs")


@dataclass(frozen=True)
class ProjectedInboxFilterRow:
    msg_type: str
    status: str
    from_call: str
    to_call: str
    rcv_ts: float
    rcv_display: str
    received_utc: str
    title: str
    origin: str
    payload: ProjectedMessagePayload
    search_text: str
    actionable: bool
    display_type: str
    topics: tuple[str, ...]
    summary: MessageSummary | None = None
    watch_match_ids: tuple[int, ...] = ()


def _get(row: object, key: str) -> object:
    try:
        return row[key]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


def projected_filter_row(
    mapping: Mapping[str, object],
    external_refs: Sequence[Mapping[str, object]] = (),
    *,
    format_received: Callable[[float, str], str] | None = None,
) -> ProjectedInboxFilterRow:
    payload = projected_payload_from_row(mapping, external_refs=tuple(external_refs))
    received_ts = float(_get(mapping, "received_ts") or _get(mapping, "event_ts") or 0.0)
    received_utc = str(_get(mapping, "received_utc") or _get(mapping, "event_utc") or "")
    return ProjectedInboxFilterRow(
        msg_type=str(_get(mapping, "message_type") or payload.message_type or payload.source_label or "Message"),
        status=str(_get(mapping, "status") or "INFO").strip().upper(),
        from_call=str(_get(mapping, "from_call") or ""),
        to_call=str(_get(mapping, "to_call") or ""),
        rcv_ts=received_ts,
        rcv_display=format_received(received_ts, received_utc) if format_received else received_utc,
        received_utc=received_utc,
        title=str(_get(mapping, "summary") or _get(mapping, "subject") or payload.body_preview or ""),
        origin=str(_get(mapping, "source_family") or payload.source_family or "message"),
        payload=payload,
        search_text=str(_get(mapping, "search_text") or ""),
        actionable=bool(_get(mapping, "actionable") or _get(mapping, "operator_attention")),
        display_type=str(_get(mapping, "display_type") or payload.display_type or ""),
        topics=payload.topics,
        watch_match_ids=tuple(_get(mapping, '_watch_match_ids') or ()),
    )


@dataclass(frozen=True)
class InboxQueryFilter:
    """One request's filter values, detached from mutable Inbox controls."""

    criteria: InboxFilterCriteria
    selected_sources: frozenset[str] | None = None
    selected_groups: frozenset[str] | None = None
    configured_groups: frozenset[str] = frozenset()
    bbs_roots: tuple[str, ...] = ()
    format_received: Callable[[float, str], str] | None = None
    map_context: Mapping[str, object] = field(default_factory=dict)
    intel_status: str = ""
    intel_topic: str = ""
    traffic_bucket: str = ""
    traffic_context: OperatorTrafficContext = OperatorTrafficContext()
    watch_ids: frozenset[int] | None = None
    watch_snapshot: object = None
    conditions: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    keyword_mode: str = "any"
    form_choices: Mapping = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        age_filter = self.criteria.age_filter_seconds
        if isinstance(age_filter, list):
            age_filter = tuple(age_filter)
        now_ts = self.criteria.now_ts if self.criteria.now_ts is not None else time.time()
        object.__setattr__(
            self,
            "criteria",
            replace(
                self.criteria,
                focus=str(self.criteria.focus or "all").strip().lower(),
                age_filter_seconds=age_filter,
                excluded_types=frozenset(self.criteria.excluded_types),
                now_ts=now_ts,
            ),
        )
        if self.selected_sources is not None:
            object.__setattr__(self, "selected_sources", frozenset(self.selected_sources))
        if self.selected_groups is not None:
            object.__setattr__(self, "selected_groups", frozenset(self.selected_groups))
        object.__setattr__(self, "configured_groups", frozenset(self.configured_groups))
        object.__setattr__(
            self, "bbs_roots",
            tuple(os.path.normcase(os.path.normpath(root)) for root in self.bbs_roots if root),
        )
        object.__setattr__(self, "map_context", MappingProxyType(dict(self.map_context)))
        if self.watch_ids is not None:
            object.__setattr__(self, 'watch_ids', frozenset(self.watch_ids))
        object.__setattr__(self, 'conditions', tuple(sorted(set(self.conditions) & {'red', 'yellow', 'green', 'unknown'})))
        object.__setattr__(self, 'keywords', tuple(dict.fromkeys(normalize_content_term(k) for k in self.keywords if normalize_content_term(k))))
        object.__setattr__(self, 'keyword_mode', 'all' if self.keyword_mode == 'all' else 'any')
        object.__setattr__(self, 'form_choices', MappingProxyType(dict(self.form_choices)))

    @property
    def content_active(self) -> bool:
        return bool(self.conditions or self.keywords)

    @property
    def requires_external_refs(self) -> bool:
        # Search and Map's text fallback can include retained reference metadata.
        return self.criteria.focus == "bbs" or bool(self.criteria.search_query) or any(
            self.map_context.get(key) for key in ("state_filter", "grid_filter", "fema_region_filter", "concern_only")
        )

    def matches(self, mapping: Mapping[str, object]) -> bool:
        refs = _get(mapping, "_external_refs") or ()
        row = projected_filter_row(mapping, refs, format_received=self.format_received)
        if not self.matches_row(row, check_watch=False, check_content=False):
            return False
        if self.content_active:
            from freqinout.core.inbox_content_evidence import content_evidence
            enriched = projected_payload_from_row(mapping, for_content=True)
            if self.form_choices:
                from freqinout.core.inbox_form_content import augment_form_values
                enriched = augment_form_values(enriched, self.form_choices)
            prepared = content_evidence(enriched)
            if not matches_content_filters(prepared,
                                           self.conditions, self.keywords, self.keyword_mode):
                return False
        if self.watch_ids is not None:
            if self.watch_snapshot is None:
                return False
            return bool(self.watch_snapshot.matching(row, self.watch_ids, first_only=True))
        return True

    def matches_row(self, row: ProjectedInboxFilterRow, *, check_watch=True, check_content=True) -> bool:
        # Worker supplies match IDs. GUI re-filtering never evaluates rules.
        if check_watch and self.watch_ids is not None:
            matches = getattr(row, 'watch_match_ids', ())
            if not matches or (self.watch_ids and self.watch_ids.isdisjoint(matches)):
                return False
        criteria = self.criteria
        sources = self.selected_sources
        if criteria.focus == "bbs":
            if not self._in_bbs_roots(row.payload.external_refs):
                return False
            # Managed receive/send roots keep their VarAC transport identity.
            # The BBS view's source button also covers those managed files.
            if sources is not None and "bbs" in sources:
                sources = None
            criteria = replace(criteria, focus="all", excluded_types=frozenset())
        if not row_matches_workspace_scope(
            row,
            selected_sources=sources,
            selected_groups=self.selected_groups,
            configured_groups=self.configured_groups,
        ) or not row_matches_inbox_criteria(row, criteria):
            return False
        if not row_matches_map_context(row, self.map_context):
            return False
        if not row_matches_intel_filters(row, status_bucket=self.intel_status, topic=self.intel_topic):
            return False
        if check_content and not matches_content_filters(getattr(row.payload, 'inbox_content_evidence', None),
                                       self.conditions, self.keywords, self.keyword_mode):
            return False
        if not self.traffic_bucket:
            return True
        traffic_row = replace(row, summary=message_summary_from_row(row, now_ts=criteria.now_ts))
        return message_matches_traffic_bucket(traffic_row, self.traffic_context, self.traffic_bucket)

    def _in_bbs_roots(self, refs: Sequence[Mapping[str, object]]) -> bool:
        for ref in refs:
            kind = str(_get(ref, "external_kind") or "").strip().lower()
            path = str(_get(ref, "external_path") or "").strip()
            if "file" not in kind or not path:
                continue
            path = os.path.normcase(os.path.normpath(path))
            if any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in self.bbs_roots):
                return True
        return False


def normalize_content_term(value: object) -> str:
    return ' '.join(unicodedata.normalize('NFKC', str(value or '')).split()).casefold()


def matches_content_filters(evidence, conditions=(), keywords=(), mode='any') -> bool:
    """Cache-only predicate; missing preparation never invokes a decoder here."""
    if not conditions and not keywords:
        return True
    if evidence is None:
        return False
    reported = set(evidence.conditions) or {'unknown'}
    if conditions and reported.isdisjoint(conditions):
        return False
    if not keywords:
        return True
    pieces = tuple(normalize_content_term(p) for p in evidence.pieces)
    matched = (any(normalize_content_term(k) in p for p in pieces) for k in keywords)
    return all(matched) if mode == 'all' else any(matched)


def unread_focus_classifier(plan: InboxQueryFilter) -> Callable[[Mapping[str, object]], int]:
    """Classify unread rows into focus bits using only the request's age and groups."""

    badge_scope = InboxQueryFilter(
        criteria=InboxFilterCriteria(
            age_filter_seconds=plan.criteria.age_filter_seconds,
            now_ts=plan.criteria.now_ts,
        ),
        selected_groups=plan.selected_groups,
        configured_groups=plan.configured_groups,
        bbs_roots=plan.bbs_roots,
    )

    def classify(mapping: Mapping[str, object]) -> int:
        row = projected_filter_row(mapping, _get(mapping, "_external_refs") or ())
        if not row_is_unread_for_focus_count(row) or not badge_scope.matches_row(row):
            return 0
        mask = 0b11  # Both All and Unread badges include every unread row in scope.
        for index, focus in enumerate(INBOX_FOCUS_KEYS[2:], start=2):
            if focus == "bbs" and badge_scope.bbs_roots:
                matches = badge_scope._in_bbs_roots(row.payload.external_refs)
            else:
                matches = row_matches_inbox_focus(row, focus)
            if matches:
                mask |= 1 << index
        return mask

    return classify


def row_matches_map_context(row: MessageRowLike, context: Mapping[str, object]) -> bool:
    if not isinstance(context, Mapping) or not context:
        return True
    state_filter = str(context.get("state_filter") or "").strip().upper()
    grid_filter = str(context.get("grid_filter") or "").strip().upper()
    fema_region_filter = str(context.get("fema_region_filter") or "").strip().upper()
    if state_filter or fema_region_filter:
        row_state = _map_context_row_state(row)
        if state_filter and row_state != state_filter:
            return False
        if fema_region_filter and STATE_TO_FEMA_REGION.get(row_state, "") != fema_region_filter:
            return False
    if grid_filter:
        summary = getattr(row, "summary", None)
        if not isinstance(summary, MessageSummary):
            summary = message_summary_from_row(row)
        row_grid = str(summary.map_hint.grid or "").strip().upper()
        if row_grid:
            if not row_grid.startswith(grid_filter):
                return False
        elif grid_filter not in (row.search_text or row_search_text(row)).upper():
            return False
    if not context.get("concern_only"):
        return True
    payload = getattr(row, "payload", None)
    status_values = (
        getattr(row, "status", ""),
        getattr(payload, "status_label", ""),
        getattr(payload, "alert_color", ""),
        getattr(payload, "overall_status", ""),
    )
    status_text = " ".join(str(value or "").strip().lower() for value in status_values)
    if any(term in status_text for term in ("red", "yellow", "orange", "caution", "degraded", "warning", "watch")):
        return True
    if any(term in status_text for term in ("green", "normal", "functioning", "all clear")):
        return False
    haystack = (row.search_text or row_search_text(row)).lower()
    if any(term in haystack for term in (" red", " yellow", " orange", " caution", "degraded", "warning", "outage", "down")):
        return True
    return not any(term in haystack for term in (" green", "normal", "functioning", "all clear"))


def _map_context_row_state(row: MessageRowLike) -> str:
    payload = getattr(row, "payload", None)
    fields = ("state_code", "state", "reported_for_state")
    candidates = [getattr(payload, name, "") for name in fields]
    if isinstance(payload, Mapping):
        candidates.extend(payload.get(name, "") for name in fields)
    for value in candidates:
        text = str(value or "").strip().upper()
        if not text:
            continue
        token = re.split(r"[\s/|,]+", text)[0]
        if token in STATE_TO_FEMA_REGION:
            return token
        if token in US_STATE_ABBR_FROM_NAME:
            return US_STATE_ABBR_FROM_NAME[token]
    haystack = (row.search_text or row_search_text(row)).upper()
    for state in STATE_TO_FEMA_REGION:
        state_pattern = re.escape(state)
        if re.search(rf"\b(?:AREA|STATE/GRID|REPORTED FOR|LOCATION)\s*:\s*{state_pattern}\b", haystack):
            return state
        if re.search(rf"\b{state_pattern}\s*/\s*[A-R]{{2}}\d{{2}}", haystack):
            return state
    return ""
