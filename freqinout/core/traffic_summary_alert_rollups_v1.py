# Frozen reporting policy 1. Add a new policy revision instead of rewriting accepted inputs.
"""Source-linked weather alert context; never an observed-impact assertion."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import re


# Ordered specific hazards prevent generic weather words from replacing detail.
_HAZARDS = (
    ('Extreme heat', re.compile(r'\b(?:extreme|excessive)\s+heat\b', re.I)),
    ('Heat', re.compile(r'\bheat\b', re.I)),
    ('Flood', re.compile(r'\b(?:flood\w*|flash flood)\b', re.I)),
    ('Blizzard', re.compile(r'\bblizzard\b', re.I)),
    ('Winter weather', re.compile(r'\b(?:winter|snow|ice storm)\b', re.I)),
    ('Tropical weather', re.compile(r'\b(?:hurricane|tropical storm|tropical)\b', re.I)),
    ('Wind', re.compile(r'\b(?:wind|winds)\b', re.I)),
    ('Tornado', re.compile(r'\btornado\b', re.I)),
)
_ALERT = re.compile(r'\b(advisories|advisory|watches|watch|warnings|warning)\b', re.I)
_STATES = {'ALABAMA':'AL','ALASKA':'AK','ARIZONA':'AZ','ARKANSAS':'AR','CALIFORNIA':'CA','COLORADO':'CO','CONNECTICUT':'CT','DELAWARE':'DE','FLORIDA':'FL','GEORGIA':'GA','HAWAII':'HI','IDAHO':'ID','ILLINOIS':'IL','INDIANA':'IN','IOWA':'IA','KANSAS':'KS','KENTUCKY':'KY','LOUISIANA':'LA','MAINE':'ME','MARYLAND':'MD','MASSACHUSETTS':'MA','MICHIGAN':'MI','MINNESOTA':'MN','MISSISSIPPI':'MS','MISSOURI':'MO','MONTANA':'MT','NEBRASKA':'NE','NEVADA':'NV','NEW HAMPSHIRE':'NH','NEW JERSEY':'NJ','NEW MEXICO':'NM','NEW YORK':'NY','NORTH CAROLINA':'NC','NORTH DAKOTA':'ND','OHIO':'OH','OKLAHOMA':'OK','OREGON':'OR','PENNSYLVANIA':'PA','RHODE ISLAND':'RI','SOUTH CAROLINA':'SC','SOUTH DAKOTA':'SD','TENNESSEE':'TN','TEXAS':'TX','UTAH':'UT','VERMONT':'VT','VIRGINIA':'VA','WASHINGTON':'WA','WEST VIRGINIA':'WV','WISCONSIN':'WI','WYOMING':'WY'}
_STATE_NAMES = re.compile(r'\b(?:' + '|'.join(sorted(_STATES, key=len, reverse=True)) + r')\b', re.I)
_CODES = set(_STATES.values())
_ORIGIN = re.compile(r'\b(?:sender|reporter|operator|station)\s+(?:reported\s+)?origin\s*[:=][^;|\n]+', re.I)
_WINDOW = re.compile(r'\b(?:FROM\s+[^:;.!?]{1,70}?\s+THROUGH\s+[^:;.!?]{1,70}|UNTIL\s+[^:;.!?]{1,70}|THROUGH\s+[^:;.!?]{1,70})(?=[:;.!?]|\s+IN\s+(?:ARIZONA|CALIFORNIA)\b|$)', re.I)
_NEGATED_ALERT = re.compile(r'\b(?:no|not|cancelled|canceled|expired|lifted)\b.{0,24}\b(?:watch(?:es)?|warnings?|advisor(?:y|ies))\b|\b(?:watch(?:es)?|warnings?|advisor(?:y|ies))\b.{0,24}\b(?:cancelled|canceled|expired|lifted)\b', re.I)


def _value(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _critical(entry):
    if str(_value(entry, 'severity', '')).lower() in ('critical', 'emergency', 'red'):
        return True
    return any(str(value).lower() in ('red', 'critical', 'emergency')
               for _, value in (_value(entry, 'sector_status', ()) or ()))


def _areas(text):
    # Event geography only: do not substitute sender/origin fields or guessed grids.
    text = _ORIGIN.sub('', text)
    names = { _STATES[m.group().upper()] for m in _STATE_NAMES.finditer(text) }
    # Avoid generic uppercase English words such as IN, OR, ME and AL.
    for match in re.finditer(r'(?m)(?:^|[|,\n])\s*([A-Z]{2})(?=\s|[:\-])', text):
        if match.group(1) in _CODES:
            names.add(match.group(1))
    for match in re.finditer(r'\b(?:in|across|for)\s+([A-Z]{2})(?=\b)', text):
        if match.group(1) in _CODES - {'IN', 'OR', 'ME', 'NE', 'OK', 'HI', 'ID', 'AL'}:
            names.add(match.group(1))
    return tuple(sorted(names))


def _window(text):
    # Join transport line breaks only for extracting a source-provided window.
    normalized = re.sub(r'\b[12][A-Z]{7}\b', '', text)
    normalized = re.sub(r'\|+|\s+', ' ', normalized).strip()
    match = _WINDOW.search(normalized)
    return re.sub(r'\s+', ' ', match.group()).strip() if match else ''


def advisory_rollups(entries, facts):
    """Return deterministic advisory groups referencing only retained source facts.

    A body with multiple alert markers, multiple hazards, or any material fact is
    not grouped: association between a location and an alert could be ambiguous.
    Source fact IDs are preserved for the caller's evidence ledger. Forecast
    windows are carried only when explicitly present in the same source text.
    """
    by_entry = defaultdict(list)
    for fact in facts:
        by_entry[str(_value(fact, 'entry_id', ''))].append(fact)
    grouped = {}
    for entry in entries:
        entry_id = str(_value(entry, 'message_id', ''))
        candidates = by_entry.get(entry_id, ())
        if not candidates or _critical(entry) or any(_value(f, 'material', False) for f in candidates):
            continue
        body = str(_value(entry, 'body_text', '') or _value(entry, 'excerpt', '') or '')
        if _NEGATED_ALERT.search(body):
            continue
        alerts = list(_ALERT.finditer(body))
        if len(alerts) != 1:
            continue
        # Extreme heat is a refinement of heat, not a second hazard.
        matched = [(name, pattern) for name, pattern in _HAZARDS if pattern.search(body)]
        names = {name for name, _ in matched}
        if 'Extreme heat' in names:
            names.discard('Heat')
        if len(names) != 1:
            continue
        hazard = next(iter(names))
        alert = {'advisories':'advisory', 'watches':'watch', 'warnings':'warning'}.get(
            alerts[0].group(1).lower(), alerts[0].group(1).lower())
        # An alert and hazard must be linked inside at least one retained span.
        hazard_pattern = next(pattern for name, pattern in _HAZARDS if name == hazard)
        alert_facts = [f for f in candidates if hazard_pattern.search(str(_value(f, 'original', '')))
                       and _ALERT.search(str(_value(f, 'original', '')))
                       and not _value(f, 'negated', False)]
        if not alert_facts:
            continue
        areas = _areas(body)
        window = _window(body)
        key = (hazard, alert, areas, window.casefold())
        if key not in grouped:
            place = ', '.join(areas) if areas else 'Unknown area'
            statement = f'{hazard} {alert} (forecast); {place}' + (f'; {window}' if window else '') + '.'
            grouped[key] = {'statement': statement, 'topic': 'Weather', 'place': place,
                            'entry_ids': [], 'fact_ids': [], 'entry_seen':set(), 'fact_seen':set()}
        group = grouped[key]
        if entry_id not in group['entry_seen']:
            group['entry_seen'].add(entry_id)
            group['entry_ids'].append(entry_id)
        # Supporting location and time spans are part of this forecast-only source.
        for fact in candidates:
            fact_id = str(_value(fact, 'fact_id', ''))
            if fact_id and fact_id not in group['fact_seen']:
                group['fact_seen'].add(fact_id)
                group['fact_ids'].append(fact_id)
    result = []
    for key, group in sorted(grouped.items()):
        digest = hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
        result.append({'key': digest, 'statement': group['statement'], 'topic': group['topic'],
                       'place': group['place'], 'entry_ids': tuple(group['entry_ids']),
                       'fact_ids': tuple(group['fact_ids'])})
    return tuple(result)
