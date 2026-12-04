"""Separate authored priority bulletin items from conditional instructions.

Offsets are Python string offsets into the unchanged input, including CRLF text.
This module does not infer events or authorize actions.
"""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class BulletinSpan:
    text: str
    start: int
    end: int
    priority: bool = False


@dataclass(frozen=True)
class BulletinParse:
    items: tuple[BulletinSpan, ...]
    conditional: tuple[BulletinSpan, ...]
    handling: tuple[BulletinSpan, ...]
    recognized: bool
    limitations: tuple[str, ...] = ()


_PRIORITY = re.compile(r"\bPRIORITY\s+ITEMS\s*:", re.IGNORECASE)
# Headings, rather than mentions of a level, determine conditional sections.
_CONDITIONAL = re.compile(
    r"\b(?:LEVEL\s*\d+\s+TRIGGERS?|CONTINGENC(?:Y|IES)|THRESHOLDS?)\s*:",
    re.IGNORECASE,
)
_ACTUAL = re.compile(r"\b(?:ACTUAL\s+EVENTS|EVENTS|OBSERVATIONS)\s*:", re.IGNORECASE)
_FOOTER = re.compile(r"\b(?:FULL\s+REPORT\s*:|END\s+FLMSG\b)", re.IGNORECASE)
_HANDLING = re.compile(
    r"(?im)^[ \t]*(?:TREAT\b|REPORT\s+ONLY\b|FLASH\s+VIA\b)"
)
_NUMBER = re.compile(r"(?<!\S)\d{1,4}[.)](?=\s)")


def _span(text: str, start: int, end: int, priority: bool = False) -> BulletinSpan | None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return BulletinSpan(text[start:end], start, end, priority) if start < end else None


def _structural_matches(pattern: re.Pattern, text: str, end: int):
    """Recognize headings only at a line or sentence boundary."""
    for match in pattern.finditer(text, 0, end):
        pos = match.start() - 1
        while pos >= 0 and text[pos] in " \t":
            pos -= 1
        if pos < 0 or text[pos] in "\r\n.!?":
            yield match


def _item_markers(text: str, start: int, end: int):
    """Find row markers and unambiguous consecutive inline list markers."""
    markers = []
    ambiguous = False
    for match in _NUMBER.finditer(text, start, end):
        pos = match.start() - 1
        while pos >= start and text[pos] in " \t":
            pos -= 1
        line_start = pos < start or text[pos] in "\r\n"
        number = int(match.group()[:-1])
        if line_start:
            markers.append(match)
        elif (markers and text[pos] in ".!?" and
              number == int(markers[-1].group()[:-1]) + 1):
            markers.append(match)
        else:
            ambiguous = True
    return markers, ambiguous


def parse_bulletin(text: str) -> BulletinParse:
    """Parse explicitly headed, numbered priority items; leave other prose intact.

    Only structural headings are recognized. Ambiguous unheaded messages remain
    unrecognized so a caller can apply its ordinary message handling.
    """
    # An end marker is terminal even when later text resembles a section.
    end_marker = re.search(r"\bEND\s+FLMSG\b", text, re.IGNORECASE)
    parse_end = end_marker.start() if end_marker else len(text)
    priorities = list(_structural_matches(_PRIORITY, text, parse_end))
    conditions = list(_structural_matches(_CONDITIONAL, text, parse_end))
    first_condition = conditions[0] if conditions else None
    # A priority-looking list within a conditional section is still conditional.
    heading = next((m for m in priorities
                    if first_condition is None or m.start() < first_condition.start()), None)
    if heading is None and first_condition is None:
        return BulletinParse((), (), (), False, ("No bulletin section heading.",))

    scan_start = heading.end() if heading else first_condition.start()
    boundaries = sorted(
        [(m.start(), "conditional", m.end()) for m in conditions if m.start() >= scan_start]
        + [(m.start(), "actual", m.end()) for m in _structural_matches(_ACTUAL, text, parse_end) if m.start() >= scan_start]
        + [(m.start(), "handling", m.end()) for m in _HANDLING.finditer(text, scan_start, parse_end)]
        + [(m.start(), "footer", m.end()) for m in _structural_matches(_FOOTER, text, parse_end) if m.start() >= scan_start]
    )
    # Full-report/footer content terminates parsing too.
    footer_index = next((i for i, boundary in enumerate(boundaries) if boundary[1] == "footer"), None)
    if footer_index is not None:
        parse_end = boundaries[footer_index][0]
        boundaries = boundaries[:footer_index]
    items, conditional, handling = [], [], []
    limitations = []
    if heading:
        item_end = boundaries[0][0] if boundaries else parse_end
        markers, ambiguous = _item_markers(text, heading.end(), item_end)
        if ambiguous:
            limitations.append("Some number-like text was retained because its boundary was ambiguous.")
        if not markers and not boundaries:
            return BulletinParse((), (), (), False, ("Priority heading has no numbered items.",))
        if markers:
            introductory = _span(text, heading.end(), markers[0].start())
            if introductory:
                items.append(introductory)
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else item_end
            span = _span(text, marker.end(), end, True)
            if span:
                items.append(span)
        if not markers and text[heading.end():item_end].strip():
            span = _span(text, heading.end(), item_end)
            if span:
                items.append(span)
    else:
        span = _span(text, 0, first_condition.start())
        if span:
            items.append(span)

    for index, (start, kind, content_start) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else parse_end
        span = _span(text, content_start if kind == "actual" else start, end)
        if span and kind == "conditional":
            conditional.append(span)
        elif span and kind == "handling":
            handling.append(span)
        elif span and kind == "actual":
            items.append(span)
    return BulletinParse(tuple(items), tuple(conditional), tuple(handling), True, tuple(limitations))
