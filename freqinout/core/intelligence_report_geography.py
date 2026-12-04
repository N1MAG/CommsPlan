"""Source-text state mentions for review discovery, independent of station location.

This is a geographic facet, not event geocoding. It never changes segmentation,
item identity, traffic context, or the evidence stored by the projection writer.
"""
from __future__ import annotations

import re

from freqinout.core.message_intelligence_items import _STATE_LABEL, _STATE_NAMES, _STATES

_NAMES = re.compile(r'\b(?:' + '|'.join(re.escape(name) for name in sorted(_STATE_NAMES, key=len, reverse=True)) + r')\b', re.I)
_POSTAL = re.compile(r'\b(?:' + '|'.join(sorted(_STATES)) + r')\b')
# These codes routinely occur as ordinary words or non-geographic abbreviations.
_AMBIGUOUS = frozenset({'IN', 'OR', 'ME', 'HI', 'ID', 'OK', 'LA', 'DE', 'CO', 'MT', 'PA'})
_FIELD = re.compile(r'\b(?:STATE|ST)\s*(?:[:=]\s*|\[\s*)([A-Z]{2})\b', re.I)
_PLACE_SUFFIX = re.compile(r'\b[A-Z][a-z]+(?:[ -][A-Z][a-z]+){0,3},\s*$')
_URL = re.compile(r'https?://\S+', re.I)
_NEWS = re.compile(r'\s+(?:Post|Times|University)\b', re.I)


def reported_states(text: object) -> tuple[str, ...]:
    """Return distinct explicit state mentions in source order, capped to 1,048,576 characters.

    Full names and unambiguous uppercase postal codes can occur within prose.
    Ambiguous codes require a State/ST field, a bulletin label, or a city-comma
    suffix. No match is guessed from sender, grid, IP, nearby station, or topic.
    """
    text = str(text or '')[:1048576]
    text = _URL.sub(lambda match: ' ' * len(match.group()), text)
    found: list[tuple[int, str]] = []
    for match in _NAMES.finditer(text):
        name = match.group().upper()
        # A publication/institution name is not a reported state location.
        if name in {'WASHINGTON', 'NEW YORK'} and _NEWS.match(text, match.end()):
            continue
        if name == 'WASHINGTON' and re.match(r'\s*,?\s*D\.?C\.?\b', text[match.end():], re.I):
            continue
        found.append((match.start(), _STATE_NAMES[name]))
    for match in _FIELD.finditer(text):
        if match.group(1).upper() in _STATES:
            found.append((match.start(), match.group(1).upper()))
    for line in re.finditer(r'[^\r\n]+', text):
        match = _STATE_LABEL.match(line.group())
        if match:
            value = match.group(1).upper()
            code = value if value in _STATES else _STATE_NAMES.get(value)
            if code:
                found.append((line.start() + match.start(1), code))
    for match in _POSTAL.finditer(text):
        code = match.group()
        prefix = text[max(0, match.start()-80):match.start()]
        suffix = text[match.end():match.end()+35]
        if code in _AMBIGUOUS and not _PLACE_SUFFIX.search(prefix):
            continue
        # NM after a number commonly denotes nautical miles; CO may be a gas.
        if code == 'NM' and re.search(r'\d\s*$', prefix):
            continue
        if code == 'CO' and re.match(r'\s+(?:levels?|alarms?|detectors?|poisoning|exposure)\b', suffix, re.I):
            continue
        found.append((match.start(), code))
    return tuple(dict.fromkeys(code for _, code in sorted(found)))
