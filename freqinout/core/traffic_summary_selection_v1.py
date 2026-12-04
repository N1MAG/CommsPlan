# Frozen reporting policy 1. Add a new policy revision instead of rewriting accepted inputs.
"""Deterministic source-linked fact ledger; selection never changes source counts.

This module distinguishes known facts, structured source labels and unresolved
source spans. An unparsed span has unknown fact count, not a guessed single fact.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import json

TOPIC_TAXONOMY = ('Weather', 'Fire', 'Medical', 'Power', 'Water', 'Fuel', 'Food', 'Travel/Roads', 'Comms', 'Security', 'Shelter', 'Logistics', 'Infrastructure', 'General Intel')
from freqinout.core.traffic_summary_facts_v1 import extract_traffic_facts, primary_report_topic

SELECTION_POLICY_VERSION = 1
_SECTOR_TOPICS={'power':'Power','water':'Water','medical':'Medical','communications':'Comms',
    'internet':'Comms','travel':'Travel/Roads','food':'Food','fuel':'Fuel','crime':'Security',
    'civil_unrest':'Security','political':'Security'}


@dataclass(frozen=True)
class FactUnit:
    unit_id: str
    topic: str
    place: str
    statement: str
    entry_ids: tuple[str, ...]
    fact_ids: tuple[str, ...]
    mandatory: bool
    priority: int
    parsed: bool
    secondary: bool
    source_fields: tuple[tuple[str,str,str], ...] = ()
    kind: str = "assertion"
    support_fact_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class FactLedger:
    policy_version: int
    snapshot_hash: str
    source_message_count: int
    item_count: int
    topic_counts: tuple[tuple[str,int], ...]
    facts: tuple[dict, ...]
    units: tuple[FactUnit, ...]
    unresolved_spans: tuple[dict, ...]
    evidence_refs: tuple[tuple[str,str], ...]
    entry_ids: tuple[str, ...]
    entry_topics: tuple[tuple[str,str], ...]
    critical_entry_ids: tuple[str, ...]
    structured_evidence: tuple[tuple[str,str,str,str], ...]
    entry_parents: tuple[tuple[str,str], ...] = ()


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def build_fact_ledger(snapshot, *, excluded_ids=(), cancelled=None):
    excluded=set(excluded_ids)
    allowed={e.message_id for e in snapshot.entries}
    if excluded-allowed:
        raise ValueError('An excluded item is outside this snapshot')
    entries=[e for e in snapshot.entries if e.message_id not in excluded]
    entry_lookup={e.message_id:e for e in entries}
    if sum(len((e.body_text or e.excerpt).encode('utf-8')) for e in entries)>4*1024*1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Source evidence exceeds the 4 MiB report limit. Narrow the period or filters; no partial report was generated.')
    references={e.message_id:f'R{n:03d}' for n,e in enumerate(snapshot.entries,1)}
    facts=[];unresolved=[];structured=[];entry_topics=[];critical=[];groups={}
    for entry in entries:
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Fact preparation cancelled')
        primary=primary_report_topic(entry)
        if primary not in (*TOPIC_TAXONOMY,'Uncategorized'):
            raise ValueError('Fact extractor returned an unsupported primary topic')
        entry_topics.append((entry.message_id,primary))
        red_fields=[(k,str(v)) for k,v in entry.sector_status if str(v).lower() in {'red','critical','emergency'}]
        if entry.severity.lower() in {'critical','emergency','red'} or red_fields:
            critical.append(entry.message_id)
            if not red_fields:
                structured.append((entry.message_id,'severity',entry.severity,primary))
        for key,value in red_fields:
            if key=='overall_status':
                structured.append((entry.message_id,key,value,primary))
            else:
                structured.append((entry.message_id,key,value,_SECTOR_TOPICS.get(key,primary)))
        for fact in extract_traffic_facts(entry):
            data=asdict(fact)
            if fact.start<0 or fact.end<fact.start:
                raise ValueError('Text facts must have real source spans; structured evidence is separate')
            original=entry.body_text or entry.excerpt
            if original[fact.start:fact.end]!=fact.original:
                raise ValueError('Fact span does not reproduce the retained source')
            facts.append(data)
            if len(facts)>100000:
                from freqinout.core.traffic_summary import SummaryLimitError
                raise SummaryLimitError('Too many fact candidates. Narrow the period or filters; no partial report was generated.')
            if not fact.parsed:
                unresolved.append({'entry_id':entry.message_id,'start':fact.start,'end':fact.end,
                                   'potentially_critical':fact.material,'fact_count':'unknown'})
            # Presentation-only equivalence: source identities and refs stay distinct.
            key=(primary,fact.normalized_key)
            if key not in groups:
                groups[key]={'statement':fact.statement,'facts':[],'entry':entry,'place':fact.place,
                             'priority':fact.priority,'mandatory':False,'parsed':True,'secondary':True}
            group=groups[key]
            group['facts'].append(fact)
            group['priority']=max(group['priority'],fact.priority)
            group['mandatory'] |= bool(fact.material)
            group['parsed'] &= bool(fact.parsed)
            group['secondary'] &= bool(fact.secondary)
    structured_by_entry={}
    for record in structured:
        structured_by_entry.setdefault(record[0],[]).append(record)
    units=[]
    for (topic,key),group in groups.items():
        members=group['facts']
        ids=tuple(dict.fromkeys(f.entry_id for f in members))
        field_evidence=tuple((entry_id,field,value) for member_id in ids
                             for entry_id,field,value,field_topic in structured_by_entry.get(member_id,())
)
        units.append(FactUnit(_hash((topic,key,ids)),topic,group['place'],group['statement'],ids,
                              tuple(f.fact_id for f in members),group['mandatory'] or bool(field_evidence),group['priority'],
                              group['parsed'],group['secondary'],field_evidence))
    # Structured red fields without a text counterpart remain visible evidence.
    represented_fields={field for unit in units for field in unit.source_fields}
    for entry_id,field,value,topic in structured:
        if (entry_id,field,value) in represented_fields:
            continue
        entry=entry_lookup[entry_id]
        place=', '.join(entry.event_places) or entry.reported_state or 'Unknown'
        units.append(FactUnit(_hash(('field',entry_id,field,value)),topic,place,
            f'Source {field.replace("_"," ")} {value.upper()}',(entry_id,),(),True,3,True,False,((entry_id,field,value),)))
    from freqinout.core.traffic_summary_alert_rollups_v1 import advisory_rollups
    for alert in advisory_rollups(entries,facts):
        # Advisory context is essential, while raw unparsed details remain
        # independently deferred and available in Detailed. It is not an impact.
        units.append(FactUnit(_hash(('advisory',alert['key'],alert['entry_ids'])),
            alert['topic'],alert['place'],alert['statement'],alert['entry_ids'],(),True,1,True,False,
            (),"advisory",alert['fact_ids']))
    if len(units)>100000:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Too many material units. Narrow the period or filters; no partial report was generated.')
    positions={f['fact_id']:f['start'] for f in facts}
    units.sort(key=lambda u:(not u.mandatory,-u.priority,TOPIC_TAXONOMY.index(u.topic) if u.topic in TOPIC_TAXONOMY else 99,u.place,u.entry_ids,min((positions[f] for f in u.fact_ids),default=0),u.unit_id))
    counts=Counter(t for _,t in entry_topics)
    return FactLedger(SELECTION_POLICY_VERSION,snapshot.content_hash,
        len({e.parent_message_id or e.message_id for e in entries}),len(entries),tuple(sorted(counts.items())),
        tuple(facts),tuple(units),tuple(unresolved),tuple(references.items()),tuple(e.message_id for e in entries),
        tuple(entry_topics),tuple(critical),tuple(structured),
        tuple((e.message_id,e.parent_message_id or e.message_id) for e in entries))


def selection_accounting(ledger, selected_unit_ids):
    selected=set(selected_unit_ids)
    valid={u.unit_id for u in ledger.units}
    if selected-valid:
        raise ValueError('Selection contains an unknown fact unit')
    all_for={e:set() for e in ledger.entry_ids};chosen_for={e:set() for e in ledger.entry_ids}
    for unit in ledger.units:
        for entry_id in unit.entry_ids:
            all_for[entry_id].add(unit.unit_id)
            if unit.unit_id in selected:
                chosen_for[entry_id].add(unit.unit_id)
    represented=[];partial=[];deferred=[]
    for entry_id in ledger.entry_ids:
        # No-candidate routine/control records are represented by the protected
        # source/topic inventory; this never asserts normal real-world conditions.
        if not all_for[entry_id] or (chosen_for[entry_id] and chosen_for[entry_id]==all_for[entry_id]):
            represented.append(entry_id)
        elif chosen_for[entry_id]:
            partial.append(entry_id)
        else:
            deferred.append(entry_id)
    topics=dict(ledger.entry_topics)
    excluded_units=[u for u in ledger.units if u.unit_id not in selected]
    critical=set(ledger.critical_entry_ids)
    missing_critical=tuple(sorted(critical & set((*partial,*deferred))))
    return {'represented':tuple(represented),'partial':tuple(partial),'deferred':tuple(deferred),
        'deferred_by_topic':dict(sorted(Counter(topics[e] for e in (*partial,*deferred)).items())),
        'deferred_known_facts':sum(len(u.fact_ids) for u in excluded_units if u.parsed),
        'deferred_unresolved_spans':sum(len(u.fact_ids) for u in excluded_units if not u.parsed),
        'deferred_critical_entries':missing_critical,
        'deferred_mandatory_units':tuple(u.unit_id for u in excluded_units if u.mandatory),
        'inventory_only_entries':tuple(e for e in ledger.entry_ids if not all_for[e])}


def fact_ledger_from_dict(data):
    """Load versioned editorial evidence without rerunning future extraction rules."""
    if not isinstance(data,dict) or data.get('policy_version')!=SELECTION_POLICY_VERSION:
        raise ValueError('Unsupported frozen fact policy')
    try:
        units=tuple(FactUnit(**{**u,'entry_ids':tuple(u['entry_ids']),'fact_ids':tuple(u['fact_ids']),
                               'source_fields':tuple(tuple(x) for x in u.get('source_fields',())),
                               'support_fact_ids':tuple(u.get('support_fact_ids',()))}) for u in data['units'])
        fields=dict(data,units=units)
        for key in ('topic_counts','evidence_refs','entry_topics','structured_evidence','entry_parents'):
            fields[key]=tuple(tuple(x) for x in fields[key])
        for key in ('facts','unresolved_spans','entry_ids','critical_entry_ids'):
            fields[key]=tuple(fields[key])
        ledger=FactLedger(**fields)
        ids=set(ledger.entry_ids)
        if len(ids)!=ledger.item_count or len({u.unit_id for u in units})!=len(units):
            raise ValueError('Frozen fact identities/counts are inconsistent')
        for mapping in (ledger.entry_topics,ledger.entry_parents,ledger.evidence_refs):
            if len(mapping)!=len(ids) or {x[0] for x in mapping}!=ids:
                raise ValueError('Frozen source inventory is incomplete')
        if ledger.source_message_count!=len({p for _,p in ledger.entry_parents}):
            raise ValueError('Frozen parent count is inconsistent')
        if dict(ledger.topic_counts)!=dict(Counter(t for _,t in ledger.entry_topics)) or len(dict(ledger.topic_counts))!=len(ledger.topic_counts):
            raise ValueError('Frozen topic counts are inconsistent')
        if any(t not in (*TOPIC_TAXONOMY,'Uncategorized') for _,t in ledger.entry_topics):
            raise ValueError('Unknown frozen topic')
        if len({r for _,r in ledger.evidence_refs})!=len(ids):
            raise ValueError('Duplicate frozen source reference')
        facts={f['fact_id']:f for f in ledger.facts}
        if len(facts)!=len(ledger.facts):raise ValueError('Duplicate frozen fact')
        for f in facts.values():
            if f['fact_id']!=_hash([f['entry_id'],f['start'],f['end'],f['original']]):
                raise ValueError('Frozen source fact identity is inconsistent')
            if f['entry_id'] not in ids or type(f['start']) is not int or type(f['end']) is not int or not 0<=f['start']<f['end']:
                raise ValueError('Invalid frozen source span')
            if any(type(f[k]) is not bool for k in ('material','parsed','secondary','negated','uncertain')):
                raise ValueError('Invalid frozen fact policy flags')
        structured=set(ledger.structured_evidence)
        if len(structured)!=len(ledger.structured_evidence) or any(e not in ids for e,k,v,t in structured):
            raise ValueError('Invalid frozen structured source evidence')
        critical={e for e,k,v,t in structured}
        if set(ledger.critical_entry_ids)!=critical or len(critical)!=len(ledger.critical_entry_ids):
            raise ValueError('Frozen critical inventory is inconsistent')
        used=[]
        for u in units:
            if any(type(v) is not bool for v in (u.mandatory,u.parsed,u.secondary)) or type(u.priority) is not int or not 0<=u.priority<=3:
                raise ValueError('Invalid frozen editorial policy flags')
            if not u.entry_ids or len(set(u.entry_ids))!=len(u.entry_ids) or set(u.entry_ids)-ids:
                raise ValueError('Frozen units contain unknown source entries')
            if any(f not in facts or facts[f]['entry_id'] not in u.entry_ids for f in u.fact_ids):
                raise ValueError('Frozen unit has a foreign fact')
            if any(e not in u.entry_ids or not any((e,k,v,t) in structured for t in (*TOPIC_TAXONOMY,'Uncategorized')) for e,k,v in u.source_fields):
                raise ValueError('Frozen unit has foreign source labels')
            if u.kind not in {'assertion','advisory'} or (u.kind=='advisory' and (not u.support_fact_ids or u.topic!='Weather' or u.fact_ids)):
                raise ValueError('Invalid frozen editorial unit kind')
            if any(f not in facts or facts[f]['entry_id'] not in u.entry_ids for f in u.support_fact_ids):
                raise ValueError('Frozen advisory has foreign supporting evidence')
            if u.mandatory != (any(facts[f]['material'] for f in u.fact_ids) or bool(u.source_fields) or u.kind=='advisory'):
                raise ValueError('Frozen mandatory coverage is inconsistent')
            used.extend(u.fact_ids)
        if len(used)!=len(facts) or set(used)!=set(facts):
            raise ValueError('Frozen fact coverage is incomplete or duplicated')
        unresolved={(f['entry_id'],f['start'],f['end'],f['material'],'unknown') for f in facts.values() if not f['parsed']}
        actual={(x['entry_id'],x['start'],x['end'],x['potentially_critical'],x['fact_count']) for x in ledger.unresolved_spans}
        if unresolved!=actual or len(actual)!=len(ledger.unresolved_spans):
            raise ValueError('Frozen unresolved source inventory is inconsistent')
    except (KeyError,TypeError,IndexError) as exc:
        raise ValueError('Malformed frozen fact evidence') from exc
    return ledger


def filter_fact_ledger(ledger,excluded_ids):
    excluded=set(excluded_ids)
    if excluded-set(ledger.entry_ids):
        raise ValueError('Excluded item is outside frozen fact evidence')
    ids=tuple(e for e in ledger.entry_ids if e not in excluded)
    facts=tuple(f for f in ledger.facts if f['entry_id'] not in excluded)
    fact_ids={f['fact_id'] for f in facts}
    facts_by_id={f['fact_id']:f for f in facts}
    units=[]
    for u in ledger.units:
        members=tuple(e for e in u.entry_ids if e not in excluded)
        if not members:continue
        remaining=tuple(facts_by_id[i] for i in u.fact_ids if i in facts_by_id)
        support=tuple(f for f in u.support_fact_ids if f in facts_by_id)
        fields=tuple(f for f in u.source_fields if f[0] not in excluded)
        representative=remaining[0] if remaining else None
        units.append(FactUnit(u.unit_id,u.topic,representative['place'] if representative else u.place,
            representative['statement'] if representative else u.statement,members,
            tuple(f for f in u.fact_ids if f in fact_ids),any(f['material'] for f in remaining) or bool(fields) or u.kind=='advisory',
            max((f['priority'] for f in remaining),default=3 if fields else 1 if u.kind=='advisory' else 0),
            all(f['parsed'] for f in remaining),bool(remaining) and all(f['secondary'] for f in remaining),fields,u.kind,support))
    topics=tuple((e,t) for e,t in ledger.entry_topics if e not in excluded)
    parents=tuple((e,p) for e,p in ledger.entry_parents if e not in excluded)
    return FactLedger(ledger.policy_version,ledger.snapshot_hash,len({p for _,p in parents}),len(ids),
        tuple(sorted(Counter(t for _,t in topics).items())),facts,tuple(units),
        tuple(s for s in ledger.unresolved_spans if s['entry_id'] not in excluded),
        tuple((e,r) for e,r in ledger.evidence_refs if e not in excluded),ids,topics,
        tuple(e for e in ledger.critical_entry_ids if e not in excluded),
        tuple(s for s in ledger.structured_evidence if s[0] not in excluded),parents)
