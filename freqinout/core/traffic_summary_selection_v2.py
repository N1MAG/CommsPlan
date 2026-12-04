"""Frozen fact policy 2: assertion policy 1 plus source-scoped alert context."""
from dataclasses import replace
import re
from freqinout.core import traffic_summary_selection_v1 as old
from freqinout.core.traffic_summary_alert_rollups_v2 import advisory_rollups

SELECTION_POLICY_VERSION=2
FactUnit=old.FactUnit
FactLedger=old.FactLedger
selection_accounting=old.selection_accounting
filter_fact_ledger=old.filter_fact_ledger
_ALERT_PHRASE=re.compile(r'\b(?:heat|flood|winter(?: weather)?|wind|tornado|hurricane|tropical(?: storm)?|snow|blizzard)\s+(?:advisory|advisories|watch|watches|warning|warnings)\b',re.I)


def build_fact_ledger(snapshot,*,excluded_ids=(),cancelled=None):
    base=old.build_fact_ledger(snapshot,excluded_ids=excluded_ids,cancelled=cancelled)
    included=set(base.entry_ids)
    entries=[e for e in snapshot.entries if e.message_id in included]
    units=[u for u in base.units if u.kind!='advisory']
    covered=set()
    for alert in advisory_rollups(entries,base.facts):
        units.append(FactUnit(old._hash(('advisory-v2',alert['key'],alert['entry_ids'])),
            alert['topic'],alert['place'],alert['statement'],alert['entry_ids'],(),True,1,True,False,
            (),'advisory',alert['fact_ids']))
        covered.update(alert['entry_ids'])
    by_entry={}
    for f in base.facts:by_entry.setdefault(f['entry_id'],[]).append(f)
    for e in entries:
        facts=by_entry.get(e.message_id,())
        if e.message_id in covered or not facts or any(f['material'] for f in facts):continue
        text=e.body_text or e.excerpt
        if not _ALERT_PHRASE.search(text):continue
        # An ambiguous alert is quoted, not assigned every place in the message.
        # Cancellation/negation remains literal; no active warning is invented.
        units.append(FactUnit(old._hash(('advisory-source',e.message_id,text)),
            'Weather','Unknown area','Reported weather context: '+text,(e.message_id,),(),True,1,False,False,
            (),'advisory',tuple(f['fact_id'] for f in facts)))
    if len(units)>100000:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Too many fact candidates; narrow the period or filters. No partial report was generated.')
    positions={f['fact_id']:f['start'] for f in base.facts}
    units.sort(key=lambda u:(not u.mandatory,-u.priority,old.TOPIC_TAXONOMY.index(u.topic) if u.topic in old.TOPIC_TAXONOMY else 99,u.place,u.entry_ids,min((positions[f] for f in u.fact_ids),default=0),u.unit_id))
    included=set(base.entry_ids)
    return replace(base,policy_version=2,units=tuple(units),evidence_refs=tuple((e,r) for e,r in base.evidence_refs if e in included))


def fact_ledger_from_dict(data):
    if data.get('policy_version')!=2:raise ValueError('Unsupported fact policy 2')
    ledger=old.fact_ledger_from_dict(dict(data,policy_version=1))
    return replace(ledger,policy_version=2)
