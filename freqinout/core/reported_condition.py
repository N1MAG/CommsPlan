"""Shared ordering and precedence for explicit report evidence."""

from collections.abc import Iterable, Mapping
import re

from freqinout.core.gpg_tools import extract_clearsigned_text
from freqinout.core.operator_report_text import _flmsg, report_text


_CONDITIONS = ("unknown", "green", "yellow", "red")
_RANK = {color: position for position, color in enumerate(_CONDITIONS)}
_PRIORITIES = ("routine", "priority", "urgent", "immediate", "flash", "emergency")
ADVERSE_REPORT_PRIORITIES = frozenset(_PRIORITIES[1:])
_PRIORITY_SOURCES = frozenset({"flmsg", "flamp", "varac"})
_PRIORITY_FIELDS = frozenset({"precedence", "prec", "priority", "declared_priority"})
_PRIORITY_LABEL = re.compile(r"^(?:(?:msg|message)\s+)?(?:precedence|prec|priority)$", re.I)
_HEADER_FIELD = re.compile(r"^([a-z][a-z\s/]{0,28})\s*[:=]\s*(.*)$", re.I)
_HEADER_FIELDS = frozenset({"to", "from", "cc", "subject", "subj", "date", "dtg", "time", "report id",
                            "date/time/msg id", "incident", "scope", "grid", "state"})
_CLASSIFICATION_BANNER = re.compile(r"^UNCLASSIFIED(?:[ \t]+//[^\r\n]*)?$")
_REPORT_BANNER = re.compile(r"^(?:[A-Z][A-Z0-9 /&-]{0,45}[ \t]+)?(?:INTEL REPORT|SITUATION REPORT|STATUS REPORT|SITREP)$")
_SHORT_PRIORITY = {"r": "routine", "p": "priority", "u": "urgent", "i": "immediate", "f": "flash", "e": "emergency"}
_LABELED_PRIORITY = {**_SHORT_PRIORITY, "rr": "routine", "pp": "priority", "oo": "immediate", "zz": "flash"}
_FLMSG_PRIORITY = {
    "radiogram": ("prec", {"0": "routine", "2": "priority", "3": "emergency"}),
    "iaru": ("prec", {"0": "routine", "1": "priority", "2": "emergency"}),
    "cap105": ("prec", {"0": "routine", "1": "priority", "2": "immediate", "3": "flash"}),
    "mars_msg": ("pre", {}),
    "mars_ineei": ("prec", {}),
    "mars_army": ("pre", {"o": "immediate", "z": "flash"}),
    "mars_net": ("prec", {"o": "immediate", "z": "flash"}),
}
_LEGACY_TAG = re.compile(r"(?<!\S):([a-z][a-z0-9_]*):", re.I)
_LEGACY_HEADER_FIELDS = frozenset({"hdr_fm", "hdr_ed", "hdr_to", "sub", "subj", "dtg", "tt", "to", "fm"})
_REPLY_BOUNDARY = re.compile(r"(?im)^[ \t]*(?:>|-{3,}[ \t]*original message\b)|\|[ \t]*-{5,}[ \t]*\|\|")


def most_serious_condition(colors: Iterable[object]) -> str:
    """Return the strongest reported color, or unknown if no color was reported."""
    rank = max(
        (_RANK.get(color.strip().casefold(), 0) for color in colors if isinstance(color, str)),
        default=0,
    )
    return _CONDITIONS[rank]


def _priority_value(value: object, *, codes: Mapping[str, str] | None = None) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip().casefold().rstrip(".!")
    if value in _PRIORITIES:
        return value
    labeled = re.fullmatch(r"([a-z]{1,2})\s*[-–]\s*([a-z]+)", value)
    if labeled and _LABELED_PRIORITY.get(labeled[1]) == labeled[2]:
        return labeled[2]
    if codes is not None:
        return codes.get(value) or _SHORT_PRIORITY.get(value, "")
    return ""


def _header_priorities(text: str):
    lines = re.split(r"\||\r?\n", text.strip(), maxsplit=32)
    if _CLASSIFICATION_BANNER.fullmatch(lines[0]):
        lines = lines[1:]
        if lines and _REPORT_BANNER.fullmatch(lines[0]):
            lines = lines[1:]
    for line in lines:
        match = _HEADER_FIELD.fullmatch(line.strip())
        if not match:
            break
        key, value = match.groups()
        if _PRIORITY_LABEL.fullmatch(key.strip()):
            yield _priority_value(value, codes={})
        elif key.casefold().strip() not in _HEADER_FIELDS:
            break


def _legacy_wire_priorities(text: str):
    tags = list(_LEGACY_TAG.finditer(text))
    if not tags or tags[0].start() != 0:
        return
    for index, tag in enumerate(tags):
        name = tag[1].casefold()
        if name not in _LEGACY_HEADER_FIELDS and name not in _PRIORITY_FIELDS:
            break
        if name in _PRIORITY_FIELDS:
            end = tags[index + 1].start() if index + 1 < len(tags) else len(text)
            yield _priority_value(text[tag.end():end], codes={})


def _authored_priorities(text: str):
    text = text.lstrip().replace("\r\n", "\n").replace("\r", "\n")
    signed = text.startswith("-----BEGIN PGP SIGNED MESSAGE-----")
    if signed or _REPLY_BOUNDARY.search(text):
        parsed = report_text(text, counted_header_newline=True)
        if not parsed["authored_text"] or any("ambiguous" in reason or "after the signature" in reason
                                                  for reason in parsed["limitations"]):
            return
        if signed:
            text = extract_clearsigned_text(text) or ""
        elif not text.casefold().startswith("<flmsg>"):
            text = parsed["authored_text"]
    if text.casefold().startswith("<flmsg>"):
        try:
            display, (form, fields), _ = _flmsg(text, counted_header_newline=True)
        except ValueError:
            return
        form = form.casefold()
        tag, codes = _FLMSG_PRIORITY.get(form, ("prec", {}))
        for key, value in fields:
            if key.casefold() in {tag, "precedence", "priority"}:
                yield _priority_value(value, codes=codes if key.casefold() == tag else {})
        if form == "blankform" and len(fields) == 1 and fields[0][0].casefold() == "mg":
            yield from _header_priorities(display)
    elif text.startswith(":"):
        yield from _legacy_wire_priorities(text)
    else:
        yield from _header_priorities(text)


def declared_report_priority(text: object, metadata: Mapping[str, object] | None, source_family: object) -> str:
    """Return a source-declared precedence for Fast Light or VarAC traffic.

    The caller supplies only authored text and trusted source metadata.
    Computed report priorities and generic projection states are not inputs.
    """
    if not isinstance(source_family, str) or source_family.strip().casefold() not in _PRIORITY_SOURCES:
        return ""
    declared = set(_authored_priorities(text)) if isinstance(text, str) else set()
    if isinstance(metadata, Mapping):
        declared.update(_priority_value(metadata.get(key), codes={}) for key in _PRIORITY_FIELDS)
    return next((priority for priority in reversed(_PRIORITIES) if priority in declared), "")
