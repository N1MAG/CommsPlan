"""Source-scoped geography and conservative presentation-only consolidation.

These helpers do not infer incident location from an operator or a grid. They
are intended for new report policies; accepted frozen policies remain unchanged.
"""
from __future__ import annotations

import hashlib
import json
import re

from freqinout.core.intelligence_report_geography import reported_states
from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
from freqinout.core.report_claims import key as claim_key

_FIELD = re.compile(r'\b(?:STATE|ST)\s*(?:[:=]\s*|\[\s*)([A-Z]{2})\b', re.I)


def _states(values):
    if isinstance(values, str):
        values = (values,)
    return tuple(sorted({str(v).strip().upper() for v in (values or ())
                         if str(v).strip().upper() in STATE_TO_FEMA_REGION}))


def source_states(text, facet):
    """Use source geography and explicit fields, never roster or grid values."""
    facet = facet or {}
    values = list(_states(facet.get('states') or ()))
    values.extend(m.group(1) for m in _FIELD.finditer(str(text or '')))
    if facet.get('structured'):
        values.extend(reported_states(text))
    return _states(values)


def development_states(text, fallback=()):
    explicit = _states(reported_states(text))
    return explicit or _states(fallback)


def location_fields(states=(), nationwide=False):
    codes = _states(states)
    if nationwide:
        return {'location_key': 'nationwide', 'location_heading': 'US NATIONWIDE',
                'location_sort': (1, 0, '')}
    if not codes:
        return {'location_key': 'unknown', 'location_heading': 'OTHER / UNSPECIFIED AREAS',
                'location_sort': (2, 0, '')}
    regions = {STATE_TO_FEMA_REGION[code] for code in codes}
    name = ', '.join(codes)
    if len(regions) == 1:
        region = next(iter(regions))
        heading = f'REGION {int(region[1:])} / {name}'
        order = (0, int(region[1:]), name)
    else:
        heading = f'MULTIPLE REGIONS / {name}'
        order = (0, 99, name)
    return {'location_key': ('state:' if len(codes) == 1 else 'states:') + ','.join(codes),
            'location_heading': heading, 'location_sort': order}


def _stable(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=list)


def _union(left, right):
    return tuple(dict.fromkeys((*left, *right)))


def _claim(frame, entries):
    ids = tuple(frame.get('entry_ids') or ())
    spans = tuple(frame.get('source_spans') or ())
    exact = bool(ids) and {s[0] for s in spans} == set(ids)
    for mid, start, end in spans:
        entry = entries[mid]
        text = entry.body_text or entry.excerpt
        exact = exact and 0 <= start <= end <= len(text) and text[start:end] == frame['text']
    return {'text': frame['text'], 'entry_ids': ids, 'source_spans': spans, 'exact_span': exact}


def finalize_frames(frames, entries, cancelled=None):
    """Decorate frames and consolidate only fully matching simple source claims.

    Complex event frames stay separate. Identical ordered claim sets preserve
    support for each individual claim. Unknown locations never merge across different source sets.
    The first occurrence retains its order and text.
    """
    from freqinout.core.intelligence_event_condensation import _coverage_signature
    output = []
    by_key = {}
    for original in frames:
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Report cancelled')
        frame = dict(original)
        states = _states(frame.get('reported_states') or ())
        if 'reported_states' not in frame:
            # An explicitly empty scope is deliberate: a sibling bulletin item
            # may mention a state, but this development does not.
            states = _states((frame.get('location', ''),))
        identity = frame.get('event_identity') or ()
        nationwide = len(identity) > 2 and str(identity[2]).casefold() == 'us nationwide'
        frame.update(location_fields(states, nationwide=nationwide))
        frame['reported_states'] = states
        if frame.get('computed'):
            output.append(frame)
            continue
        # Existing event details may carry distinctions not visible in text.
        complex_frame = any(frame.get(field) for field in
                            ('source_claims', 'folded_claims', 'detail_claims'))
        if not complex_frame:
            frame['reported_conditions'] = tuple(
                {'entry_id': mid, 'color': frame.get('color', 'unknown'),
                 'priority': bool(frame.get('priority_report'))}
                for mid in frame.get('entry_ids', ()))
        claims = frame.get('claims') or ()
        claim_shape = tuple((claim_key(c['text']), _stable({k: v for k, v in c.items()
            if k not in ('text', 'entry_ids', 'source_spans', 'exact_span')})) for c in claims)
        semantics = tuple((field, _stable(frame.get(field))) for field in
                          ('kind', 'reason', 'coverage_summary', 'event_summary', 'concise_text'))
        support_guard = tuple(frame.get('entry_ids') or ()) if frame['location_key'] == 'unknown' else ()
        signature = (frame.get('partition'), frame.get('category'), frame.get('subcategory'),
                     claim_key(frame['text']),
                     frame['location_key'], _stable(identity), _stable(frame.get('event_window')),
                     _stable(_coverage_signature({**frame, 'color': 'unknown'}, entries)), support_guard,
                     bool(claims), claim_shape, semantics)
        if complex_frame or signature not in by_key:
            output.append(frame)
            if not complex_frame:
                by_key[signature] = frame
            continue
        target = by_key[signature]
        if claims:
            def source_records(values):
                return tuple({**c, 'entry_ids': tuple(c.get('entry_ids') or ()),
                              'source_spans': tuple(c.get('source_spans') or ()),
                              'exact_span': bool(c.get('exact_span', False)) and _claim(c, entries)['exact_span']} for c in values)
            prior_claims = target.get('source_claims') or source_records(target['claims'])
            target['source_claims'] = (*prior_claims, *source_records(claims))
            merged_claims = []
            for left, right in zip(target['claims'], claims):
                item = dict(left)
                for name in ('entry_ids', 'source_spans'):
                    if name in left or name in right:
                        item[name] = _union(left.get(name) or (), right.get(name) or ())
                if 'exact_span' in left or 'exact_span' in right:
                    item['exact_span'] = bool(left.get('exact_span')) and bool(right.get('exact_span'))
                merged_claims.append(item)
            target['claims'] = tuple(merged_claims)
        else:
            prior_claims = target.get('source_claims') or (_claim(target, entries),)
            target['source_claims'] = (*prior_claims, _claim(frame, entries))
        for name in ('entry_ids', 'unit_ids', 'source_spans'):
            target[name] = _union(target.get(name) or (), frame.get(name) or ())
        condition_records = list(target['reported_conditions'])
        for record in frame['reported_conditions']:
            if record not in condition_records:
                condition_records.append(record)
        target['reported_conditions'] = tuple(condition_records)
        ordered = ('red', 'yellow', 'green')
        colors = {record['color'] if record['color'] in ordered else 'unknown' for record in condition_records}
        known = [color for color in ordered if color in colors]
        target['reported_colors'] = tuple(known + (['unknown'] if 'unknown' in colors else []))
        target['priority_report'] = any(record['priority'] for record in condition_records)
        target['color'] = known[0] if len(known) == 1 else 'unknown'
        if len(known) > 1:
            target['condition_note'] = 'Reported conditions differ: ' + ' / '.join(c.title() for c in known) + ('; other sources unspecified.' if 'unknown' in colors else '.')
        elif known and 'unknown' in colors:
            target['condition_note'] = 'Reported condition: ' + known[0].title() + '; other sources unspecified.'
        else:
            target.pop('condition_note', None)
        target['source_detail'] = True
        target['essential'] = bool(target.get('essential') or frame.get('essential'))
        target['fact_key'] = hashlib.sha256(_stable((target['location_key'], target['text'],
            target.get('claims', ()), target['source_claims'], target['entry_ids'], target['unit_ids'], target['source_spans'],
            target['reported_conditions'], target.get('condition_note', ''))).encode()).hexdigest()
    return tuple(output)
