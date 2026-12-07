"""Cache-only traffic context consumption; source parsing belongs to preparation."""
from __future__ import annotations

import json
from collections.abc import Mapping
from freqinout.core.message_intelligence_items import TrafficContext, intelligence_eligible, automation_eligible


def value(record, name, default=''):
    if isinstance(record, Mapping):
        return record.get(name, default)
    try:
        return record[name]
    except (TypeError, KeyError, IndexError):
        return getattr(record, name, default)


def intelligence_metadata(record):
    for current in (record, value(record,'payload',None), value(record,'source_metadata',None)):
        if current is None:
            continue
        raw = value(current,'intelligence',None) or value(current,'intelligence_json',None)
        if isinstance(raw,str):
            try:
                raw=json.loads(raw)
            except ValueError:
                continue
        if isinstance(raw,Mapping):
            return raw
        if isinstance(current,Mapping) and 'items_v1' in current:
            return current
    return {}


def item_context(item, overrides=None):
    raw=dict(item.get('context') or {})
    correction=(overrides or {}).get(item.get('item_id'))
    if correction:
        raw.update(kind=correction['kind'],conflicted=correction['kind']=='unknown',reason=correction['reason'])
    return TrafficContext(**{k:raw[k] for k in ('kind','conflicted','reason','exercise_id') if k in raw})


def eligible_prepared_items(record, *, exercise_mode=False, automation=False):
    """None means legacy/unindexed; empty tuple means indexed but no eligible item."""
    metadata=intelligence_metadata(record)
    entities = value(record, 'entities', {}) or value(record, 'entities_json', {})
    if isinstance(entities, str):
        try:
            entities = json.loads(entities)
        except ValueError:
            entities = {}
    if isinstance(entities, Mapping) and entities.get('report_text_eligible') is False:
        return ()
    prepared=metadata.get('items_v1')
    if not isinstance(prepared,Mapping):
        return None
    from freqinout.core.intelligence_receipts import contains_rrsr
    if metadata.get('contains_rrsr_receipt') or contains_rrsr(prepared.get('text'), value(record,'body_preview'), value(record,'subject')):
        return ()
    result=[]
    for item in prepared.get('items',()):
        if contains_rrsr(item.get('text')):
            continue
        ctx=item_context(item,metadata.get('operator_item_contexts'))
        allowed=automation_eligible(ctx) if automation else intelligence_eligible(ctx,exercise_mode=exercise_mode)
        if allowed and item.get('body_complete',False):
            result.append({**item,'context': {'kind':ctx.kind,'conflicted':ctx.conflicted,'reason':ctx.reason,'exercise_id':ctx.exercise_id}})
    return tuple(result)


def source_context_from_metadata(metadata):
    if not isinstance(metadata, Mapping):
        return ''
    raw=metadata.get('traffic_context') or metadata.get('traffic_context_kind')
    if isinstance(raw, Mapping):
        raw=raw.get('kind')
    if raw in {'real','exercise','test','unknown'}:
        return raw
    flag=metadata.get('exercise_flag')
    return 'exercise' if flag is True or str(flag).lower() in {'1','true','yes'} else ''


def compact_intelligence_metadata(metadata):
    """Keep full bodies in item storage, bounded previews in canonical/UI rows.

    Writer signatures use this same deterministic representation. Preparation
    caches request/normal-status signals before truncating display previews.
    """
    result=dict(metadata)
    prepared=metadata.get('items_v1')
    if not isinstance(prepared,Mapping):
        return result
    from freqinout.core.traffic_actionability import _REQUEST_RE, _GREEN_RE
    compact={k:v for k,v in prepared.items() if k != 'text'}
    items=[]
    for original in prepared.get('items',()):
        item=dict(original)
        text=item.get('text','')
        item.setdefault('request_signal',bool(_REQUEST_RE.search(text)))
        item.setdefault('green_signal',bool(_GREEN_RE.search(text)))
        item['text']=text[:1200]
        item['display_preview']=len(text)>1200 or bool(item.get('display_preview'))
        items.append(item)
    compact['items']=items
    result['items_v1']=compact
    return result
