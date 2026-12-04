"""Pure, conservative bulletin item and traffic-context preparation.

Offsets are Python Unicode character offsets into the original input, exclusive at
end. No source text, overrides, or report state are persisted here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Mapping

PARSER_VERSION = 1
_MAX_BYTES = 1024 * 1024
_MAX_ITEMS = 200


@dataclass(frozen=True)
class TrafficContext:
    kind: str = 'unknown'
    conflicted: bool = False
    reason: str = 'unmarked'
    exercise_id: str = ''


@dataclass(frozen=True)
class IntelligenceItem:
    item_id: str
    parent_id: str
    parent_revision: str
    ordinal: int
    start: int
    end: int
    text: str
    heading: str
    topics: tuple[str, ...]
    topic_evidence: Mapping[str, tuple[str, ...]]
    state: str
    grid: str
    context: TrafficContext
    body_complete: bool


@dataclass(frozen=True)
class PreparedIntelligence:
    parent_id: str
    parent_revision: str
    text: str
    items: tuple[IntelligenceItem, ...]
    is_bulletin: bool
    review_reason: str
    parser_version: int
    context: TrafficContext


# Context markers are assertions, not ordinary uses of the words exercise/test.
_EXERCISE = re.compile(
    r'\b(?:THIS IS (?:AN? )?(?:EXERCISE|EXERCIZE|DRILL)|'
    r'(?:EXERCISE|EXERCIZE)(?:\s*[,/:;-]\s*|\s+)(?:EXERCISE|EXERCIZE)|'
    r'(?:EXERCISE|EXERCIZE)\s+(?:MESSAGE|TRAFFIC|ONLY|DRILL)|'
    r'DRILL\s+(?:MESSAGE|TRAFFIC|ONLY)|FOR (?:EXERCISE|EXERCIZE) PURPOSES ONLY|'
    r'SIMULATED EMERGENCY|STARTEX|ENDEX)\b|'
    r'(?m:^[ \t]*[*#=~_-]*[ \t]*(?:EXERCISE|EXERCIZE)[ \t]*[*#=~_-]*[ \t]*$)', re.I)
_TEST = re.compile(r'\b(?:THIS IS (?:A )?TEST|TEST\s+(?:MESSAGE|TRAFFIC|ONLY|DEMO)|TEST\s*[,/:;-]\s*TEST)\b|(?m:^[ \t]*[*#=~_-]*[ \t]*TEST[ \t]*[*#=~_-]*[ \t]*$)', re.I)
_REAL = re.compile(r'\b(?:REAL[ -]WORLD|NO[ -]DUFF|THIS IS (?:A )?REAL (?:EVENT|EMERGENCY))\b', re.I)
_NEGATED = re.compile(r"\b(?:NOT|NO|NEITHER|NEVER|NOT AN?|NO LONGER)(?:\s|['\"“”‘’:])+$", re.I)


def _present(pattern, text):
    return any(not _NEGATED.search(text[max(0, m.start() - 24):m.start()])
               for m in pattern.finditer(text))


def classify_traffic_context(text, *, source_context='', exercise_id=''):
    if source_context not in ('', 'real', 'exercise', 'test', 'unknown'):
        raise ValueError('source_context must be real, exercise, test, unknown or empty')
    text = str(text or '')
    found = {kind for kind, pattern in (('exercise', _EXERCISE), ('test', _TEST), ('real', _REAL))
             if _present(pattern, text)}
    source = source_context if source_context not in ('', 'unknown') else None
    if source:
        found.add(source)
    if len(found) > 1:
        return TrafficContext('unknown', True, 'conflicting context assertions', '')
    if not found:
        return TrafficContext()
    kind = found.pop()
    return TrafficContext(kind, False, 'explicit context assertion', str(exercise_id or '') if kind == 'exercise' else '')


def intelligence_eligible(context, *, exercise_mode=False):
    if context.conflicted:
        return False
    return context.kind == 'exercise' if exercise_mode else context.kind in ('real', 'unknown')


def automation_eligible(context):
    return not context.conflicted and context.kind in ('real', 'unknown')


_STATES = frozenset('AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC'.split())
_STATE_NAMES = {'ALABAMA':'AL','ALASKA':'AK','ARIZONA':'AZ','ARKANSAS':'AR','CALIFORNIA':'CA','COLORADO':'CO','CONNECTICUT':'CT','DELAWARE':'DE','FLORIDA':'FL','GEORGIA':'GA','HAWAII':'HI','IDAHO':'ID','ILLINOIS':'IL','INDIANA':'IN','IOWA':'IA','KANSAS':'KS','KENTUCKY':'KY','LOUISIANA':'LA','MAINE':'ME','MARYLAND':'MD','MASSACHUSETTS':'MA','MICHIGAN':'MI','MINNESOTA':'MN','MISSISSIPPI':'MS','MISSOURI':'MO','MONTANA':'MT','NEBRASKA':'NE','NEVADA':'NV','NEW HAMPSHIRE':'NH','NEW JERSEY':'NJ','NEW MEXICO':'NM','NEW YORK':'NY','NORTH CAROLINA':'NC','NORTH DAKOTA':'ND','OHIO':'OH','OKLAHOMA':'OK','OREGON':'OR','PENNSYLVANIA':'PA','RHODE ISLAND':'RI','SOUTH CAROLINA':'SC','SOUTH DAKOTA':'SD','TENNESSEE':'TN','TEXAS':'TX','UTAH':'UT','VERMONT':'VT','VIRGINIA':'VA','WASHINGTON':'WA','WEST VIRGINIA':'WV','WISCONSIN':'WI','WYOMING':'WY'}
_STATE_LABEL = re.compile(r'^(?:\s*(?:[-*•]|\d+[.)])\s*)?(?:STATE\s*:\s*)?([A-Z]{2}|'+ '|'.join(sorted(_STATE_NAMES, key=len, reverse=True)) +r')\s*[:\-–—]', re.I)
_GRID = re.compile(r'\b(?:GRID(?:\s+SQUARE)?\s*[:=]?\s*)([A-R]{2}\d{2}(?:[A-X]{2})?)\b', re.I)
_DIGEST = re.compile(r'\b(?:DIGEST|BULLETIN|NEWSLETTER|ROUNDUP|(?:WEEKLY|DAILY)\s+BRIEFING|NEWS\s+BRIEFS|MULTI[ -]ITEM)\b', re.I)
_CATEGORY = re.compile(r'^\s*(?!(?:L\d{1,3}|STATE|GRID|SUBJECT|FROM|TO|DATE|TIME)\s*:)[A-Z][A-Z /&-]{2,39}:\s*(?:\S.*)?$')
_BULLET = re.compile(r'^\s*(?:[-*•]\s+|\d+[.)]\s+)(?=\S)')
_FIELD = re.compile(r'(?m)^L\d{1,3},')
_LINE_BREAK = re.compile(r'\r\n|\r|\n|\\n')


def _state(text):
    m = _STATE_LABEL.match(text)
    if not m:
        return ''
    value = m.group(1).upper()
    return value if value in _STATES else _STATE_NAMES.get(value, '')


def _lines(text, start=0, end=None):
    end = len(text) if end is None else end
    pos = start
    for match in _LINE_BREAK.finditer(text, start, end):
        yield pos, match.start(), text[pos:match.start()]
        pos = match.end()
    yield pos, end, text[pos:end]


def _content_region(text):
    """Use the longest FLMsg custom field, avoiding its short metadata fields."""
    fields = list(_FIELD.finditer(text))
    if not fields:
        return 0, len(text)
    regions = []
    for i, match in enumerate(fields):
        end = fields[i + 1].start() if i + 1 < len(fields) else len(text)
        regions.append((match.end(), end))
    return max(regions, key=lambda x: x[1] - x[0])


def _split(text, subject):
    start, end = _content_region(text)
    lines = list(_lines(text, start, end))
    # Category sections require an explicit digest; form metadata is excluded.
    digest = bool(_DIGEST.search(subject) or any(_DIGEST.search(line) for _, _, line in lines[:3]))
    candidates = [(a, b, line) for a, b, line in lines
                  if _state(line) or _BULLET.match(line) or (digest and _CATEGORY.match(line) and not _DIGEST.search(line))]
    if not digest:
        states = {_state(line) for _, _, line in candidates if _state(line)}
        if len(candidates) < 3 or len(states) < 3:
            return None
        candidates = [x for x in candidates if _state(x[2])]
    if len(candidates) < 3:
        return None
    header = text[start:candidates[0][0]].strip().replace('\\n', '\n')
    spans = []
    for i, (a, _, _) in enumerate(candidates):
        b = candidates[i + 1][0] if i + 1 < len(candidates) else end
        while b > a:
            if text[b - 1] in '\r\n \t':
                b -= 1
            elif b - a >= 2 and text[b - 2:b] == '\\n':
                b -= 2
            else:
                break
        if b > a:
            spans.append((a, b))
    return header, spans


def prepare_intelligence_items(parent_id, text, *, subject='', source_context='', exercise_id='', body_complete=True):
    from freqinout.core.message_intelligence import collect_topic_evidence

    if not isinstance(text, str):
        raise TypeError('text must be a string')
    parent_id = str(parent_id)
    revision = hashlib.sha256(text.encode('utf-8')).hexdigest()
    # Validate the source flag even if input cannot be split.
    classify_traffic_context('', source_context=source_context)
    too_large = len(text.encode('utf-8')) > _MAX_BYTES
    split = None if too_large or not body_complete else _split(text, subject)
    reason = 'input exceeds 1 MiB' if too_large else 'incomplete body' if not body_complete else ''
    if split and len(split[1]) > _MAX_ITEMS:
        split, reason = None, 'more than 200 bulletin items'
    if not split:
        header, spans = '', [(0, len(text))]
    else:
        header, spans = split
    heading = '\n'.join(x for x in (str(subject or '').strip(), header) if x)
    inherited = classify_traffic_context(heading, source_context=source_context, exercise_id=exercise_id)
    occurrences, items = {}, []
    for ordinal, (a, b) in enumerate(spans, 1):
        raw = text[a:b]
        decoded = raw.replace('\\n', '\n')
        own = (TrafficContext('unknown', True, 'input too large to classify', '') if too_large else
               classify_traffic_context(decoded if split else heading + '\n' + decoded,
                                        source_context=source_context, exercise_id=exercise_id))
        # A real-world exception scoped to a child overrides inherited header only;
        # a contrary explicit source flag still conflicts in `own`.
        if split and own.kind == 'unknown' and not own.conflicted:
            context = inherited
        else:
            context = own
        if not body_complete:
            context = TrafficContext('unknown', True, 'incomplete body context', '')
        elif split and inherited.conflicted:
            context = inherited
        elif (split and inherited.kind in ('real', 'exercise', 'test')
              and own.kind in ('real', 'exercise', 'test') and inherited.kind != own.kind
              and not (inherited.kind in ('exercise', 'test') and own.kind == 'real')):
            context = TrafficContext('unknown', True, 'conflicting header and item contexts', '')
        identity = json.dumps([parent_id, raw, heading, dataclass_context(context)], ensure_ascii=False, separators=(',', ':'))
        occurrence = occurrences.get(identity, 0)
        occurrences[identity] = occurrence + 1
        item_id = hashlib.sha256((identity + '\0' + str(occurrence)).encode('utf-8')).hexdigest()
        grid_match = None if too_large else _GRID.search(decoded)
        evidence = {} if too_large else collect_topic_evidence({'text': decoded})
        topics = tuple(evidence)
        items.append(IntelligenceItem(item_id, parent_id, revision, ordinal, a, b, decoded, heading,
            topics, evidence, '' if too_large else _state(decoded),
            grid_match.group(1).upper() if grid_match else '', context, bool(body_complete)))
    contexts = {x.context.kind for x in items if x.context.kind != 'unknown'}
    if any(x.context.conflicted for x in items) or len(contexts) > 1:
        summary = TrafficContext('unknown', True, 'mixed or conflicting item contexts', '')
    elif len(contexts) == 1 and all(x.context.kind in contexts for x in items):
        summary = items[0].context
    else:
        summary = TrafficContext()
    return PreparedIntelligence(parent_id, revision, text, tuple(items), bool(split), reason, PARSER_VERSION, summary)


def dataclass_context(context):
    return [context.kind, context.conflicted, context.reason, context.exercise_id]
