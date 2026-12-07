"""Weather rollups with alert-scoped geography and source evidence.

Policy v1 remains frozen for previously generated reports.  This policy only
associates a place or time with an alert when it occurs in the alert fact, or
in the tightly structured NWS continuation immediately following that fact.
"""
from __future__ import annotations

from collections import defaultdict
import re

from freqinout.core import traffic_summary_alert_rollups_v1 as v1


# A travel or attribution clause can mention a place or time unrelated to the
# warning.  Abstain rather than decide the relationship from keywords alone.
_UNRELATED = re.compile(r'\b(?:travel(?:ed|led|ling|ing)?|reporter|sender|operator|station|origin|arriv(?:ed|al)|depart(?:ed|ure)|trip|flight|visit(?:ed|ing)?|meeting|concert|shift)\b', re.I)
_NWS = re.compile(r'^(?:[A-Z]{2}\s*-\s*)?NWS\s+[A-Za-z][A-Za-z .-]*:\s*$', re.I)
_AREA_CONTINUATION = re.compile(r'^In\s+(?:' + '|'.join(sorted(v1._STATES, key=len, reverse=True)) + r')\b[^:;!?]*\.?$', re.I)
_WINDOW_CONTINUATION = re.compile(r'^[A-Za-z0-9 ,/-]{1,70}:\s*$')
_INFO_FOOTER = re.compile(r'^more\s+info\s*:\s*https?://[^\s]+\s*$', re.I)


def _structured_nws(body, alert_fact, facts):
    """Accept only an uninterrupted NWS alert, window, and area block."""
    parts = [part.strip() for part in body.split('||') if part.strip()]
    if parts and _INFO_FOOTER.fullmatch(parts[-1]):
        parts.pop()
    if len(parts) < 3 or not _NWS.fullmatch(parts[0]):
        return None
    if parts[1] != str(v1._value(alert_fact, 'original', '')).strip():
        return None
    index = 2
    if re.search(r'\b(?:FROM|THROUGH|UNTIL)\s*$', parts[1], re.I):
        if not _WINDOW_CONTINUATION.fullmatch(parts[index]):
            return None
        index += 1
    if index >= len(parts) or not all(_AREA_CONTINUATION.fullmatch(part) for part in parts[index:]):
        return None
    used_parts = parts[1:]
    by_original = defaultdict(list)
    for fact in facts:
        by_original[str(v1._value(fact, 'original', '')).strip()].append(fact)
    used = []
    for part in used_parts:
        matches = by_original.get(part, ())
        if len(matches) != 1:
            return None
        used.append(matches[0])
    return '||'.join(used_parts), used


def advisory_rollups(entries, facts):
    """Return forecast groups whose support is scoped to each alert."""
    by_entry = defaultdict(list)
    for fact in facts:
        by_entry[str(v1._value(fact, 'entry_id', ''))].append(fact)
    safe_entries, safe_facts = [], []
    for entry in entries:
        entry_id = str(v1._value(entry, 'message_id', ''))
        candidates = by_entry.get(entry_id, ())
        body = str(v1._value(entry, 'body_text', '') or v1._value(entry, 'excerpt', '') or '')
        if not candidates or v1._critical(entry) or any(v1._value(f, 'material', False) for f in candidates):
            continue
        if len(list(v1._ALERT.finditer(body))) != 1 or v1._NEGATED_ALERT.search(body):
            continue
        alert_facts = [f for f in candidates if v1._ALERT.search(str(v1._value(f, 'original', ''))) and not v1._value(f, 'negated', False)]
        if len(alert_facts) != 1:
            continue
        fact = alert_facts[0]
        scoped = str(v1._value(fact, 'original', '')).strip()
        # A publisher's state/office is not the alert's affected geography.
        issuer=re.match(r'^(?:[A-Z]{2}\s*-\s*)?NWS[^:]*:\s*(.*)$',scoped,re.I)
        if issuer:scoped=issuer[1].strip()
        if _UNRELATED.search(scoped):
            continue
        used = [fact]
        structured = _structured_nws(body, fact, candidates)
        if structured is not None:
            scoped, used = structured
        safe_entries.append({'message_id': entry_id, 'body_text': scoped,
                             'severity': v1._value(entry, 'severity', ''),
                             'sector_status': v1._value(entry, 'sector_status', ())})
        safe_facts.extend(used)
    return v1.advisory_rollups(safe_entries, safe_facts)
