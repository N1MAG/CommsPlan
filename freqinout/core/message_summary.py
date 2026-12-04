from __future__ import annotations

from freqinout.core.message_status import message_status_label

import datetime
from dataclasses import dataclass
from typing import Iterable, Mapping, Protocol, Sequence

from freqinout.core.message_file_scanner import FileRecord


DEFAULT_TRAFFIC_RETENTION_DAYS = 7


class MessageSummaryRowLike(Protocol):
    msg_type: str
    status: str
    from_call: str
    to_call: str
    rcv_ts: float
    rcv_display: str
    title: str
    origin: str
    payload: object
    search_text: str
    topics: tuple[str, ...]
    actionable: bool
    auth_state: str
    auth_detail: str
    auth_trusted: bool
    expect_decision: str
    expect_detail: str


@dataclass(frozen=True)
class MessageActionValidity:
    can_read: bool = True
    can_reply: bool = False
    can_map: bool = False
    can_open_native: bool = False
    can_pin: bool = True
    can_delete: bool = False
    disabled_reason: str = ""


@dataclass(frozen=True)
class MessageProvenance:
    source_family: str
    source_label: str
    source_ref: str = ""
    adapter_label: str = ""
    radio_short_name: str = ""
    freshness_label: str = ""
    trust_label: str = "Unknown"
    confidence_label: str = ""
    is_rf_only: bool = False
    is_local: bool = False
    is_relayed: bool = False
    is_imported: bool = False
    is_internet_backed: bool = False


@dataclass(frozen=True)
class MessageMapHint:
    state: str = ""
    grid: str = ""
    region: str = ""
    latitude: float | None = None
    longitude: float | None = None
    precision: str = ""
    unavailable_reason: str = ""


@dataclass(frozen=True)
class MessageSummary:
    source_family: str
    source_label: str
    stable_id: str
    received_ts: float
    event_ts: float
    from_call: str
    to_target: str
    group: str
    subject: str
    summary: str
    form_type: str
    status: str
    severity: str
    topics: tuple[str, ...] = ()
    search_text: str = ""
    provenance: MessageProvenance | None = None
    map_hint: MessageMapHint | None = None
    actions: MessageActionValidity = MessageActionValidity()
    source_metadata: Mapping[str, object] | None = None

    @property
    def visible_by_default(self) -> bool:
        if self.severity in {"urgent", "important", "watch"}:
            return True
        age_days = _age_days(self.event_ts or self.received_ts)
        return age_days is None or age_days <= DEFAULT_TRAFFIC_RETENTION_DAYS


def message_summary_from_row(
    row: MessageSummaryRowLike,
    *,
    radio_short_name: object = "",
    now_ts: float | None = None,
) -> MessageSummary:
    """Build the source-neutral inbox projection from an existing message row."""
    payload = getattr(row, "payload", None)
    source_family = _semantic_source_family(row, payload)
    local_ncs = is_local_ncs_report(payload, source_family=source_family, message_type=getattr(row, "msg_type", ""))
    metadata = local_ncs_metadata(payload) if local_ncs else {}
    source_label = message_source_label("local_ncs" if local_ncs else source_family)
    form_type = str(getattr(row, "msg_type", "") or "").strip()
    status = str(getattr(row, "status", "") or "").strip().upper()
    topics = tuple(str(t or "").strip() for t in getattr(row, "topics", ()) if str(t or "").strip())
    event_ts = _float(getattr(payload, "event_ts", 0.0)) if local_ncs else _event_ts(row, payload)
    received_ts = _float(getattr(row, "rcv_ts", 0.0))
    from_call = _clean_call(getattr(row, "from_call", ""))
    to_target = _clean_target(getattr(row, "to_call", ""))
    group = local_ncs_report_group(payload) if local_ncs else _group_from_payload_or_target(payload, to_target)
    subject = _subject_from_row(row, payload)
    summary = _summary_from_row(row, payload, subject)
    if local_ncs and not getattr(payload, "display_summary", ""):
        summary = _collapse(getattr(payload, "summary", "") or getattr(payload, "body_preview", "") or subject, limit=180)
    map_hint = _map_hint_from_payload(payload, local_ncs=local_ncs)
    actions = _actions_for_row(row, payload, map_hint, local_ncs=local_ncs)
    provenance = MessageProvenance(
        source_family=source_family,
        source_label=source_label,
        source_ref=_source_ref(row, payload),
        adapter_label=_adapter_label("local_ncs" if local_ncs else source_family, payload),
        radio_short_name=str(radio_short_name or _radio_short_name_from_payload(payload)).strip(),
        freshness_label=_freshness_label(event_ts or received_ts, now_ts=now_ts),
        trust_label=_trust_label(row, payload, source_family),
        confidence_label=str(metadata.get("confirmed_state") or "") if local_ncs else _confidence_label(payload),
        is_rf_only=source_family in {"js8", "spotter", "commstat", "flmsg", "flamp"},
        is_local=source_family in {"local_report"},
        is_relayed=bool(str(getattr(payload, "relay_via", "") or "").strip()),
        is_imported=source_family in {"spotter", "sitrep", "commstat"} and bool(_source_ref(row, payload)),
        is_internet_backed=False,
    )
    severity = (_local_ncs_severity(payload, metadata, status) if local_ncs else
                _severity(row, payload, status=status, actionable=bool(getattr(row, "actionable", False))))
    stable_id = str(getattr(payload, "message_id", "") or "") if local_ncs else ""
    return MessageSummary(
        source_family=source_family,
        source_label=source_label,
        stable_id=stable_id or _stable_id(row, payload, source_family),
        received_ts=received_ts,
        event_ts=event_ts if local_ncs else event_ts or received_ts,
        from_call=from_call,
        to_target=to_target,
        group=group,
        subject=subject,
        summary=summary,
        form_type=form_type,
        status=message_status_label(status),
        severity=severity,
        topics=topics,
        search_text=str(getattr(row, "search_text", "") or "").strip(),
        provenance=provenance,
        map_hint=map_hint,
        actions=actions,
        source_metadata=_source_metadata(payload),
    )


def message_summaries_from_rows(
    rows: Iterable[MessageSummaryRowLike],
    *,
    radio_short_name: object = "",
    now_ts: float | None = None,
) -> tuple[MessageSummary, ...]:
    return tuple(
        message_summary_from_row(row, radio_short_name=radio_short_name, now_ts=now_ts)
        for row in rows
    )


def default_visible_message_summaries(
    summaries: Iterable[MessageSummary],
) -> tuple[MessageSummary, ...]:
    """Return summaries that belong in default operational traffic views."""
    return tuple(summary for summary in summaries if summary.visible_by_default)


def message_summary_source_counts(
    summaries: Iterable[MessageSummary],
) -> Mapping[str, int]:
    counts: dict[str, int] = {}
    for summary in summaries:
        label = summary.source_label or message_source_label(summary.source_family)
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def filter_message_summaries(
    summaries: Sequence[MessageSummary],
    *,
    source_family: object = "",
    topic: object = "",
    callsign: object = "",
    group: object = "",
    state: object = "",
    grid: object = "",
    include_hidden: bool = False,
) -> tuple[MessageSummary, ...]:
    family = normalize_message_source_family(source_family) if str(source_family or "").strip() else ""
    topic_text = str(topic or "").strip().lower()
    call_text = _clean_call(callsign)
    group_text = _clean_target(group)
    state_text = str(state or "").strip().upper()
    grid_text = str(grid or "").strip().upper()
    out: list[MessageSummary] = []
    for summary in summaries:
        if not include_hidden and not summary.visible_by_default:
            continue
        if family == "local_ncs" and summary.source_label != "Local NCS":
            continue
        if family and family != "local_ncs" and normalize_message_source_family(summary.source_family) != family:
            continue
        if topic_text and topic_text not in {str(t or "").strip().lower() for t in summary.topics}:
            continue
        if call_text and call_text not in {summary.from_call, summary.to_target}:
            continue
        if group_text and group_text != summary.group:
            continue
        hint = summary.map_hint
        if state_text and (hint is None or hint.state != state_text):
            continue
        if grid_text and (hint is None or not hint.grid.startswith(grid_text)):
            continue
        out.append(summary)
    return tuple(out)


def normalize_message_source_family(value: object) -> str:
    text = str(value or "").strip().lower()
    aliases = {
        "js8call": "js8",
        "js8": "js8",
        "js8spotter": "spotter",
        "fiospotter": "spotter",
        "spotter": "spotter",
        "varac": "varac",
        "varac_bbs": "bbs",
        "bbs_archive": "bbs",
        "bbs": "bbs",
        "flmsg": "flmsg",
        "flamp": "flamp",
        "fastlight": "flmsg",
        # SitRep is a retained storage/projection family.  In the unified
        # Inbox its operator-facing source is Spotter; CommStat rows are
        # identified separately from their display type before this fallback.
        "sitrep": "spotter",
        "commstat": "commstat",
        "commstat_rf": "commstat",
        "mesh": "mesh",
        "meshcore": "mesh",
        "meshtastic": "mesh",
        "mesh_client": "mesh",
        "local_mesh": "mesh",
        "local": "local_report",
        "local_report": "local_report",
        "local ncs": "local_ncs",
    }
    return aliases.get(text, text or "message")


def message_source_label(source_family: object) -> str:
    family = normalize_message_source_family(source_family)
    return {
        "js8": "JS8Call",
        "spotter": "Spotter",
        "varac": "VarAC",
        "bbs": "BBS",
        "flmsg": "FLMsg",
        "flamp": "FLAmp",
        "commstat": "CommStat",
        "mesh": "Mesh",
        "local_report": "Local Report",
        "local_ncs": "Local NCS",
    }.get(family, str(source_family or "Message").strip() or "Message")


def _semantic_source_family(row: object, payload: object) -> str:
    """Separate CommStat from the legacy mixed sitrep projection family."""

    family = normalize_message_source_family(getattr(row, "origin", "") or getattr(payload, "source_family", ""))
    if family == "local_report":
        return family
    for value in (
        getattr(payload, "display_type", "") if payload is not None else "",
        getattr(payload, "source_family_label", "") if payload is not None else "",
        getattr(payload, "message_type", "") if payload is not None else "",
        getattr(row, "display_type", ""),
    ):
        if "commstat" in str(value or "").strip().casefold():
            return "commstat"
    return family


def local_ncs_metadata(payload: object) -> Mapping[str, object]:
    entities = getattr(payload, "entities", None)
    local = entities.get("local_ncs") if isinstance(entities, Mapping) else None
    return local if isinstance(local, Mapping) else {}


def is_local_ncs_report(payload: object, *, source_family: object = "", message_type: object = "") -> bool:
    family = normalize_message_source_family(getattr(payload, "source_family", "") or source_family)
    if family != "local_report":
        return False
    kind = str(getattr(payload, "message_type", "") or message_type).strip().upper()
    return kind == "LOCAL_NCS_REPORT" or str(local_ncs_metadata(payload).get("source_app") or "").strip().casefold() == "local ncs"


def local_ncs_report_group(payload: object) -> str:
    return _clean_target(getattr(payload, "report_group", "")) or _clean_target(getattr(payload, "group", ""))


def local_ncs_reported_condition(metadata: Mapping[str, object]) -> str:
    value = str(metadata.get("reported_condition") or "").strip().lower()
    return value if value in {"red", "yellow", "green"} else ""


def local_ncs_effective_priority(metadata: Mapping[str, object]) -> str:
    captured = str(metadata.get("priority") or "").strip().upper()
    if captured in {"PRIORITY", "EMERGENCY"} or local_ncs_reported_condition(metadata) in {"red", "yellow"}:
        return "priority"
    return "routine"


def _local_ncs_severity(payload: object, metadata: Mapping[str, object], status: str) -> str:
    if (_int(getattr(payload, "flag_state", 0)) == 1
            or local_ncs_reported_condition(metadata) == "red"
            or str(metadata.get("priority") or "").strip().upper() == "EMERGENCY"):
        return "urgent"
    if local_ncs_effective_priority(metadata) == "priority":
        return "important"
    return "watch" if status in {"NEW", "UNREAD"} else "routine"


def _actions_for_row(row: MessageSummaryRowLike, payload: object, map_hint: MessageMapHint, *, local_ncs: bool = False) -> MessageActionValidity:
    family = normalize_message_source_family(getattr(row, "origin", ""))
    can_open_native = local_ncs or isinstance(payload, FileRecord) or family in {"varac", "js8", "spotter"}
    can_reply = not local_ncs and family in {"js8", "spotter", "varac", "commstat", "local_report"}
    can_delete = family in {"js8", "spotter", "varac", "bbs", "flmsg", "flamp", "commstat", "sitrep"}
    can_map = not bool(map_hint.unavailable_reason)
    disabled = ""
    if not can_map:
        disabled = map_hint.unavailable_reason
    return MessageActionValidity(
        can_read=True,
        can_reply=can_reply,
        can_map=can_map,
        can_open_native=can_open_native,
        can_pin=True,
        can_delete=can_delete,
        disabled_reason=disabled,
    )


def _map_hint_from_payload(payload: object, *, local_ncs: bool = False) -> MessageMapHint:
    state = str(local_ncs_metadata(payload).get("affected_state") or "").strip().upper() if local_ncs else _state_from_payload(payload)
    grid = "" if local_ncs else _grid_from_payload(payload)
    if state or grid:
        precision = "grid" if grid else "state"
        return MessageMapHint(state=state, grid=grid, precision=precision)
    return MessageMapHint(unavailable_reason="No known state, grid, or coordinates.")


def _severity(row: MessageSummaryRowLike, payload: object, *, status: str, actionable: bool) -> str:
    alert = str(getattr(payload, "alert_color", "") or "").strip().lower()
    overall = str(getattr(payload, "overall_status", "") or "").strip().lower()
    flag_state = _int(getattr(payload, "flag_state", 0))
    if flag_state == 1 or alert == "red" or overall == "red" or status == "ALERT":
        return "urgent"
    if actionable or alert == "yellow" or overall == "yellow":
        return "important"
    if status in {"NEW", "UNREAD"}:
        return "watch"
    return "routine"


def _trust_label(row: MessageSummaryRowLike, payload: object, source_family: str) -> str:
    auth = str(getattr(row, "auth_state", "") or "").strip().lower()
    if auth == "valid" or bool(getattr(row, "auth_trusted", False)):
        return "Trusted"
    if auth in {"invalid", "error"}:
        return "Untrusted"
    if str(getattr(row, "expect_decision", "") or "").strip():
        return "Expected"
    if source_family in {"js8", "spotter", "commstat", "flmsg", "flamp"}:
        return "RF"
    if source_family == "varac":
        return "Local VarAC"
    if source_family == "bbs":
        return "BBS"
    return "Unknown"


def _confidence_label(payload: object) -> str:
    for attr in ("geo_confidence", "state_confidence"):
        value = str(getattr(payload, attr, "") or "").strip()
        if value:
            return value
    return ""


def _event_ts(row: MessageSummaryRowLike, payload: object) -> float:
    for attr in ("event_ts", "report_ts", "utc_ts", "ts"):
        value = _float(getattr(payload, attr, 0.0))
        if value > 0:
            return value
    value = _float(getattr(row, "report_ts", 0.0))
    if value > 0:
        return value
    value = _float(getattr(row, "rcv_ts", 0.0))
    return value


def _source_ref(row: MessageSummaryRowLike, payload: object) -> str:
    if is_local_ncs_report(payload, source_family=getattr(row, "origin", "")):
        return str(getattr(payload, "canonical_key", "") or getattr(payload, "source_ref", "") or "").strip()
    for attr in ("source_key", "report_key", "artifact_key", "guid", "source_path"):
        value = str(getattr(payload, attr, "") or "").strip()
        if value:
            return value
    if isinstance(payload, FileRecord):
        return str(payload.path)
    return str(getattr(row, "origin", "") or "").strip()


def _stable_id(row: MessageSummaryRowLike, payload: object, source_family: str) -> str:
    for attr in ("source_id", "msg_id", "spotter_id", "event_id", "artifact_id", "report_key", "artifact_key", "guid"):
        value = str(getattr(payload, attr, "") or "").strip()
        if value and value != "0":
            return f"{source_family}:{_source_ref(row, payload)}:{value}"
    if isinstance(payload, FileRecord):
        return f"{source_family}:{payload.path}:{float(payload.mtime or 0.0)}:{int(payload.size or 0)}"
    return f"{source_family}:{_source_ref(row, payload)}:{_float(getattr(row, 'rcv_ts', 0.0))}"


def _adapter_label(source_family: str, payload: object) -> str:
    js8_instance = str(getattr(payload, "js8_instance_id", "") or "").strip()
    if js8_instance:
        return js8_instance
    source = str(getattr(payload, "source", "") or "").strip()
    if source:
        return source
    return message_source_label(source_family)


def _source_metadata(payload: object) -> Mapping[str, object]:
    keys = (
        "source_key",
        "source_radio_id",
        "js8_instance_id",
        "source_path",
        "relay_via",
        "transport_label",
        "reach_label",
        "source_family_label",
        "source_count",
    )
    out = {key: getattr(payload, key) for key in keys if hasattr(payload, key)}
    intelligence = getattr(payload, 'intelligence', None)
    if isinstance(intelligence, Mapping):
        out['intelligence'] = intelligence
    if is_local_ncs_report(payload):
        out['local_ncs'] = local_ncs_metadata(payload)
    if isinstance(payload, FileRecord):
        out.update({"path": str(payload.path), "mtime": payload.mtime, "size": payload.size})
    return out


def _subject_from_row(row: MessageSummaryRowLike, payload: object) -> str:
    for attr in ("subject", "title", "subtype_label"):
        value = str(getattr(payload, attr, "") or "").strip()
        if value:
            return _collapse(value)
    return _collapse(getattr(row, "title", ""))


def _summary_from_row(row: MessageSummaryRowLike, payload: object, subject: str) -> str:
    display = str(getattr(payload, "display_summary", "") or "").strip()
    if display:
        return display
    for attr in ("body_text", "remarks_text", "body", "decoded_text", "raw_text", "brevity_summary"):
        value = str(getattr(payload, attr, "") or "").strip()
        if value:
            return _collapse(value, limit=180)
    return _collapse(subject or getattr(row, "title", ""), limit=180)


def _group_from_payload_or_target(payload: object, target: str) -> str:
    for attr in ("report_group", "group", "operating_group"):
        value = _clean_target(getattr(payload, attr, ""))
        if value:
            return value
    return target if target and not _looks_like_callsign(target) else ""


def _state_from_payload(payload: object) -> str:
    for attr in ("state_code", "state"):
        value = str(getattr(payload, attr, "") or "").strip().upper()
        if value:
            return value
    intelligence = getattr(payload, "intelligence", None)
    value = str(getattr(intelligence, "state", "") or "").strip().upper()
    return value


def _grid_from_payload(payload: object) -> str:
    value = str(getattr(payload, "grid", "") or "").strip().upper()
    return value


def _radio_short_name_from_payload(payload: object) -> str:
    return str(getattr(payload, "source_radio_id", "") or "").strip()


def _freshness_label(ts: float, *, now_ts: float | None = None) -> str:
    age_days = _age_days(ts, now_ts=now_ts)
    if age_days is None:
        return ""
    if age_days < 1 / 24:
        return "fresh"
    if age_days <= 1:
        return "today"
    if age_days <= DEFAULT_TRAFFIC_RETENTION_DAYS:
        return f"{int(age_days)}d"
    return "older than 7d"


def _age_days(ts: float, *, now_ts: float | None = None) -> float | None:
    value = _float(ts)
    if value <= 0:
        return None
    if now_ts is None:
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    return max(0.0, (float(now_ts) - value) / 86400.0)


def _collapse(value: object, *, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[: max(0, limit - 3)].rstrip() + "..."
    return text


def _clean_call(value: object) -> str:
    return str(value or "").strip().upper()


def _clean_target(value: object) -> str:
    text = str(value or "").strip().upper()
    while text.startswith("@"):
        text = text[1:].strip()
    return text.rstrip(">").strip()


def _looks_like_callsign(value: object) -> bool:
    text = str(value or "").strip().upper()
    if not text:
        return False
    import re

    return bool(re.fullmatch(r"[A-Z]{1,2}\d[A-Z0-9]{1,5}(?:/[A-Z0-9]{1,4})?", text))


def _float(value: object) -> float:
    try:
        return float(value or 0.0)
    except Exception:
        return 0.0


def _int(value: object) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0
