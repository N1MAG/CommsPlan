from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Mapping, Sequence


@dataclass
class ProjectedMessagePayload:
    message_id: str
    canonical_key: str
    source_family: str
    source_label: str = ""
    source_ref: str = ""
    message_type: str = ""
    display_type: str = ""
    status: str = ""
    severity: str = ""
    read_state: str = ""
    from_call: str = ""
    to_call: str = ""
    group: str = ""
    report_group: str = ""
    target: str = ""
    scope: str = ""
    state_code: str = ""
    grid: str = ""
    event_ts: float = 0.0
    received_ts: float = 0.0
    event_utc: str = ""
    received_utc: str = ""
    subject: str = ""
    summary: str = ""
    body_preview: str = ""
    topics: tuple[str, ...] = ()
    entities: Mapping[str, object] = field(default_factory=dict)
    intelligence: Mapping[str, object] = field(default_factory=dict)
    provenance: Mapping[str, object] = field(default_factory=dict)
    external_refs: Sequence[Mapping[str, object]] = field(default_factory=tuple)
    flag_state: int = 0
    inbox_content_evidence: object = field(default=None, metadata={'searchable': False})
    display_summary: str = field(default="", metadata={'searchable': False})


def projected_payload_from_row(
    row: object,
    *,
    external_refs: Sequence[Mapping[str, object]] = (),
    for_content: bool = False,
) -> ProjectedMessagePayload:
    message_id = _text(_get(row, "message_id"))
    group = _text(_get(row, "group_name")).lstrip("@").upper()
    family = _text(_get(row, "source_family")).lower() or "message"
    entities = _json_mapping(_get(row, "entities_json"))
    intelligence = _json_mapping(_get(row, "intelligence_json"))
    # Optional worker-only read enrichment. Never reopen a source from a GUI
    # payload adapter; the same readonly query snapshot supplies retained text.
    native = _json_mapping(_get(row, "_inbox_native_entities")) if for_content else {}
    if native:
        entities = {**entities, **native}
    text = _get(row, "_inbox_source_text") if for_content else None
    if text:
        retained = intelligence.get("items_v1")
        intelligence = {**intelligence, "items_v1": {
            **(dict(retained) if isinstance(retained, Mapping) else {}), "text": str(text)}}
    provenance = {
        "source_id": _text(_get(row, "primary_source_id")),
        "app_instance_id": _text(_get(row, "app_instance_id")),
        "radio_id": _get(row, "radio_id"),
        "retention_class": _text(_get(row, "retention_class")),
        "projection_version": _get(row, "projection_version"),
    }
    return ProjectedMessagePayload(
        message_id=message_id,
        canonical_key=_text(_get(row, "canonical_key")),
        source_family=family,
        source_label=_text(_get(row, "source_label")),
        source_ref=_text(_get(row, "primary_source_id")),
        message_type=_text(_get(row, "message_type")),
        display_type=_text(_get(row, "display_type")),
        status=_text(_get(row, "status")),
        severity=_text(_get(row, "severity")),
        read_state=_text(_get(row, "read_state")),
        from_call=_text(_get(row, "from_call")).upper(),
        to_call=_text(_get(row, "to_call")).upper(),
        group=group,
        report_group=group,
        target=_text(_get(row, "to_call")).upper(),
        scope=_text(_get(row, "scope")),
        state_code=_text(_get(row, "state_code")).upper(),
        grid=_text(_get(row, "grid")).upper(),
        event_ts=_float(_get(row, "event_ts")),
        received_ts=_float(_get(row, "received_ts")),
        event_utc=_text(_get(row, "event_utc")),
        received_utc=_text(_get(row, "received_utc")),
        subject=_text(_get(row, "subject")),
        summary=_text(_get(row, "summary")),
        body_preview=_text(_get(row, "body_preview")),
        topics=tuple(str(item or "").strip() for item in _json_list(_get(row, "topics_json")) if str(item or "").strip()),
        entities=entities,
        intelligence=intelligence,
        provenance=provenance,
        external_refs=tuple(external_refs or ()),
        flag_state=1 if bool(_get(row, "operator_attention")) else 0,
        inbox_content_evidence=_get(row, "_inbox_content_evidence") or None,
        display_summary=_text(_get(row, "_inbox_display_summary")),
    )


def report_condition_metadata(metadata, entities, native, message_type, source_text=''):
    """Detached query-time evidence shared by selection, freeze and final review."""
    result = dict(_json_mapping(metadata))
    result['inbox_condition_entities'] = {**_json_mapping(entities), **_json_mapping(native)}
    result['inbox_condition_message_type'] = str(message_type or '')
    result['inbox_condition_source_text'] = str(source_text or '')
    return result


def _get(row: object, key: str) -> object:
    try:
        return row[key]  # type: ignore[index]
    except Exception:
        return getattr(row, key, "")


def _text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _json_mapping(value: object) -> Mapping[str, object]:
    try:
        decoded = json.loads(str(value or "{}"))
    except Exception:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _json_list(value: object) -> list[object]:
    try:
        decoded = json.loads(str(value or "[]"))
    except Exception:
        return []
    return list(decoded) if isinstance(decoded, list) else []
