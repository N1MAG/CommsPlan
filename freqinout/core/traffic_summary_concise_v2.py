"""Concise presentation policy 2. Saved policy 1 is deliberately unchanged."""
from dataclasses import replace
import datetime as dt
import re

from freqinout.core.traffic_summary_concise import concise_brief as policy1
from freqinout.core.traffic_summary_weather_v2 import forecast_clause, quick_forecasts
from freqinout.core.traffic_report_privacy import public_report_text
from freqinout.core.traffic_airtime import estimate_airtime_seconds


def tighten(text):
    # Closed grammatical contractions: keep quantities, geography, modality and negation.
    for before,after in ((r'\bis open but slow going\b','open but slow'),
                         (r'\bare still closed\b','still closed'),
                         (r'\bwere reported in\b','reported in'),
                         (r'\bno injuries were reported\b','no injuries reported'),
                         (r'\bis washed out\b','washed out')):
        text=re.sub(before,after,text,flags=re.I)
    text=re.sub(r'\bbut the damage could have been much worse\b','',text,flags=re.I)
    text=re.sub(r'\bFlooding is over\.', 'Flooding ended;',text,flags=re.I)
    text=re.sub(r'\bThe ([A-Za-z]+) dam washed out',r'\1 Dam washed out',text)
    text=re.sub(r' +([.;])',r'\1',text)
    return text


def concise_brief(snapshot,canonical,*,target_minutes=1.5,excluded_ids=()):
    base=policy1(snapshot,canonical,target_minutes=target_minutes,excluded_ids=excluded_ids)
    from freqinout.core.traffic_summary_narrative_v1 import _population
    _,frames=_population(snapshot,excluded_ids)
    entries={e.message_id:e for e in snapshot.entries}
    forecasts={};qualifier_text={}
    incident=snapshot.schema_version==6 or (snapshot.schema_version==7 and snapshot.analyst_context.get('product')=='incident')
    if not incident:
        for frame in frames:
            if frame.get('kind')!='forecast':
                if frame.get('topic')=='Weather' and any(re.search(r'\b(?:advisory|watch|warning)\b[^.\n|]{0,80}\b(?:not|cancelled|expired)\b',entries[key].body_text or entries[key].excerpt,re.I) for key in frame['entry_ids']):
                    qualifier_text[frame['finding_id']]=' '.join(re.sub(r'\s+',' ',public_report_text(entries[key].body_text or entries[key].excerpt)) for key in frame['entry_ids'])
                continue
            clauses=[];seen=set();source_clauses=[]
            for key in frame['entry_ids']:
                clause=forecast_clause(entries[key].body_text or entries[key].excerpt)
                source_clauses.append(clause)
                # Presentation-only dedup of identical alert wording; never independent confirmation.
                wording=clause.brief if target_minutes < 3 and clause.brief else clause.text
                if not entries[key].body_complete:
                    wording='Stored preview: '+re.sub(r'\s+',' ',public_report_text(entries[key].body_text or entries[key].excerpt))
                if wording and wording.casefold() not in seen:clauses.append(wording);seen.add(wording.casefold())
            if target_minutes < 3 and all(entries[key].body_complete for key in frame['entry_ids']):
                clauses=quick_forecasts(source_clauses)
            forecasts[frame['finding_id']]='Forecasts: '+'. '.join(clauses)+'.'
    lines=[]
    for line in base.text.splitlines():
        if line.startswith('EXTENDED — exceeds target:'):continue
        start=dt.datetime.fromtimestamp(snapshot.scope.start_ts,dt.timezone.utc)
        end=dt.datetime.fromtimestamp(snapshot.scope.end_ts,dt.timezone.utc)
        if start.time()==dt.time() and end.time()==dt.time() and end>start and re.fullmatch(r'\d{2} [A-Z]{3} \d{4} \d{6}Z - \d{2} [A-Z]{3} \d{4} \d{6}Z',line):
            last=end-dt.timedelta(seconds=1)
            line=start.strftime('%d %b').upper()+'–'+last.strftime('%d %b %Y').upper()+' UTC (stored)' if start.year==last.year else start.strftime('%d %b %Y').upper()+'–'+last.strftime('%d %b %Y').upper()+' UTC (stored)'
        if line.startswith('Received claims; unverified.') and not incident:
            line='Received claims; unverified.'
        elif line.startswith('COVERAGE / LIMITATION — Other linked topics:'):
            continue  # Topic inventory is retained in Detailed, not transmitted as prose.
        elif line.startswith('TOPIC BRIEF / '):
            line=line.removeprefix('TOPIC BRIEF / ')+' brief'
        elif line.startswith('SOURCE DETAIL —'):
            ids=line.partition(';')[0]
            line=ids+'; sources, areas/times and unresolved detail.'
        else:
            match=re.fullmatch(r'([^:\n]+): (.+) \[(F\d+)\]',line)
            if match:
                body=forecasts.get(match[3],qualifier_text.get(match[3]))
                if body is None:
                    body=tighten(match[2])
                    body=body.replace('(source: ', '(')
                    # Many reporters stay linked by the finding reference in Detailed.
                    body=re.sub(r' \(source: [^()]*, [^()]*\)$',' (relayed sources)',body)
                line=f'{match[1]}: {body} [{match[3]}]'
        lines.append(line)
    text='\n'.join(lines)+'\n'
    if estimate_airtime_seconds(text)>target_minutes*60:
        marker=next(n for n,l in enumerate(lines) if l.startswith('COMMSPLAN-TRAFFIC-SUMMARY:'))
        lines.insert(marker+1,'EXTENDED — exceeds target: refine scope.')
        text='\n'.join(lines)+'\n'
    if sum(len(part.encode()) for part in (text,*base.continuations))>4*1024*1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Concise report and evidence exceed 4 MiB; narrow scope')
    return replace(base,text=text,airtime_seconds=estimate_airtime_seconds(text))
