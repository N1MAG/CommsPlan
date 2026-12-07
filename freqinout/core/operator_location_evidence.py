"""Positive, Qt-free station location evidence; report areas are not identity.

Only a complete direct GRID reply or a separately typed station GRID field is
accepted here. Form fields and arbitrary prose remain report evidence. Existing
roster locations are owned by the roster, not overwritten by received evidence.
"""
from __future__ import annotations
import re

_GRID = re.compile(r'[A-R]{2}[0-9]{2}(?:[A-X]{2})?', re.I)
_CALL = r'(?=[A-Z0-9/._-]{0,31}[0-9])[A-Z0-9/._-]{1,32}'
_ENVELOPE = re.compile(r'^('+_CALL+r'):\s*(.*)$', re.I)
_DESTINATION = re.compile(r'^(?:@[A-Z0-9/._-]+|'+_CALL+r')\s+(.+)$', re.I)
_RELAY = re.compile(r'>|\*DE\*|\b(?:FWD|FORWARDED|RELAY(?:ED)?)\b', re.I)


def station_callsign(value):
    # Preserve portable prefixes; splitting on '/' could equate two different
    # stations operating under the same country prefix.
    return re.sub(r'/(?:P|M|MM|QRP|SOTA|ROVER|[0-9]{1,2})$', '', str(value or '').strip().upper())


def valid_station_grid(value: object) -> str:
    text = str(value or '').strip().upper()
    return text if _GRID.fullmatch(text) else ''


def station_grid_evidence(text: object, *, callsign: str = '', metadata_grid: object = '', context=()) -> str:
    """Extract attributed station-self grid, never a grid embedded in a report.

    metadata_grid is for a dedicated station field from the receive API/grid
    table, never for a field extracted from a report body. Forwarded envelopes
    are rejected even when metadata is present; the reporting relay is not the
    described station. Bare GR/ST fields or comma reports are not self evidence.
    """
    from freqinout.core.js8_message_policy import canonicalize_js8_payload
    raw = str(text or '').strip()
    # Attribution uses all original API parts, even if TEXT is sufficient for
    # parsing. A duplicate CMD/EXTRA must not hide a relay or another sender.
    parts = tuple(str(part or '') for part in (raw, *context))
    if sum(map(len, parts)) > 32768:return ''  # Bounded passive attribution, not report truncation.
    for part in parts:
        if _RELAY.search(part):return ''
        origins = re.findall(r'('+_CALL+r'):\s|\bDE\s+('+_CALL+r')\b', part, re.I)
        if callsign and any(station_callsign(a or b) != station_callsign(callsign) for a,b in origins):return ''
    match = _ENVELOPE.fullmatch(raw)
    if match:
        sender, raw = match.groups()
        if callsign and station_callsign(sender) != station_callsign(callsign):return ''
        target = _DESTINATION.fullmatch(raw.strip())
        if target:raw = target[1]
    elif ':' in raw:
        return ''
    else:
        target = _DESTINATION.fullmatch(raw)
        if target:raw = target[1]
    if metadata_grid:
        return valid_station_grid(metadata_grid)
    payload = canonicalize_js8_payload(raw)
    match = re.fullmatch(r'GRID\s+('+_GRID.pattern+r')', payload, re.I)
    return valid_station_grid(match[1]) if match else ''
