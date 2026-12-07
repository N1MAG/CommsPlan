"""Pure operator-specified segmentation of retained intelligence source text."""
from __future__ import annotations

import hashlib
import json
from itertools import islice

from freqinout.core.message_intelligence_items import (
    IntelligenceItem, PreparedIntelligence, TrafficContext, _GRID, _lines, _state,
)

_MAX_ITEMS = 200
_MAX_BYTES = 1024 * 1024


def manual_segmentation(prepared: PreparedIntelligence, spans, *, actor, reason) -> PreparedIntelligence:
    """Regroup complete source into reviewed spans without assigning traffic context.

    Offsets are Unicode character indices into the exact retained parent text.
    Whitespace may separate spans; all other raw characters must be included.
    The caller persists the actor, reason and operation history.
    """
    from freqinout.core.message_intelligence import collect_topic_evidence

    if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
        raise ValueError('Manual grouping requires an actor and reason')
    if not isinstance(prepared, PreparedIntelligence):
        raise TypeError('prepared must be PreparedIntelligence')
    text = prepared.text
    if len(text.encode('utf-8')) > _MAX_BYTES or not prepared.items or not all(i.body_complete for i in prepared.items):
        raise ValueError('Manual grouping requires a complete body no larger than 1 MiB')
    revision = hashlib.sha256(text.encode('utf-8')).hexdigest()
    if revision != prepared.parent_revision:
        raise ValueError('Prepared parent revision does not match retained text')
    try:
        segments = tuple(islice(iter(spans), _MAX_ITEMS + 1))
    except TypeError as exc:
        raise ValueError('Spans must be a sequence of offset pairs') from exc
    if not 1 <= len(segments) <= _MAX_ITEMS:
        raise ValueError('Choose between 1 and 200 spans')
    previous = 0
    validated = []
    for span in segments:
        if not isinstance(span, (tuple, list)) or len(span) != 2:
            raise ValueError('Each span must contain start and end offsets')
        start, end = span
        if type(start) is not int or type(end) is not int or start < previous or start < 0 or end <= start or end > len(text):
            raise ValueError('Spans must be ordered, non-overlapping and within the source text')
        if text[previous:start].strip():
            raise ValueError('Spans omit non-whitespace source text')
        if not text[start:end].strip():
            raise ValueError('A span must contain source content')
        validated.append((start, end))
        previous = end
    if text[previous:].strip():
        raise ValueError('Spans omit non-whitespace source text')

    context = TrafficContext('unknown', True, 'manual grouping requires context review', '')
    occurrences = {}
    items = []
    for ordinal, (start, end) in enumerate(validated, 1):
        raw = text[start:end]
        decoded = raw.replace('\\n', '\n')
        identity = json.dumps([prepared.parent_id, 'manual-grouping-v1', raw],
                              ensure_ascii=False, separators=(',', ':'))
        occurrence = occurrences.get(identity, 0)
        occurrences[identity] = occurrence + 1
        item_id = hashlib.sha256((identity + '\0' + str(occurrence)).encode('utf-8')).hexdigest()
        states = {_state(line) for _, _, line in _lines(decoded)} - {''}
        grids = {match.group(1).upper() for match in _GRID.finditer(decoded)}
        # A joined multi-place span must not promote one location as the event.
        ambiguous = len(states) > 1 or len(grids) > 1
        state = next(iter(states)) if len(states) == 1 and not ambiguous else ''
        grid = next(iter(grids)) if len(grids) == 1 and not ambiguous else ''
        evidence = collect_topic_evidence({'text': decoded})
        items.append(IntelligenceItem(
            item_id=item_id, parent_id=prepared.parent_id, parent_revision=revision,
            ordinal=ordinal, start=start, end=end, text=decoded, heading='',
            topics=tuple(evidence), topic_evidence=evidence,
            state=state, grid=grid, context=context, body_complete=True,
        ))
    return PreparedIntelligence(
        parent_id=prepared.parent_id, parent_revision=revision, text=text,
        items=tuple(items), is_bulletin=len(items) > 1,
        review_reason='operator grouping; review item contexts',
        parser_version=prepared.parser_version, context=context,
    )
