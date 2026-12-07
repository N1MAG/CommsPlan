# Frozen reporting policy 1. Add a new policy revision instead of rewriting accepted inputs.
"""Conservative, deterministic source-span facts for future report selection.

Extracted assertions are reported claims, not verified events. These structures
never modify traffic or imply that matching assertions have independent origins.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re


@dataclass(frozen=True)
class TrafficFact:
    fact_id: str
    entry_id: str
    topic: str
    place: str
    original: str
    start: int
    end: int
    statement: str
    material: bool
    priority: int
    parsed: bool
    negated: bool
    uncertain: bool
    secondary: bool
    normalized_key: str


# These patterns identify candidate subject matter, not verified severity.
_BODY_TOPICS = (
    ('Fire', r'\b(?:wildfire|fire|smoke|evacuat\w*)\b'),
    ('Weather', r'\b(?:flood\w*|hurricane|tornado|storm|rain|blizzard|snow|winter\s+(?:weather|warning|advisory)|tropical\s+(?:weather|advisory|warning)|wind\s+(?:advisory|warning|watch)|weather\s+(?:watch|warning|advisory)|(?:extreme\s+)?heat(?:\s+(?:advisory|watch|warning))?)\b'),
    ('Medical', r'\b(?:injur\w*|fatal\w*|medical|hospital|outbreak|epidemic|lab leak|disease)\b'),
    ('Water', r'\b(?:water|potable|sewer|water supply)\b'),
    ('Power', r'\b(?:power|electric\w*|blackout|power outage|generator)\b'),
    ('Fuel', r'\b(?:fuel|pipeline|gasoline|diesel|propane)\b'),
    ('Food', r'\b(?:food|grocery|ration)\b'),
    ('Travel/Roads', r'\b(?:road|highway|interstate|I-\d+|lane closure|travel|bridge)\b'),
    ('Security', r'\b(?:hijack\w*|unrest|shooting|crime|riot\w*|attack\w*|violence|counteroffensive|airstrikes?|ceasefire)\b'),
    ('Shelter', r'\b(?:shelter|refuge|housing)\b'),
    ('Logistics', r'\b(?:logistics|staging|delivery|transport)\b'),
    ('Infrastructure', r'\b(?:infrastructure|dam|water plant|utility)\b'),
    ('Comms', r'\b(?:comms|communications?|radio|repeater|internet|telecom)\b'),
    ('General Intel', r'\b(?:intel|sitrep|statrep|situation)\b'),
)
_SECTORS = {'medical': 'Medical', 'power': 'Power', 'water': 'Water', 'fuel': 'Fuel',
            'food': 'Food', 'travel': 'Travel/Roads', 'communications': 'Comms',
            'internet': 'Comms', 'crime': 'Security', 'civil_unrest': 'Security'}
_SUBJECT = re.compile(r'\b(?:road\w*|highway\w*|interstate|I-\d+|lane\w*|bridge\w*|water|wells?|power|electric\w*|fuel|pipeline\w*|service\w*|internet|communications?|hospital\w*|shelter\w*|dam\w*|travel|supply|supplies|transport|airport\w*)\b', re.I)
_EFFECT = re.compile(r'\b(?:clos\w*|block\w*|bottleneck\w*|outage\w*|unavailable|down|lost|loss|fail\w*|disrupt\w*|damag\w*|washed out|hazard\w*|unsafe|delay\w*|restor\w*|reopen\w*)\b', re.I)
_INCIDENT = re.compile(r'\b(?:wildfire|fire|explosion\w*|derail\w*|evacuat\w*|shooting\w*|hijack\w*|unrest|violence|lab leak|fatal\w*|death\w*|casualt\w*|injur\w*|rescued|rescue operation)\b', re.I)
_FLOOD_OBSERVED = re.compile(r'\bflood(?:ing|waters?)\b.{0,45}\b(?:report\w*|observ\w*|occur\w*|over|reced\w*|closed|damage\w*|wash\w*)\b', re.I)
_FORECAST = re.compile(r'\b(?:watch|advisory|forecast|predicted|expected|warning)\b', re.I)
_OBSERVED = re.compile(r'\b(?:reported|observed|occurred|currently|already|actual)\b', re.I)
_AID = re.compile(r'\b(?:(?:need|request|require)\w*\s+(?:(?:urgent|immediate|additional|more)\s+)?(?:help|aid|assistance|rescue|medical|water|food|fuel|shelter|supplies|equipment)|(?:medical|water|food|fuel|shelter)\s+need\w*)\b', re.I)
_ACCESS = re.compile(r'\b(?:detour|alternate route|alternative route|access route)\b', re.I)
_NO_INJURIES = re.compile(r'\b(?:no|without|zero)\s+(?:reported\s+)?(?:injur\w*|casualt\w*|deaths?)\b', re.I)
_NEGATIVE_ROUTINE = re.compile(r'\b(?:no|zero)\s+(?:issues?|problems?|traffic)\b|\ball\s+(?:normal|clear)\b', re.I)
_LOCATION_ONLY = re.compile(r'^(?:[A-Z][A-Za-z.\'-]+(?:[ -][A-Z][A-Za-z.\'-]+)*\s*,?\s+[A-Z]{2}|[A-Z][A-Za-z.\'-]+(?:\s+[A-Z][A-Za-z.\'-]+)*\s+(?:Road|Rd|Street|St|Drive|Dr|Avenue|Ave))\.?$')
_CONTEXT_QUALIFIER = re.compile(r'\b(?:only|except|restricted|restriction|limited to|until|deadline|hazardous|unsafe|expect\w*\s+delays?|no\s+(?:reported\s+)?(?:injur\w*|casualt\w*|deaths?)|(?:north|south|east|west|far|near|neighborhood|area|[NSEW]{1,2})\b.{0,35}\bquiet)\b', re.I)
_NEGATED = re.compile(r'\b(?:no|not|never|none|without|neither|nor|denied|didn[’\']t|isn[’\']t|wasn[’\']t)\b', re.I)
_UNCERTAIN = re.compile(r'\b(?:suspect\w*|alleg\w*|claim\w*|report\w*|possible|possibly|may|might|unconfirmed|uncertain|apparently|according to)\b', re.I)
_SECONDARY = re.compile(r'\b(?:QST|VIA HTRS|secondary bulletin|REUTERS|AFP|BLOOMBERG|ASSOCIATED PRESS|BBC|news outlet|newspaper)\b', re.I)
_DIRECT = re.compile(r'\b(?:I(?!-\d)|we|our|my|here)\b|\b(?:request|need|require)\w*\s+(?:help|aid|assistance|rescue|medical|water|food|fuel)\b', re.I)
_URL = re.compile(r'(?<!\S)https?://\S+', re.I)
_BREVITY = re.compile(r'(?<!\S)[12][A-Z]{7}(?!\S)')
# Semicolon, line and explicit pipe transport boundaries. Period boundaries
# require whitespace and avoid splitting decimals and uppercase abbreviations.
_BOUNDARY = re.compile(r';|\r\n|\r|\n|\|+|(?:(?<![A-Z\d])|(?<=PM)|(?<=AM))\.(?=\s+[A-Z])')


def _text(entry):
    return str(getattr(entry, 'body_text', '') or getattr(entry, 'excerpt', '') or '')


def _critical(entry):
    return str(getattr(entry, 'severity', '')).lower() in {'critical','red','emergency'} or any(
        str(value).lower() in {'red','critical','emergency'} for _, value in (getattr(entry, 'sector_status', ()) or ()))


def primary_report_topic(entry):
    """Select one canonical topic without changing the entry's retained topics."""
    TOPIC_TAXONOMY = ('Weather', 'Fire', 'Medical', 'Power', 'Water', 'Fuel', 'Food', 'Travel/Roads', 'Comms', 'Security', 'Shelter', 'Logistics', 'Infrastructure', 'General Intel')
    explicit = getattr(entry, 'primary_topic', '')
    if explicit in TOPIC_TAXONOMY:
        return explicit
    for sector, value in getattr(entry, 'sector_status', ()) or ():
        mapped = _SECTORS.get(str(sector).lower())
        if str(value).lower() == 'red' and mapped:
            return mapped
    text = _text(entry)
    # Generic transport/chatter mentions must not displace an actual body impact.
    matches = [(match.start(), index, topic) for index, (topic, pattern) in enumerate(_BODY_TOPICS)
               if (match := re.search(pattern, text, re.I))]
    specific = [match for match in matches if match[2] not in ('Comms', 'General Intel')]
    if specific:
        return min(specific)[2]
    if matches:
        return min(matches)[2]
    retained = tuple(getattr(entry, 'topics', ()) or ())
    specific = [topic for topic in retained if topic in TOPIC_TAXONOMY and topic not in ('General Intel', 'Comms')]
    if specific:
        return specific[0]
    return next((topic for topic in retained if topic in TOPIC_TAXONOMY), 'Uncategorized')


def _spans(text):
    pos = 0
    for match in _BOUNDARY.finditer(text):
        # Keep sentence-ending punctuation within the exact source span.
        end = match.end() if match.group() == '.' else match.start()
        yield pos, end
        pos = match.end()
    yield pos, len(text)


def _trim_span(text, start, end):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _statement(original):
    # Only remove standalone transport tokens and initial empty phrasing.
    shortened = _BREVITY.sub('', _URL.sub('', original))
    shortened = re.sub(r'^\s*there\s+(?:is|are)\s+', '', shortened, flags=re.I)
    shortened = re.sub(r'^\s*(?:it\s+is\s+)?reported\s+that\s+', 'Reported: ', shortened, flags=re.I)
    return re.sub(r'\s+', ' ', shortened).strip() or original.strip()


def _key(entry, topic, place, statement, body_fingerprint):
    # Missing place, event time or attribution prevents automatic grouping.
    time = getattr(entry, 'event_ts', None)
    attribution = str(getattr(entry, 'from_call', '') or '').strip().upper()
    identity = '' if place and time and attribution else str(getattr(entry, 'message_id', ''))
    payload = [topic, place.casefold(), str(time or ''), attribution,
               re.sub(r'\s+', ' ', statement).strip(),
               body_fingerprint, identity]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def _impact_clause(text, *, has_impact=False):
    """Conservative candidates; optional prose remains present in the ledger."""
    if _NEGATIVE_ROUTINE.search(text):
        return False
    # A forecast alone is not an observation or an established impact.
    if _FORECAST.search(text) and not _OBSERVED.search(text):
        return False
    if _NO_INJURIES.search(text):
        return has_impact
    if _INCIDENT.search(text) or _FLOOD_OBSERVED.search(text) or _AID.search(text) or re.search(r'\bno\s+(?:water|power|food|fuel|communications?)\b', text, re.I):
        return True
    if _SUBJECT.search(text) and _EFFECT.search(text):
        return True
    if _ACCESS.search(text):
        return has_impact
    if has_impact and (_CONTEXT_QUALIFIER.search(text) or _LOCATION_ONLY.fullmatch(text.strip())):
        return True
    # A reopened/available alternative matters only in an impact context.
    if has_impact and _SUBJECT.search(text) and re.search(r'\b(?:open|available|passable)\b', text, re.I):
        return True
    return False


def extract_traffic_facts(entry):
    """Extract source clauses with exact Unicode offsets, conservatively marked."""
    body = _text(entry)
    entry_id = str(getattr(entry, 'message_id', '') or '')
    topic = primary_report_topic(entry)
    places = tuple(str(p).strip() for p in (getattr(entry, 'event_places', ()) or ()) if str(p).strip())
    place = ', '.join(places)
    critical = _critical(entry)
    is_secondary = bool(_SECONDARY.search(body))
    clauses = []
    overflow = False
    has_impact = False
    for start, end in _spans(body):
        start, end = _trim_span(body, start, end)
        if start < end:
            has_impact = has_impact or _impact_clause(body[start:end])
            if len(clauses) < 200:
                clauses.append((start, end))
            else:
                overflow = True
    # A dense source remains one explicit unparsed unit, never a partial set.
    dense_secondary = is_secondary and (len(clauses) > 1 or overflow or len(body) > 280)
    whole_unparsed = overflow or dense_secondary
    spans = ((0, len(body)),) if whole_unparsed and body else clauses
    body_normalized = re.sub(r'\s+', ' ', body).strip()
    body_fingerprint = hashlib.sha256(body_normalized.encode('utf-8')).hexdigest()
    facts = []
    for start, end in spans:
        start, end = _trim_span(body, start, end)
        if start == end:
            continue
        original = body[start:end]
        if _BREVITY.fullmatch(original):
            continue  # Protocol framing is retained in Detailed, not a hazard claim.
        candidate = has_impact if whole_unparsed else _impact_clause(original, has_impact=has_impact)
        parsed = bool(candidate and not whole_unparsed)
        material = bool(candidate or critical)
        # Unparsed critical and dense secondary text must never be silently clipped.
        statement = original if not parsed and (critical or whole_unparsed) else _statement(original)
        secondary = bool(is_secondary and not _DIRECT.search(original))
        negated = bool(_NEGATED.search(original))
        priority = 2 if critical else 1 if material else 0
        fact_id = hashlib.sha256(json.dumps([entry_id, start, end, original], ensure_ascii=False,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        facts.append(TrafficFact(fact_id, entry_id, topic, place, original, start, end,
                                 statement, material, priority, parsed,
                                 negated, bool(_UNCERTAIN.search(original)),
                                 secondary, _key(entry, topic, place, statement, body_fingerprint)))
    return tuple(facts)


def fact_groups(facts):
    """Group exact compatible wording for presentation; preserve every fact ID."""
    groups = {}
    for fact in facts:
        groups.setdefault(fact.normalized_key, []).append(fact)
    return tuple(tuple(group) for group in groups.values())
