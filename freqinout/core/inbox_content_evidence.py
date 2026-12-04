"""Condition evidence and searchable content from a retained Inbox message."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

from freqinout.core.commstat_brevity import CODE_RE
from freqinout.core.commstat_sitrep import COMMSTAT_STATUS_FIELD_KEYS, COMMSTAT_STATUS_FIELD_LABELS, normalize_commstat_text
from freqinout.core.gpg_tools import extract_clearsigned_text
from freqinout.core.js8_message_policy import directed_js8_payload
from freqinout.core.js8_spotter_decode import FIELD_LABELS
from freqinout.core.message_projection_payload import ProjectedMessagePayload
from freqinout.core.message_semantics import commstat_status_receipt
from freqinout.core.message_summary import is_local_ncs_report, local_ncs_metadata, local_ncs_reported_condition
from freqinout.core.operator_report_text import report_text
from freqinout.core.reported_condition import ADVERSE_REPORT_PRIORITIES, declared_report_priority, most_serious_condition


@dataclass(frozen=True)
class InboxContentEvidence:
    conditions: tuple[str, ...] = ()
    pieces: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    reported_condition: str = "unknown"
    declared_priority: str = ""


_COLORS = {
    "1": "green", "g": "green", "green": "green",
    "2": "yellow", "y": "yellow", "yellow": "yellow",
    "3": "red", "r": "red", "red": "red",
}
_DIMENSIONS = dict(zip(("overall_status", *COMMSTAT_STATUS_FIELD_KEYS[1:]), COMMSTAT_STATUS_FIELD_LABELS))
_COMMSTAT_DIMENSION_LABELS = {label.casefold(): label for label in _DIMENSIONS.values()}
_COMMSTAT_REPORTS = frozenset({"COMMSTAT_12", "COMMSTAT_FWD"})
_FORMS = re.compile(r"^(?:F!|MCF)([0-9]{3}[A-Z]?|BDN)(?=\s|$)", re.IGNORECASE)
_BRACKET = re.compile(r"\b([A-Z0-9]{2})\[(.*?)\]", re.DOTALL | re.IGNORECASE)
_DATECODE = re.compile(r"(?:^|\s)#[A-Z0-9]{4}\s*$", re.IGNORECASE)
_WIRE_REPORT = re.compile(r"\{(?:&|F)%3?\}", re.IGNORECASE)
_COMMSTAT_PREFIX = re.compile(
    r"(?:[A-Z0-9/._-]*\d[A-Z0-9/._-]*:[ \t]+(?:@[A-Z0-9/._-]+|[A-Z0-9/._-]+(?:[ \t]+[A-Z0-9/._-]+)*)"
    r"|@[A-Z0-9/._-]+)?[ \t]*", re.IGNORECASE,
)
_QUOTE_BOUNDARY = re.compile(r"(?im)^[ \t]*(?:>|-{3,}[ \t]*original message\b)|\|[ \t]*-{5,}[ \t]*\|\|")
_FORM_ROUTE = re.compile(r"^@[A-Z0-9_/-]+\s+(?=F!|MCF)", re.IGNORECASE)
_ROUTE = re.compile(
    r"^(?:[A-Z0-9/]{3,12}:\s*)?(?:@[A-Z0-9_/-]+|[A-Z0-9/]{3,12})\s*(?:>\s*)?\s+MSG\b\s*",
    re.IGNORECASE,
)
_AUTHOR_TRAILER = re.compile(r"\s*\*DE\*\s+[A-Z0-9/]{3,12}\s*$", re.IGNORECASE)
_FLMSG_FIELD = re.compile(r"(?im)^:([a-z][a-z0-9_]*):(?:\d+(?:[ \t]+|(?=\n|$)))?")
_CUSTOM_FIELD = re.compile(r"(?im)^L\d{1,3}[A-Z]?,")
_FUSED_LABELS = frozenset((*_DIMENSIONS.values(), "Comms", "Brevity"))
_COMMSTAT_CARRIERS = frozenset({"commstat", "js8", "sitrep"})
_SPOTTER_PROMPT_EXCLUSIONS = frozenset({"TO", "FR", "DA", "OP"})
_RENDERED_EXCLUSIONS = frozenset(FIELD_LABELS.get(key, key).casefold() for key in _SPOTTER_PROMPT_EXCLUSIONS)
# Ordered, on-wire values for the supported native forms. Scope and precedence
# have selected meanings but do not contribute to the condition dimension.
_SPOTTER_SYSTEMS = (
    "Phone landline", "Cell phone", "Local broadcast", "Internet", "Public water",
    "Commercial power", "Natural gas", "NOAA Weather Radio",
)
_STANDARD_OPTIONS = ("Yes, fully functional", "Partially functional", "No", "Unknown")
_CELL_OPTIONS = (
    "Yes, calls and texts fully functional", "Partially functional, calls only",
    "Partially functional, texts only", "No", "Unknown",
)
_F304_POWER_OPTIONS = (
    "Yes, fully functional", "Partially functional, commercial only",
    "Partially functional, commercial and backup available", "Partially functional, backup only",
    "No", "Unknown",
)
_F304_GAS_OPTIONS = (
    "Yes, fully functional", "Partially functional, municipal natural gas",
    "Partially functional, individual propane", "No", "Unknown",
)
_SYSTEM_OPTIONS = (_STANDARD_OPTIONS, _CELL_OPTIONS, *(_STANDARD_OPTIONS,) * 6)
_SYSTEM_COLORS = ("123", "1223", *("123",) * 6)
_SPOTTER_FORMS = {
    "103": (
        ("YN", ("Yes", "No")),
        ("15", ("All operations normal", "Situation report available")),
        ("123456789A", (
            "Sunny", "Partly Cloudy", "Cloudy", "Light Rain", "Moderate Rain",
            "Heavy Rain", "Snow", "Sleet or Ice", "Thunderstorms", "Severe weather expected",
        )),
        ("1234567", (
            "Below 0F", "0F - 32F", "32F - 55F", "55F - 75F", "75F - 85F", "86F - 95F",
            "Above 95F",
        )),
    ),
    "104": (
        ("123", (
            "All operations normal, nothing significant to report (NSTR) - Green",
            "Under control, but degraded current or anticipated situation - Yellow",
            "Significant current problems - Red",
        )),
        ("0E", ("Nothing significant to report at this time", "Situation report currently active")),
        ("0E", ("Nothing significant to report at this time", "Awareness/Alert Report currently active")),
    ),
    "301": (
        ("1234", (
            "Reporting conditions for self in QTH location", "Reporting conditions in immediate area",
            "Reporting conditions in town/city", "Reporting conditions in region",
        )),
        *((str_index, options) for str_index, options in zip(("1234", "12345", *("1234",) * 6), _SYSTEM_OPTIONS)),
    ),
    "304": tuple(
        zip(("1234", "12345", "1234", "1234", "1234", "123456", "12345", "1234"),
            (*_SYSTEM_OPTIONS[:5], _F304_POWER_OPTIONS, _F304_GAS_OPTIONS, _STANDARD_OPTIONS))
    ),
    "701B": (
        ("1234", ("Routine", "Priority", "Immediate", "Flash")),
        ("1234567890", (
            "Severe Weather", "Flooding", "Wildfire", "Infrastructure Failure", "Power Outage",
            "Communications Outage", "Civil Unrest", "Medical / Public Health",
            "Supply Chain Disruption/Fuel Shortage", "Other",
        )),
        ("123", ("Green / Stable", "Yellow / Limited Disruption", "Red / Major Disruption")),
        ("123", ("Base / Home", "Mobile", "Portable / Field")),
        ("123", ("Present", "Outage / Lost", "Unstable / Sporadic")),
        ("123", ("Normal", "Limited / Unreliable", "Down / Out")),
        ("123", ("Clear", "Restricted", "Blocked")),
        ("123", ("Adequate", "Limited", "Critical")),
    ),
    "701C": (
        ("123", (
            "Operations steady, no significant issues or noteworthy activity - Green",
            "Operations stable, but current or anticipated conditions may impact normal activity - Yellow",
            "Major operational issues or adverse conditions affecting normal activity - Red",
        )),
        ("012", (
            "No significant issues or noteworthy activity", "Detailed Sitrep / Intel to report",
            "Status report currently active",
        )),
        ("012", (
            "No additional information to report at this time",
            "Will send more detailed information via FLMSG SITREP/STATREP/GENERAL",
            "Additional Information available on BBS",
        )),
    ),
}
_SPOTTER_CONDITIONS = {
    "103": {1: ("Current status", "1")},
    "104": {0: ("Current status", "123")},
    "301": dict(enumerate(zip(_SPOTTER_SYSTEMS, _SYSTEM_COLORS), start=1)),
    "304": dict(enumerate(zip(
        (*_SPOTTER_SYSTEMS[:5], "Commercial or backup power", "Natural gas or propane", "NOAA Weather Radio"),
        (*_SYSTEM_COLORS[:5], "12223", "1223", "123"),
    ))),
    "701B": {
        2: ("Local status", "123"), 4: ("Grid power", "132"),
        5: ("Communications/Internet", "123"), 6: ("Mobility/Transport", "123"),
        7: ("Resources/Supplies", "123"),
    },
    "701C": {0: ("Current operational status", "123")},
}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(text for element in value if (text := _text(element)))
    return ()


def _unique(values) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


def _retained_text(intelligence: Mapping, fallback: str) -> str:
    retained = _mapping(intelligence.get("items_v1"))
    text = retained.get("text")
    if _text(text):
        return text
    items = retained.get("items")
    if isinstance(items, (list, tuple)) and len(items) == 1:
        item = _mapping(items[0])
        text = item.get("text")
        if not item.get("display_preview") and _text(text):
            return text
    return fallback


def _transport_body(value: str) -> str:
    value = value.rstrip(" ♦♢").rstrip()
    return _AUTHOR_TRAILER.sub("", _ROUTE.sub("", value)).strip()


def _structured_authored_text(text: str) -> str:
    if not (_QUOTE_BOUNDARY.search(text) or text.startswith("-----BEGIN PGP SIGNED MESSAGE-----")):
        return text
    parsed = report_text(text, counted_header_newline=True)
    if any("ambiguous" in reason or "after the signature" in reason for reason in parsed["limitations"]):
        return ""
    authored = parsed["authored_text"]
    return "" if _QUOTE_BOUNDARY.search(authored) else authored


def commstat_wire_fields(text: str) -> tuple[str, str] | None:
    """Read the status and authored remarks without loading brevity catalogs."""
    text = normalize_commstat_text(_transport_body(_structured_authored_text(text)))
    if "\n" in text or "\r" in text or not text.endswith(("{F%}", "{&%}")):
        return None
    prefix, separator, packet = text[:-4].partition(",")
    if not separator or not _COMMSTAT_PREFIX.fullmatch(prefix):
        return None
    fields = packet.split(",", 4)
    if len(fields) < 4:
        return None
    status = fields[3].strip()
    if status != "+" and not re.fullmatch(r"[0-9]{12}", status):
        return None
    remarks = fields[4].strip().rstrip(",").strip() if len(fields) > 4 else ""
    return status, remarks


def _spotter_parts(text: str, form: str, *, wire_only: bool = False) -> tuple[str, str, tuple[str, ...]]:
    text = _transport_body(text)
    if not _FORMS.match(text):
        text = _FORM_ROUTE.sub("", directed_js8_payload(text))
    match = _FORMS.match(text)
    if not match:
        return "", "", ()
    parsed = match[1].upper()
    if form and form != parsed:
        return "", "", ()
    head, newline, rest = text.partition("\n")
    # The old projector stores the decoder's rendered header and field lines.
    # A rendered form can only acquire a response from its own response line,
    # never a line inside the separate Unparsed Text section.
    second_line = rest.split("\n", 1)[0]
    rendered = newline and (
        second_line.startswith(("Response Code:", "Spotter Token:"))
        or (head.strip() == match[0] and ("\n\n" in text or second_line == ""))
    )
    if rendered:
        if wire_only:
            return "", "", ()
        attributes, _, comments = rest.partition("\nUnparsed Text:")
        fields: list[str] = []
        responses: list[str] = []
        for line in attributes.splitlines():
            key, separator, raw = line.partition(":")
            if not separator or not raw.strip():
                continue
            key = key.casefold()
            if key == "response code":
                responses.append(raw.strip().upper())
            elif key not in _RENDERED_EXCLUSIONS and key != "spotter token":
                fields.append(raw.strip())
        response = responses[0] if len(set(responses)) == 1 else ""
        return parsed, response, _unique((*fields, comments.strip()))

    body = _DATECODE.sub("", text[match.end():]).strip()
    tokens = body.split(maxsplit=1)
    token = tokens[0] if tokens else ""
    tail = tokens[1] if len(tokens) > 1 else ""
    # Form responses are compact alphanumerics. For known response forms an
    # invalid compact token is kept out of the content's selected meanings.
    has_response = bool(token and re.fullmatch(r"[0-9A-Z]+", token, re.I)
                        and (any(ch.isdigit() for ch in token) or parsed in _SPOTTER_FORMS))
    response = token.upper() if has_response else ""
    remainder = tail if has_response else body
    parts = _BRACKET.split(remainder)
    fields = (value.strip() for key, value in zip(parts[1::3], parts[2::3])
              if key.upper() not in _SPOTTER_PROMPT_EXCLUSIONS)
    comments = (value.strip() for value in parts[::3])
    return parsed, response, _unique((*fields, *comments))


def spotter_response_is_valid(form: str, response: str) -> bool:
    """Validate every supplied choice against the supported wire form."""
    form = form.strip().upper().removeprefix("F!").removeprefix("MCF")
    options = _SPOTTER_FORMS.get(form, ())
    return bool(response) and len(response) <= len(options) and all(
        code in allowed for code, (allowed, _) in zip(response.upper(), options)
    )


def spotter_wire_response(text: str, declared_form: str = "") -> tuple[str, str]:
    """Return a supported authored wire form and its validated choices."""
    declared_form = declared_form.strip().upper().removeprefix("F!").removeprefix("MCF")
    form, response, _ = _spotter_parts(_structured_authored_text(text), declared_form, wire_only=True)
    return (form, response) if spotter_response_is_valid(form, response) else ("", "")


def _spotter_values(form: str, response: str) -> tuple[tuple[str, ...], dict[str, str]]:
    if not spotter_response_is_valid(form, response):
        return (), {}
    options = _SPOTTER_FORMS[form]
    values = []
    reports = {}
    for index, code in enumerate(response):
        allowed, choices = options[index]
        position = allowed.index(code)
        values.append(choices[position])
        field, colors = _SPOTTER_CONDITIONS.get(form, {}).get(index, ("", ""))
        if position < len(colors):
            reports[field] = _COLORS[colors[position]]
            values.append(f"{field} {choices[position]}")
    return tuple(values), reports


def _reported_dims(payload: Mapping) -> dict[str, set[str]]:
    reports: dict[str, set[str]] = {}
    status = _text(payload.get("status"))
    if status == "+":
        status = "1" * len(_DIMENSIONS)
    packed = dict(zip(_DIMENSIONS, status)) if re.fullmatch(r"[0-9RGYUN]{12}", status, re.I) else {}
    for key, label in _DIMENSIONS.items():
        values = (packed.get(key), payload.get(key), payload.get("overall") if key == "overall_status" else "")
        colors = {_COLORS[s] for value in values if (s := str(value or "").strip().casefold()) in _COLORS}
        if colors:
            reports[label] = colors
    return reports


def _decoded_commstat_dims(text: str) -> dict[str, set[str]]:
    """Read the condition block at the start of a typed, decoded report."""
    reports: dict[str, set[str]] = {}
    lines = [line.strip() for line in re.split(r"[\r\n|]+", text) if line.strip()]
    if lines and lines[0].casefold() == "commstat status report":
        lines = lines[1:]
    for line in lines:
        key, separator, value = line.partition(":")
        if not separator:
            break
        key = key.strip().casefold()
        if not reports and key in {"grid", "scope", "report id"}:
            continue
        label = _COMMSTAT_DIMENSION_LABELS.get(key)
        value = value.strip().casefold()
        if not label:
            break
        if value in _COLORS:
            reports.setdefault(label, set()).add(_COLORS[value])
        elif value not in {"4", "5", "unknown", "not reported"}:
            break
    return reports


def _merge_reports(into: dict[str, set[str]], reports: Mapping[str, set[str]]) -> None:
    for field, values in reports.items():
        into.setdefault(field, set()).update(values)


def _brevity(records: object) -> tuple[tuple[str, ...], dict[str, set[str]]]:
    if not isinstance(records, (tuple, list)):
        return (), {}
    pieces = []
    reports: dict[str, set[str]] = {}
    for record in map(_mapping, records):
        if record.get("status") not in {"decoded", "partial"}:
            continue
        fields = record.get("fields")
        if not isinstance(fields, (tuple, list)):
            continue
        for field in map(_mapping, fields):
            if field.get("known") is not True or not (value := _text(field.get("value"))):
                continue
            pieces.append(value)
            if field.get("role") == "station" and field.get("key") == "station":
                color = value.casefold()
                if color in {"green", "yellow", "red"}:
                    label = _text(field.get("label")) or "Station status"
                    code = _text(record.get("code"))
                    reports.setdefault(f"Brevity {code} {label}".strip(), set()).add(color)
    return _unique(pieces), reports


def _remarks_without_codes(text: str) -> str:
    return CODE_RE.sub(" ", text).strip()


def _commstat_keyword_body(body: str, records: object) -> str:
    if isinstance(records, (tuple, list)):
        for record in map(_mapping, records):
            summary = _text(record.get("summary"))
            if summary:
                body = re.sub(rf"(?m)^\s*{re.escape(summary)}\s*$", "", body)
    return _remarks_without_codes(_transport_body(body))


def _fused_remarks(body: str) -> str:
    # The old fused projection emits generated condition fields ahead of the
    # original Remarks value. Everything after that marker is the same field.
    first = body.split(": ", 1)[0]
    if first not in _FUSED_LABELS:
        return body
    _, separator, remarks = body.partition(" | Remarks: ")
    return remarks if separator else ""


def _flmsg_pieces(body: str) -> tuple[str, ...]:
    tags = list(_FLMSG_FIELD.finditer(body))
    pieces = []
    for index, tag in enumerate(tags):
        key = tag[1].casefold()
        if key.startswith("hdr_"):
            continue
        end = tags[index + 1].start() if index + 1 < len(tags) else len(body)
        value = body[tag.end():end].strip()
        fields = list(_CUSTOM_FIELD.finditer(value))
        if fields:
            for offset, field in enumerate(fields):
                boundary = fields[offset + 1].start() if offset + 1 < len(fields) else len(value)
                pieces.append(value[field.end():boundary].strip().replace("\\n", "\n"))
        elif value:
            pieces.append(value.replace("\\n", "\n"))
    return _unique(pieces)


def content_evidence(payload: ProjectedMessagePayload) -> InboxContentEvidence:
    """Decode an indexed row without consulting any live sources or settings."""
    entities = _mapping(payload.entities)
    intelligence = _mapping(payload.intelligence)
    fallback = payload.body_preview if isinstance(payload.body_preview, str) else ""
    retained_source = _retained_text(intelligence, fallback)
    retained = retained_source.strip()
    if is_local_ncs_report(payload):
        subject = _text(entities.get("inbox_authored_subject", payload.subject))
        body = retained
        if subject and (body == subject or body.startswith((subject + "\n", subject + "\r\n"))):
            body = body[len(subject):].strip()
        color = local_ncs_reported_condition(local_ncs_metadata(payload))
        return InboxContentEvidence(
            conditions=(color,) if color else (),
            pieces=_unique((subject, body)),
            evidence=(f"Reported condition: {color.title()}",) if color else (),
            reported_condition=color or "unknown",
        )
    body = retained
    if body.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
        body = _text(extract_clearsigned_text(body))
    family = _text(payload.source_family).lower()
    message_type = _text(payload.message_type).upper()
    mesh = _mapping(intelligence.get("mesh_structured"))
    candidate_body = retained
    if mesh.get("recognized") and mesh.get("wrapper_present"):
        body = body.removeprefix("JS8MESH:").lstrip()
        candidate_body = candidate_body.removeprefix("JS8MESH:").lstrip()
    subtype = _text(entities.get("commstat_subtype") or entities.get("subtype") or mesh.get("form_code")).upper()
    if not subtype:
        subtype = message_type.removeprefix("COMMSTAT/")
    artifact_kind = _text(entities.get("artifact_kind")).upper()
    commstat = family == "commstat" or _text(payload.display_type).casefold() == "commstat"
    subject = _text(entities.get("inbox_authored_subject"))
    retained_pieces = _strings(entities.get("inbox_keyword_values"))
    pieces = [subject]
    reports: dict[str, set[str]] = {}

    if entities.get("report_text_eligible") is False:
        return InboxContentEvidence(pieces=_unique(pieces))
    if subtype == "STATUS_RECEIPT" or (family in _COMMSTAT_CARRIERS and commstat_status_receipt(body)):
        return InboxContentEvidence(pieces=_unique(pieces))

    report_carrier = commstat or family in _COMMSTAT_CARRIERS or mesh.get("format") == "commstat"
    spotter_raw = _text(entities.get("spotter_raw_evidence"))
    commstat_texts = (_text(entities.get("commstat_decoded_evidence")),
                     _text(entities.get("commstat_raw_evidence")), candidate_body)
    body_is_wire = False
    for candidate in _unique(commstat_texts):
        if not report_carrier or not _WIRE_REPORT.search(candidate):
            continue
        parsed = commstat_wire_fields(candidate)
        if parsed is not None:
            status, remarks = parsed
            commstat = True
            body_is_wire |= candidate == candidate_body
            _merge_reports(reports, _reported_dims({"status": status}))
            pieces.append(_remarks_without_codes(remarks))
    dim_payload = _mapping(entities.get("commstat_status_payload"))
    if (subtype in _COMMSTAT_REPORTS and report_carrier
            or commstat and artifact_kind == "STATREP" and not subtype.startswith("SPOTTER_")):
        _merge_reports(reports, _reported_dims(dim_payload))
        _merge_reports(reports, _reported_dims(entities))
        if not body_is_wire:
            _merge_reports(reports, _decoded_commstat_dims(_structured_authored_text(candidate_body)))
    commstat_fields = frozenset(reports)
    if commstat and artifact_kind == "ALERT":
        color = _text(entities.get("commstat_alert_color")).casefold()
        if color in {"red", "yellow", "green"}:
            reports["Reported alert color"] = {color}

    known_form = _FORMS.match(message_type)
    if known_form:
        form = known_form[1].upper()
    elif subtype.startswith("SPOTTER_"):
        form = subtype.removeprefix("SPOTTER_")
    else:
        form = ""
    spotter_texts = _unique((spotter_raw, *commstat_texts))
    parsed_spotter = False
    incomplete_spotter_aggregate = False
    if (form or family in {"spotter", "js8"}
            or mesh.get("format") in {"spotter", "mcform701c"}
            or any(spotter_wire_response(candidate)[0] for candidate in spotter_texts)):
        wire_only = not form and family != "spotter"
        response_codes = {code.upper() for code in _strings((dim_payload.get("responses"),))}
        for candidate in spotter_texts:
            parsed_form, response, spotter_pieces = _spotter_parts(
                _structured_authored_text(candidate), form, wire_only=wire_only,
            )
            if wire_only and (parsed_form not in _SPOTTER_FORMS or not response):
                continue
            if parsed_form:
                if not parsed_spotter:
                    pieces.extend(spotter_pieces)
                parsed_spotter = True
                form = parsed_form
                if response:
                    response_codes.add(response)
        if len(response_codes) == 1:
            values, spotter_reports = _spotter_values(form, next(iter(response_codes)))
            if form in {"301", "304"}:
                incomplete_spotter_aggregate = len(spotter_reports) < len(_SPOTTER_CONDITIONS[form])
            pieces.extend(values)
            _merge_reports(reports, {field: {color} for field, color in spotter_reports.items()})

    records = entities.get("brevity_models") or mesh.get("brevity_models")
    brevity_pieces, brevity_reports = _brevity(records)
    _merge_reports(reports, brevity_reports)
    pieces.extend(brevity_pieces)
    if commstat:
        pieces.extend(_commstat_keyword_body(piece, records) for piece in retained_pieces)
    else:
        pieces.extend(retained_pieces)
    # Generated headings for structured projections and wire values do not
    # enter content Keywords. Each actual field value is its own piece.
    if not parsed_spotter and not body_is_wire:
        if family == "sitrep":
            pieces.append(_commstat_keyword_body(_fused_remarks(body), records))
        elif commstat or records:
            if body != _text(payload.subject) or artifact_kind == "MESSAGE":
                pieces.append(_commstat_keyword_body(body, records))
        elif body.lstrip().lower().startswith("<flmsg>"):
            pieces.extend(_flmsg_pieces(body))
        else:
            pieces.append(_transport_body(body) if family == "js8" else body)
            fallback_subject = _text(payload.subject)
            file_name = _text(entities.get("path")).replace("\\", "/").rsplit("/", 1)[-1]
            if (not subject and fallback_subject and fallback_subject != file_name
                    and not body.startswith(fallback_subject) and not form):
                pieces.append(fallback_subject)

    accepted = [(label, next(iter(colors))) for label, colors in reports.items() if len(colors) == 1]
    pieces.extend(f"{label} {color.title()}" for label, color in accepted if label in commstat_fields)
    strongest = most_serious_condition(color for _, color in accepted)
    # A supported adverse field can stand alone. A Green aggregate cannot
    # assert full service when fields are missing, unknown, or disagree.
    if strongest == "green" and (incomplete_spotter_aggregate or len(accepted) != len(reports)):
        strongest = "unknown"
    declared_priority = declared_report_priority(retained_source, entities, family)
    priority_red = declared_priority in ADVERSE_REPORT_PRIORITIES
    effective = "red" if priority_red else strongest
    evidence = tuple(f"{label}: {color.title()}" for label, color in accepted)
    if priority_red:
        evidence += (f"Declared precedence: {declared_priority.title()} (Red filter)",)
    return InboxContentEvidence(
        conditions=(effective,) if effective != "unknown" else (),
        pieces=_unique(pieces),
        evidence=evidence,
        reported_condition=strongest,
        declared_priority=declared_priority,
    )
