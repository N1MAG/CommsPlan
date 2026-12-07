"""Narrative-first policy 1: known developments stay in the main brief.

This policy is pinned to schema 5. Source detail supplements a substantive
narrative; a duration target never replaces developments with count-only notices.
"""
from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
import re

from freqinout.core.traffic_summary_narrative_facts_v1 import narrative_for_entry
from freqinout.core.traffic_summary_selection_v2 import (
    fact_ledger_from_dict, filter_fact_ledger, selection_accounting,
)
from freqinout.core.traffic_summary_brief_v4 import (
    BriefResult, _header, _safe, _source_lines,
)
from freqinout.core.traffic_airtime import estimate_airtime_seconds
from freqinout.core.traffic_report_privacy import public_report_text

NARRATIVE_POLICY_VERSION = 1


def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def build_narrative_ledger(snapshot, *, cancelled=None):
    facts=fact_ledger_from_dict(snapshot.fact_ledger)
    from freqinout.core.impact_report_policy import enabled as impact_enabled, build_frames
    if impact_enabled(snapshot):return build_frames(snapshot,facts,cancelled=cancelled)
    from freqinout.core.operator_report_policy import enabled, frames_for_report
    if enabled(snapshot):
        return frames_for_report(snapshot, facts, cancelled=cancelled)
    by_entry={}
    for unit in facts.units:
        if unit.mandatory and unit.kind!='advisory':
            for entry_id in unit.entry_ids:by_entry.setdefault(entry_id,[]).append(unit)
    spans_by_fact={f['fact_id']:(f['entry_id'],f['start'],f['end']) for f in facts.facts}
    facts_by_entry={}
    for fact in facts.facts:facts_by_entry.setdefault(fact['entry_id'],{})[fact['fact_id']]=fact
    topics=dict(facts.entry_topics);frames=[]
    for entry in snapshot.entries:
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Narrative preparation cancelled')
        units=by_entry.get(entry.message_id)
        # Opt-in report-first snapshots retain short literal forecast context
        # even when the material-fact extractor recognizes only its impact.
        # Historical snapshots without this versioned flag retain their prose.
        report_first = (snapshot.item_diagnostics.get('report_preview_v1') or {}).get('policy_version') == 1
        raw = entry.body_text or entry.excerpt
        preview_weather = (report_first and topics[entry.message_id] == 'Weather'
            and len(raw) <= 600 and bool(re.search(r'\b(?:forecast|winter storm warning|snow advisory|weather advisory)\b', raw, re.I))
            and not any(u.kind == 'advisory' and entry.message_id in u.entry_ids for u in facts.units))
        if not units and not preview_weather:continue
        units = units or ()
        candidate=narrative_for_entry(entry)
        spans=tuple((entry.message_id,a,b) for a,b in candidate.spans)
        text=candidate.text
        if not text:
            labels=', '.join(dict.fromkeys(k.replace('_',' ')+' '+v for u in units for e,k,v in u.source_fields))
            text=f'Source reports {labels or "a material concern"}; no incident narrative was retained.'
        # Parsed material clauses already carry their necessary linked qualifiers;
        # omit unrelated routine prose without using a first-sentence fallback.
        if not preview_weather and not candidate.reason.startswith('Condensed') and all(u.parsed and u.kind=='assertion' and u.fact_ids for u in units):
            source_facts=facts_by_entry.get(entry.message_id,{})
            relevant=sorted({fid for u in units for fid in u.fact_ids if fid in source_facts},key=lambda fid:source_facts[fid]['start'])
            if relevant:
                text=' '.join(source_facts[fid]['statement'].rstrip('.')+'.' for fid in relevant)
                spans=tuple(spans_by_fact[fid] for fid in relevant)
        if topics[entry.message_id]=='Medical' and len(entry.body_text or entry.excerpt)<160 and any(k=='medical' and str(v).lower()=='red' for k,v in entry.sector_status) and not re.search(r'\b(?:medical|health|disease|outbreak|illness|death|deceased|hospital|leak|injur\w*|epidemic|evac\w*)\b',entry.body_text or entry.excerpt,re.I):
            area=', '.join(entry.event_places) or 'an unspecified location'
            text=f'A separate medical RED alert referenced {area}, but no interpretable incident detail was retained.'
        place=', '.join(entry.event_places)
        aliases={'NM':'New Mexico','NV':'Nevada'}
        if place and ',' not in place and place.casefold() not in text.casefold() and aliases.get(place,'\0').casefold() not in text.casefold():text=place+' — '+text
        frames.append({'topic':topics[entry.message_id],'text':text,'entry_ids':(entry.message_id,),
            'unit_ids':tuple(u.unit_id for u in units),'source_spans':spans,
            'source_detail':not candidate.complete or not entry.body_complete,'reason':candidate.reason,'kind':'reported'})
    # Condense literal repeated payloads for presentation only. Source records,
    # event times and independence remain separate; no incident is associated.
    if snapshot.scope.traffic_mode=='normal':
        grouped={};ordered=[];lookup={e.message_id:e for e in snapshot.entries}
        for frame in frames:
            entry=lookup[frame['entry_ids'][0]]
            raw=re.sub(r'\s+',' ',entry.body_text or entry.excerpt).strip()
            key=(frame['topic'],frame['text'],raw,entry.from_call,entry.event_places,entry.traffic_context)
            if len(raw)<160 or not entry.event_places or key not in grouped:
                ordered.append(frame)
                if len(raw)>=160 and entry.event_places:grouped[key]=frame
                continue
            first=grouped[key]
            first.setdefault('base_text',first['text'])
            first['text']='Repeated messages carried the same wording: '+first['base_text']
            first['kind']='repeated_claim'
            first['entry_ids']+=frame['entry_ids']
            first['unit_ids']=tuple(dict.fromkeys((*first['unit_ids'],*frame['unit_ids'])))
            first['source_spans']+=frame['source_spans']
            first['source_detail'] |= frame['source_detail']
            first['reason']='Literal repeated payload; incident linkage and independent confirmation are not established.'
        frames=ordered
    advisory_segments=[]
    for unit in facts.units:
        if unit.mandatory and unit.kind=='advisory':
            advisory_segments.append({'text':_forecast_sentence(unit.statement),'statement':unit.statement,'entry_ids':unit.entry_ids,
                'unit_ids':(unit.unit_id,),'source_spans':tuple(spans_by_fact[fid] for fid in unit.support_fact_ids),'source_detail':not unit.parsed})
    if advisory_segments:
        weather_text,weather_detail=_weather_summary(advisory_segments)
        frames.append({'topic':'Weather','text':weather_text,
            'entry_ids':tuple(dict.fromkeys(e for p in advisory_segments for e in p['entry_ids'])),
            'unit_ids':tuple(u for p in advisory_segments for u in p['unit_ids']),
            'source_spans':tuple(s for p in advisory_segments for s in p['source_spans']),
            'segments':tuple(advisory_segments),'source_detail':weather_detail or any(p['source_detail'] for p in advisory_segments),
            'reason':'Source-linked forecast context; not observed impact.','kind':'forecast'})
    order={entry.message_id:n for n,entry in enumerate(snapshot.entries)}
    # Source-critical findings precede ordinary developments; topic remains the
    # canonical CP topic, never a replacement taxonomy or a truth assessment.
    critical=set(facts.critical_entry_ids)
    frames.sort(key=lambda f:(not bool(set(f['entry_ids'])&critical),f['topic'],min(order[e] for e in f['entry_ids'])))
    for n,frame in enumerate(frames,1):frame['finding_id']=f'F{n:03d}'
    return {'policy_version':NARRATIVE_POLICY_VERSION,'source_hash':facts.snapshot_hash,
            'frames':tuple(frames)}


def _forecast_sentence(statement):
    match=re.fullmatch(r'(.+?) (advisory|watch|warning) \(forecast\); ([^;]+)(?:; (.+))?\.',statement)
    if not match:
        if statement.startswith('Reported weather context: '):
            raw=statement.removeprefix('Reported weather context: ')
            parts=[]
            for part in re.split(r'\|{2,}|\r\n|\r|\n',raw):
                part=part.strip()
                if not part or re.fullmatch(r'[12][A-Z]{7}',part):continue
                if re.fullmatch(r'(?:[A-Z]{2}\s*-\s*)?NWS[^:]+:',part,re.I):continue
                if re.fullmatch(r'more info:\s*https?://\S+',part,re.I):continue
                parts.append(part)
            words={'EXTREME','HEAT','WATCH','WARNING','ADVISORY','WARNINGS','ADVISORIES','REMAINS','EFFECT','FROM','THROUGH','UNTIL','FOR','OF','AND','ALONG','FLOOD','FLOODING','AFFECTING','CONTINUES','FOLLOWING','RIVERS','INCLUDING','PORTIONS'}
            text=' '.join(parts)
            text=re.sub(r'\b[A-Z]+\b',lambda m:m[0].lower() if m[0] in words else m[0],text)
            for day in ('monday','tuesday','wednesday','thursday','friday','saturday','sunday'):
                text=re.sub(r'\b'+day+r'\b',day.title(),text,flags=re.I)
            return 'Additional forecast bulletin: '+text
        return statement
    hazard,kind,area,window=match.groups()
    text=f'{hazard} {kind} forecast for {area}'
    if window:
        window=window.lower()
        for zone in ('utc','gmt','pst','pdt','mst','mdt','cst','cdt','est','edt'):
            window=re.sub(r'\b'+zone+r'\b',zone.upper(),window)
        for day in ('monday','tuesday','wednesday','thursday','friday','saturday','sunday','mon','tue','wed','thu','fri','sat','sun'):
            window=re.sub(r'\b'+day+r'\b',day.title(),window)
        text+=' '+window
    return text+'.'


def _weather_summary(segments):
    groups={};unscoped=[];detail=False
    for segment in segments:
        statement=segment['statement']
        match=re.fullmatch(r'(.+?) (advisory|watch|warning) \(forecast\); ([^;]+)(?:; (.+))?\.',statement)
        if not match:
            detail=True
            kinds=re.findall(r'\b((?:extreme\s+)?(?:heat|flood|wind|tropical(?: weather)?|winter(?: weather)?|snow|blizzard|tornado|hurricane))\s+(advisory|watch|warning)\b',statement,re.I)
            unscoped.extend((h.casefold(),k.casefold()) for h,k in kinds)
            continue
        hazard,kind,area,window=match.groups()
        if area=='Unknown area':
            detail=True;unscoped.append((hazard.casefold(),kind));continue
        group=groups.setdefault((hazard,area),{'kinds':[],'windows':[]})
        if kind not in group['kinds']:group['kinds'].append(kind)
        if window not in group['windows']:group['windows'].append(window)
    sentences=[];covered=set()
    for (hazard,area),group in groups.items():
        kinds='/'.join(group['kinds'])
        for k in group['kinds']:covered.add((hazard.casefold(),k))
        base=f'{hazard} {kinds} forecast for {area}'
        windows=group['windows']
        if len(windows)==1 and windows[0]:
            base=_forecast_sentence(f'{hazard} {group["kinds"][0]} (forecast); {area}; {windows[0]}.').rstrip('.')
            if len(group['kinds'])>1:base=base.replace(' '+group['kinds'][0]+' forecast',' '+kinds+' forecast',1)
        elif any(windows):detail=True
        sentences.append(base+'.')
    missing=tuple(dict.fromkeys(pair for pair in unscoped if pair not in covered))
    if missing:
        labels=', '.join(h+' '+k for h,k in missing)
        sentences.append('Additional forecast traffic reported '+labels+'; precise scope needs source review.')
    if detail:
        sentences.append('Full bulletin areas and validity windows remain in source detail.')
    return ' '.join(sentences),detail


def validate_narrative_ledger(snapshot):
    data=snapshot.narrative_ledger
    if not isinstance(data,dict) or data.get('policy_version')!=NARRATIVE_POLICY_VERSION:
        raise ValueError('Unsupported narrative policy')
    expected=build_narrative_ledger(snapshot)
    if _digest(data)!=_digest(expected):
        raise ValueError('Narrative wording or source links differ from their frozen source policy')
    return expected


def _population(snapshot, excluded_ids):
    ledger=filter_fact_ledger(fact_ledger_from_dict(snapshot.fact_ledger),excluded_ids)
    included=set(ledger.entry_ids)
    frames=[]
    for old in snapshot.narrative_ledger['frames']:
        ids=tuple(e for e in old['entry_ids'] if e in included)
        if not ids:continue
        frame=dict(old,entry_ids=ids,source_spans=tuple(tuple(s) for s in old['source_spans'] if s[0] in included))
        if old.get('base_text'):
            frame['text']=('Repeated messages carried the same wording: ' if len(ids)>1 else '')+old['base_text']
        if old.get('segments'):
            segments=[p for p in old['segments'] if set(p['entry_ids'])&included]
            frame['text'],frame['source_detail']=_weather_summary(segments)
            frame['source_detail'] |= any(p['source_detail'] for p in segments)
            frame['unit_ids']=tuple(u for p in segments for u in p['unit_ids'])
        frames.append(frame)
    return ledger,frames


def _top(snapshot,ledger,title):
    lines=_header(snapshot,ledger,title)
    start=lines.index('[COMPUTED COUNTS]');end=lines.index('[/COMPUTED COUNTS]')+1
    return lines[:start]+lines[end:]


def _frame_line(frame):
    text=re.sub(r'\s+',' ',public_report_text(frame['text'])).strip()
    return f'{_safe(frame["topic"])}: {text} [{frame["finding_id"]}]'


def _detail_part(snapshot,ledger,frame,entries,refs,index,target):
    lines=_top(snapshot,ledger,f'SOURCE DETAIL C{index}')
    lines+=['Received claims; unverified.',f'Original wording for {frame["finding_id"]}:']
    for entry_id in frame['entry_ids']:
        entry=entries[entry_id]
        lines+=_source_lines(f'{refs[entry_id]} / {entry.from_call or "Unknown reporter"}:')
        lines+=_source_lines(entry.body_text or entry.excerpt or 'No narrative retained.')
        if not entry.body_complete:lines+=_source_lines('Retained preview only; original source may contain more.')
    lines+=['[COMPUTED COUNTS]',f'Source finding: {frame["finding_id"]}; source references: '+','.join(refs[e] for e in frame['entry_ids'])+'.','[/COMPUTED COUNTS]',
            f'end report de {_safe(snapshot.station_callsign) or "Unknown"}']
    text='\n'.join(lines)+'\n'
    if estimate_airtime_seconds(text)>target:
        lines.insert(len(_top(snapshot,ledger,f'SOURCE DETAIL C{index}')),'EXTENDED — exceeds target: complete original source wording.')
        text='\n'.join(lines)+'\n'
    return text


def render_narrative_brief(snapshot,target_minutes=1.5,notes='',excluded_ids=(),coverage_mode='complete'):
    if target_minutes not in (1.5,3,5,10):raise ValueError('Choose Quick, 3, 5 or 10 minutes')
    if coverage_mode not in ('complete','overview'):raise ValueError('Choose a supported report coverage mode')
    ledger,frames=_population(snapshot,excluded_ids)
    refs=dict(ledger.evidence_refs);entries={e.message_id:e for e in snapshot.entries}
    detail_frames=[f for f in frames if f['source_detail']]
    parts=tuple(_detail_part(snapshot,ledger,f,entries,refs,n,target_minutes*60) for n,f in enumerate(detail_frames,1))
    lines=_top(snapshot,ledger,'TRAFFIC BRIEF')+['Received claims; unverified.','']
    if frames:
        lines.extend(_frame_line(f)+'\n' for f in frames)
    else:
        lines.append('No material developments could be extracted from the available traffic. This does not establish normal conditions.')
    if notes:lines+=['OPERATOR NOTES',*_source_lines(notes)]
    all_units={u.unit_id for u in ledger.units if u.mandatory}
    accounting=selection_accounting(ledger,all_units)
    lines+=['[COMPUTED COUNTS]',f'Items {ledger.item_count}; parent messages {ledger.source_message_count}; source-critical items {len(ledger.critical_entry_ids)}.',
        f'Context {snapshot.scope.traffic_mode}; context-excluded items {len(snapshot.context_exclusions)}.',
        f'Topic narratives: {len(frames)}; routine/unparsed source detail retained in Detailed.']
    if parts:
        names='C1' if len(parts)==1 else f'C1-C{len(parts)}'
        lines.append(f'Original source detail: {names}. The developments are summarized above; unresolved detail is not independently verified.')
    lines+=['[/COMPUTED COUNTS]',f'end report de {_safe(snapshot.station_callsign) or "Unknown"}']
    text='\n'.join(lines)+'\n'
    if estimate_airtime_seconds(text)>target_minutes*60:
        overhead='\n'.join(line for line in lines if not re.match(r'^[^:\n]+: .+ \[F\d+\]$',line))+'\n'
        reason='required scope, identity or operator-note overhead' if estimate_airtime_seconds(overhead)>target_minutes*60 else 'essential developments retained in the main narrative'
        lines.insert(len(_top(snapshot,ledger,'TRAFFIC BRIEF')),'EXTENDED — exceeds target: '+reason+'.')
        text='\n'.join(lines)+'\n'
    if sum(len(t.encode('utf-8')) for t in (text,*parts))>4*1024*1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Narrative and source detail exceed 4 MiB; narrow the period or filters')
    accounting.update(selected_unit_ids=tuple(sorted(all_units)),continuation_units=tuple((f'C{n}',u) for n,f in enumerate(detail_frames,1) for u in f['unit_ids']),
        target_seconds=target_minutes*60,coverage_mode=coverage_mode,narrative_frames=len(frames),source_detail_parts=len(parts))
    return BriefResult(text,parts,accounting,estimate_airtime_seconds(text))


def render_narrative_detailed(snapshot,notes='',excluded_ids=()):
    from freqinout.core.traffic_report_privacy import public_report_value
    ledger,frames=_population(snapshot,excluded_ids);refs=dict(ledger.evidence_refs)
    entries={e.message_id:e for e in snapshot.entries};topics=dict(ledger.entry_topics)
    lines=_header(snapshot,ledger,'DETAILED REPORT')
    lines.insert(lines.index('[/COMPUTED COUNTS]'),'Topic inventory: '+', '.join(f'{t} {n}' for t,n in ledger.topic_counts))
    lines+=['Complete available included evidence; source claims are not independently verified.','FINDING REFERENCES']
    lines += [f'- {f["finding_id"]} {_safe(f["topic"])}: '+', '.join(refs[e] for e in f['entry_ids']) for f in frames]
    for key in ledger.entry_ids:
        entry=entries[key];lines += ['',f'{_safe(topics[key])} [{refs[key]}]']
        for field,value in asdict(entry).items():
            if field=='body_text':continue
            if field=='source_refs':
                value=[ref for ref in value if not re.search(r'(?:^|:)\s*(?:/|~[/\\]|[A-Za-z]:[/\\])|/[^\s/\[\]]+/|\\',ref)]
            lines+=_source_lines(field+': '+json.dumps(public_report_value(value),ensure_ascii=False,sort_keys=True))
        lines+=['  Source text:',*_source_lines(entry.body_text or entry.excerpt or 'No stored narrative available.')]
        if not entry.body_complete:lines+=['  Stored preview; consult original for missing source content.']
    if notes:lines+=['OPERATOR NOTES',*_source_lines(notes)]
    lines += [f'end report de {_safe(snapshot.station_callsign) or "Unknown"}']
    text='\n'.join(lines)+'\n'
    if len(text.encode('utf-8'))>4*1024*1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Detailed report exceeds 4 MiB; narrow the period or filters')
    return text
