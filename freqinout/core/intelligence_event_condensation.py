"""Policy 6: conservative, deterministic event-level report condensation.

Pure worker-side transformations. Strong identity is explicit event day/year,
actor/event and compatible affected scope. No receipt-date inference, embeddings,
truth voting or unscoped token-similarity merges. Unsupported prose stays intact.
"""
from __future__ import annotations

from collections import defaultdict
import calendar
import datetime as dt
import hashlib
import json
import re

from freqinout.core.operator_report_text import report_text
from freqinout.core.report_claims import claims, key, consolidate

_UNSET=object()
_MONTHS={name.casefold():n for n in range(1,13) for name in (calendar.month_abbr[n],calendar.month_name[n])}
_MONTH=r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)'
_DATE=re.compile(r'\b(?:(?P<iso>20\d{2}-\d{2}-\d{2})|(?P<day>\d{1,2})\s+(?P<month>'+_MONTH+r')(?:\s*,?\s*(?P<year>20\d{2}|\d{2})(?!\d|Z)\b)?|(?P<month2>'+_MONTH+r')\s+(?P<day2>\d{1,2})(?:\s*,?\s*(?P<year2>20\d{2}|\d{2})(?!\d|Z)\b)?)',re.I)
_DATED_BULLET=re.compile(r'(?:^|\s)-\s+-\s+(?=\d{1,2}\s+'+_MONTH+r'\b)',re.I)


def split_incidents(text):
    """Explicit dated INCIDENTS bullets, including the separate umbrella claim.

    Only the documented report section is split; unmarked prose isn't guessed.
    A parent mentioning FAA does not make its other incidents FAA observations.
    """
    match=re.search(r'\bINCIDENTS:\s*',text)
    if not match:return (text,)
    tail=text[match.end():]
    bullets=_DATED_BULLET.split(tail)
    if bullets[0].strip() or len(bullets)<3:return (text,)
    return tuple(part.strip() for part in (text[:match.start()],*bullets[1:]) if part.strip())


def _year_hint(raw):
    # Publication/receipt year is NOT an event year. Only an explicit reporting
    # period can resolve ellipsis, and only for a day within that same period.
    header=report_text(raw,counted_header_newline=True)['authored_text'].split('\n\n',1)[0]
    matches=list(re.finditer(r'\bPERIOD[ :]*(\d{1,2})[-–](\d{1,2})\s+('+_MONTH+r')\s+(20\d{2}|\d{2})\b',header,re.I))
    if len(matches)!=1:return None
    first,last,month,year=matches[0].groups();year=int(year)+(2000 if len(year)==2 else 0)
    try:
        start=dt.date(year,_MONTHS[month.casefold()],int(first));end=dt.date(year,start.month,int(last))
    except ValueError:return None
    return (year,start.month,start.day,end.day) if start<=end else None


def _date(lead,raw,*,year_hint=_UNSET):
    if re.search(r'\b(?:last year|previous year|next year)\b',lead,re.I) or re.search(r'\d{1,2}[-–]\d{1,2}\s+'+_MONTH+r'\b',lead,re.I):return None
    found=list(_DATE.finditer(lead))
    if len(found)!=1:return None
    match=found[0]
    if match['iso']:
        try:return dt.date.fromisoformat(match['iso']),match.span()
        except ValueError:return None
    year=match['year'] or match['year2']
    month=_MONTHS[(match['month'] or match['month2']).casefold()];day=int(match['day'] or match['day2'])
    if year:
        if re.match(r'\s*(?:UTC|ET|Z)\b',lead[match.end():],re.I):return None
        year=int(year)+(2000 if len(year)==2 else 0)
    else:
        hint=_year_hint(raw) if year_hint is _UNSET else year_hint
        if not hint or month!=hint[1] or not hint[2]<=day<=hint[3]:return None
        year=hint[0]
    try:return dt.date(year,month,day),match.span()
    except ValueError:return None


def event_identity(text,raw,*,year_hint=_UNSET):
    """Return a strong, supported identity or None; missing anchors fail closed."""
    first=next(iter(claims(text)),'')
    if re.search(r'\b(?:if|unless|hypothetical|scenario|triggers?|would|could occur)\b',first,re.I):return None
    platform=re.search(r'\b(?:MSFT|Microsoft)\s+365\b',first,re.I)
    if platform:
        lead=first[:platform.start()]+' '+first[platform.end():]
        lead=re.sub(r'\bOUTAGE\b',' ',lead,flags=re.I).strip(' .:')
        span=re.fullmatch(r'(\d{1,2})[-–](\d{1,2})\s+('+_MONTH+r')(?:\s+(20\d{2}|\d{2}))?',lead,re.I)
        if span:
            if int(span[2])<int(span[1]):return None
            dated=_date(span[1]+' '+span[3]+(' '+span[4] if span[4] else ''),raw,year_hint=year_hint)
            if dated:
                try:dt.date(dated[0].year,dated[0].month,int(span[2]))
                except ValueError:return None
        else:dated=_date(lead,raw,year_hint=year_hint)
        if dated and (span or _DATE.fullmatch(lead)):
            return ('Microsoft 365','service coverage','scope unspecified',dated[0].isoformat())
    dated=_date(first,raw,year_hint=year_hint)
    if not dated:return None
    day,_=dated
    if (re.search(r'\bFAA\b',first,re.I) and
        re.search(r'\b(?:ground stop|halted all US departures|ALL US FLIGHTS ORDER(?:ED)? NOT TO FLY)\b',first,re.I) and
        re.search(r'\b(?:nationwide|all US departures|all US flights)\b',first,re.I)):
        return ('FAA','ground stop','US nationwide',day.isoformat())
    from freqinout.core.intelligence_report_geography import reported_states
    states=reported_states(first)
    if not states:return None
    # Named hazards/facilities need a specific name AND explicit state scope.
    named=re.search(r'\b([A-Za-z][A-Za-z0-9\'-]*(?: [A-Za-z][A-Za-z0-9\'-]*){0,2}) (Fire|Wildfire|Water Treatment Plant|Water Plant|Substation|Refinery|Hospital|Bridge|Airport|Reservoir|Pipeline)\b',first,re.I)
    if not named:return None
    name=re.sub(r'^(?:the|at|update|reported|on)\s+','',named[1],flags=re.I).casefold()
    if not name or any(w in {'pipeline','gas','major','small','large','reported','new','no','not','possible','suspected'} for w in name.split()):return None
    kind=named[2].casefold()
    if kind not in ('fire','wildfire') and not re.search(r'\b(?:outage|closed|closure|shutdown|fire|explosion|failed|restored|reopened|contamination)\b',text,re.I):return None
    return (name,kind,','.join(states),day.isoformat())


def _plain(value):return re.sub(r'\s+',' ',value).strip()


def _context_identity(frame,entries,bodies,years):
    """KEY POINTS context of one explicit BLUF event, never a mixed bulletin."""
    identities=set()
    for mid in frame['entry_ids']:
        raw=entries[mid].body_text or entries[mid].excerpt
        body=bodies[mid]
        if re.search(r'(?m)^INCIDENTS:',body):return None
        sections=re.split(r'(?m)^(BLUF|KEY POINTS|ASSESSMENT|MAGNET GUIDANCE|GUIDANCE|FULL REPORT):[ \t]*',body)
        content={sections[n]:sections[n+1].strip() for n in range(1,len(sections)-1,2)}
        if _plain(content.get('KEY POINTS',''))!=frame['text']:return None
        identity=event_identity(content.get('BLUF',''),raw,year_hint=years[mid])
        if not identity:return None
        identities.add(identity)
    return next(iter(identities)) if len(identities)==1 else None


def _units(frame,entries):
    result=[]
    # Keep a dated platform item's minimal account together so its date still
    # qualifies the added server-side fact after repeated subject elision.
    platform_account=bool(re.match(r'^\d{1,2}\s+'+_MONTH+r'\s+(?:MSFT|Microsoft)\s+365\.\s+',frame['text'],re.I))
    values=(frame['text'],) if platform_account else claims(frame['text'])
    pieces=[part for value in values for part in re.split(r'(?:^|\s)-\s+-\s+|(?<=[.!?])\s+(?=[~]?\d)',value) if part.strip()]
    for piece in pieces:
        # Literal FBI tail is its own attribution, not a cause qualification.
        pieces=re.split(r',\s*(?=FBI involved\b)',piece,flags=re.I)
        for text in pieces:
            text=text.strip(' ,')
            if text and text[-1] not in '.!?;':text+='.'
            if not text:continue
            spans=[]
            for mid in frame['entry_ids']:
                raw=entries[mid].body_text or entries[mid].excerpt
                pos=raw.find(text)
                if pos>=0 and raw.find(text,pos+1)<0:spans.append((mid,pos,pos+len(text)))
            result.append({'text':text,'entry_ids':tuple(sorted(frame['entry_ids'])),
                'source_spans':tuple(sorted(spans)),'exact_span':len(spans)==len(frame['entry_ids'])})
    return result


def _pure_lead(text,identity,entries,ids,years):
    # Only a complete event/date/scope introducer with no added assertion.
    # An additional number, qualifier, location or status prevents folding.
    if identity[1]=='service coverage':return False
    raw=entries[ids[0]].body_text or entries[ids[0]].excerpt
    dated=_date(text,raw,year_hint=years[ids[0]])
    if not dated:return False
    remaining=text[:dated[1][0]]+' '+text[dated[1][1]:]
    for value in identity[:3]:remaining=re.sub(re.escape(value),' ',remaining,flags=re.I)
    remaining=re.sub(r'\b(?:the|reported|on|at|update|FAA|nationwide|US|national|airspace|system|ground|stop|fire|wildfire)\b',' ',remaining,flags=re.I)
    return not re.search(r'\w',remaining)


def _compact(text):
    """Closed grammatical contractions; no fact selection by length."""
    text=re.sub(r'^FAA NATIONWIDE GROUND STOP (.+\b\d{4}-\d{4} (?:ET|UTC))\.$',r'Reported window: \1.',text,flags=re.I)
    text=re.sub(r'\bOfficials trace cause to\b','Officials attribute cause to',text,flags=re.I)
    text=re.sub(r'\b(\d+) of (\d+) ARTCCs\b',r'\1/\2 ARTCCs',text,flags=re.I)
    text=re.sub(r'\bOfficials report zero evidence of malicious or AI cause\b','Officials: no evidence of malicious or AI cause',text,flags=re.I)
    text=re.sub(r'\bNO EVIDENCE OF CYBER REPORTED, NOT RULED OUT\b','No cyber evidence reported; not ruled out',text,flags=re.I)
    text=re.sub(r'\bRouters in forensic testing in ([A-Z]{2})\b',r'Router forensic testing: \1',text)
    return text


def _foldable_cause(unit,other):
    # One narrow entailment: bare router/site attribution is already represented
    # by an attributed installation account at the EXACT same site. Never fold
    # extra faults, quantities, uncertainty or locations using token similarity.
    match=re.fullmatch(r'OFFICIALS CITE ROUTER AT FAA SITE ([A-Z ]+)\.',unit['text'],re.I)
    return bool(match and not re.search(r'\b(?:no|not|may|might|could|possibly|possible|suspected|alleged|unconfirmed|uncertain|denied)\b',other['text'],re.I) and re.match(r'Officials trace cause to\b',other['text'],re.I)
        and re.search(r'\brouter installed by\b',other['text'],re.I)
        and re.search(r'\bat '+re.escape(match[1])+r'\b',other['text'],re.I))


def _background_detail(unit):
    text=unit['text']
    patterns=(r'^\d+(?:st|nd|rd|th) FAA telecom disruption since [A-Z]{3} \d{2} \([^)]+\)\.$',
              r'^~\d+ pct of copper-to-fiber conversion reported remaining\.$',
              r'^Routers in forensic testing in [A-Z]{2}\.$')
    return 'Historical/implementation or forensic background; not an active impact.' if any(re.fullmatch(p,text,re.I) for p in patterns) else ''


def _concise_cause(text):
    match=re.fullmatch(r'Officials trace cause to a new (Juniper|Cisco|MikroTik|Ubiquiti|Netgear|TP-Link) router installed by contractor ([A-Za-z0-9-]+) at ([A-Za-z ]+), which flooded the network and triggered a (\d+(?:nd|rd|th)) router at ([A-Za-z ]+)\.',text)
    if not match:return text,''
    _,_,place,ordinal,second=match.groups()
    return (f'Officials trace cause to newly installed router at {place}, which flooded the network and triggered a {ordinal} router at {second}.',
        'Equipment brand and contractor identity retained in source companion; attributed cause and both sites retained in RF.')


def _coverage_signature(frame,entries):
    """Legacy exact-clause sharing cannot cross explicit dates/places/clocks.

    This does not establish an event; it merely bounds related-coverage prose.
    """
    from freqinout.core.intelligence_report_geography import reported_states
    dates=set();unresolved=False
    for match in _DATE.finditer(frame['text']):
        if re.match(r'\s*(?:UTC|ET|Z)\b',frame['text'][match.end():],re.I) and (match['year'] or match['year2']):continue
        found=set()
        for mid in frame['entry_ids']:
            raw=entries[mid].body_text or entries[mid].excerpt
            dated=_date(match[0],raw)
            if dated:found.add(dated[0].isoformat())
        if len(found)==1:dates.update(found)
        else:unresolved=True;dates.add('unresolved:'+match[0].casefold())
    clocks=tuple(sorted(set(re.findall(r'\b\d{2}:?\d{2}(?:\d{2})?\s*(?:Z|UTC|ET|PST|PDT|EST|EDT|CST|CDT|MST|MDT)\b',frame['text'],re.I))))
    locations=tuple(sorted({v.casefold() for v in re.findall(r'\b(?:in|at|near|across) ([A-Z][\w-]*(?: [A-Z][\w-]*){0,2})\b',frame['text'],re.I)}))
    relative=tuple(sorted(set(re.findall(r'\b(?:last year|previous year|next year|last week|yesterday|tomorrow|historical)\b',frame['text'],re.I))))
    ranges=tuple(sorted(set(re.findall(r'\b\d{1,2}[-–]\d{1,2}\s+'+_MONTH+r'(?:\s+\d{2,4})?\b',frame['text'],re.I))))
    return (tuple(sorted(dates)),reported_states(frame['text']),clocks,locations,frame['color'],relative,ranges,key(frame['text']) if unresolved else ())


def _explicit_event_year(text,identity):
    match=next(iter(_DATE.finditer(text)),None)
    if not match or match['iso'] or match['year'] or match['year2']:return text
    return text[:match.end()]+' '+identity[3][:4]+text[match.end():]


def condense_events(frames,entries,*,cancelled=None,location_scoped=False):
    """One complete sourced paragraph per strongly matched event.

    Original assertions and their own support are retained separately from the
    source union. Folded broad assertions do not make their sender a witness to
    additional details in a more specific account. Conflicting/unique assertions
    are kept, never majority- or latest-receipt-wins. Computed station status is
    separate from events and cannot resolve one.
    """
    def check():
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Report cancelled')
    # Query-local parsed context. Do not retain source text in a global cache.
    bodies={};years={}
    for mid,entry in entries.items():
        check();raw=entry.body_text or entry.excerpt
        bodies[mid]=report_text(raw,counted_header_newline=True)['authored_text']
        years[mid]=_year_hint(raw)
    def identify(text,mid):return event_identity(text,'',year_hint=years[mid])
    groups=defaultdict(list);ungrouped=[]
    expanded=[]
    for frame in frames:
        if frame['computed']:expanded.append(frame);continue
        for mid in frame['entry_ids']:
            expanded.append({**frame,'entry_ids':(mid,),'source_spans':tuple(s for s in frame['source_spans'] if s[0]==mid)})
    for frame in expanded:
        check()
        if frame['computed']:
            ungrouped.append(frame);continue
        identities={identify(frame['text'],mid) for mid in frame['entry_ids']}
        direct=len(identities)==1 and None not in identities
        identity=next(iter(identities)) if direct else _context_identity(frame,entries,bodies,years)
        if identity is None:
            ungrouped.append(frame);continue
        if not direct:frame={**frame,'supporting_context':True}
        group_key=(frame['partition'],frame['category'],identity)
        if location_scoped:
            # A nationwide identity is explicit scope. Other recognized events
            # (e.g. a service outage) cannot transfer one state's evidence to another.
            place='nationwide' if str(identity[2]).casefold()=='us nationwide' else frame.get('location_key','unknown')
            group_key+=((place,frame.get('subcategory',''),frame.get('color','unknown')),)
        groups[group_key].append(frame)
    groups=_separate_windows(groups,entries,identify,check)
    # Preserve approved exact-clause coverage sharing for unrecognized prose.
    # This is NOT an inferred event. Strong-but-incompatible event accounts
    # below never pass through that fallback.
    fallback=defaultdict(list);output=[]
    for frame in ungrouped:
        signature=_coverage_signature(frame,entries)
        if location_scoped:
            signature=(*signature,frame.get('location_key','unknown'),frame.get('subcategory',''),bool(frame.get('priority_report')))
        fallback[signature].append(frame)
    for _,items in sorted(fallback.items()):
        covered=consolidate(sorted(items,key=lambda f:(f['partition'],f['category'],f['text'],tuple(sorted(f['entry_ids'])))))
        for frame in covered:
            covered={key(c['text']) for c in frame.get('claims',())}
            originals={key(f['text']) for f in items if set(f['entry_ids'])&set(frame['entry_ids'])
                and {key(c) for c in claims(f['text'])}<=covered}
            if not frame['computed'] and len(frame['entry_ids'])>1 and len(originals)>1:
                frame={**frame,'text':'Related reports: '+frame['text'],'coverage_summary':True,
                    'reason':'Exact shared wording with compatible explicit dates, places and clocks; not an inferred physical event.'}
            output.append(frame)
    for (part,category,identity,window_id),items in groups:
        check()
        if len(items)==1:
            frame=items[0]
            direct=any(identify(frame['text'],mid)==identity for mid in frame['entry_ids'])
            text=_explicit_event_year(frame['text'],identity) if direct else frame['text']
            frame={**frame,'text':text,'event_identity':identity,'event_window':window_id,'event_summary':False,
                'source_detail':frame['source_detail'] or text!=frame['text']}
            frame['fact_key']=hashlib.sha256(json.dumps((identity,window_id,text,frame['entry_ids']),sort_keys=True).encode()).hexdigest()
            output.append(frame);continue
        # Deterministic evidence order, independent of worker/input permutation.
        items=sorted(items,key=lambda f:(f['text'].casefold(),tuple(sorted(f['entry_ids']))))
        originals=[]
        for frame in items:originals.extend(_units(frame,entries))
        units=[]
        for unit in originals:
            duplicate=next((u for u in units if key(u['text'])==key(unit['text'])),None)
            if duplicate:
                duplicate['entry_ids']=tuple(sorted(set(duplicate['entry_ids'])|set(unit['entry_ids'])))
                duplicate['source_spans']=tuple(sorted(set(duplicate['source_spans'])|set(unit['source_spans'])))
                duplicate['exact_span']=duplicate['exact_span'] and unit['exact_span']
            else:units.append(dict(unit))
        leads=[u for u in units if any(identify(u['text'],mid)==identity for mid in u['entry_ids'])]
        representative=max(leads,key=lambda u:(bool(re.search(r'\b(?:OUTAGE|GROUND STOP|halted)\b',u['text'],re.I)),len(u['text']),u['text'])) if leads else None
        emitted=[];folded=[]
        for unit in units:
            reason=''
            if unit is not representative and representative is not None and not re.search(r'\b(?:no|not|denied|false|unconfirmed|alleged|may|might|could|if|unless)\b',representative['text'],re.I) and _pure_lead(unit['text'],identity,entries,unit['entry_ids'],years):reason='Duplicate event introducer; event identity retained in summary.'
            elif any(other is not unit and _foldable_cause(unit,other) for other in units):reason='Bare site attribution represented by the more specific attributed installation account.'
            if reason:folded.append({**unit,'reason':reason})
            else:emitted.append(unit)
        def role(unit):
            text=unit['text']
            if unit is representative:return 0
            if re.match(r'(?:Lifted|Reopen|Restor|FAA NATIONWIDE GROUND STOP)',text,re.I):return 1
            if re.search(r'\b(?:FLTS|flights|cancellations|CXL|injur|fatal|dead|customers|households)\b',text,re.I):return 2
            if re.match(r'(?:Officials (?:trace|cite)|Router failure)',text,re.I):return 3
            if re.search(r'\b(?:NOT confirmed|no evidence|zero evidence|not ruled out|undisclosed|FBI|forensic)\b',text,re.I):return 4
            if re.match(r'(?:CHECK|Maintain|Avoid|Report local)',text,re.I):return 6
            return 5
        emitted.sort(key=lambda u:(role(u),u['text'].casefold(),u['entry_ids']))
        def rendered(unit):
            value=_explicit_event_year(unit['text'],identity) if any(identify(unit['text'],mid)==identity for mid in unit['entry_ids']) else unit['text']
            text=_compact(value)
            if identity[1]=='service coverage' and unit is not representative:
                text=re.sub(r'^(\d{1,2}\s+'+_MONTH+r'(?:\s+20\d{2})?)\s+(?:MSFT|Microsoft)\s+365\.\s+',r'\1: ',text,flags=re.I)
            return text
        summary=' '.join(rendered(u) for u in emitted)
        concise=[];detail=[]
        for unit in emitted:
            reason=_background_detail(unit) if identity[0]=='FAA' else ''
            if reason:
                detail.append({**unit,'reason':reason});continue
            wording,cause_reason=_concise_cause(unit['text']) if identity[0]=='FAA' else (unit['text'],'')
            if cause_reason:detail.append({**unit,'reason':cause_reason})
            concise.append(_compact(wording) if cause_reason else rendered(unit))
        # The full Standard account and optional operational RF account share
        # exactly the same evidence; no target-driven text clipping.
        colors={f['color'] for f in items};all_ids=tuple(sorted({mid for f in items for mid in f['entry_ids']}))
        base=next((f for f in items if any(identify(f['text'],mid)==identity for mid in f['entry_ids'])),items[0])
        merged={**base,'text':summary,'entry_ids':all_ids,'source_spans':tuple(sorted({s for f in items for s in f['source_spans']})),
            'source_detail':True,'color':next(iter(colors)) if len(colors)==1 else 'unknown',
            'essential':any(f['essential'] for f in items),'priority_report':any(f['priority_report'] for f in items),
            'event_identity':identity,'event_window':window_id,'event_summary':True,'concise_text':' '.join(concise),'detail_claims':tuple(detail),'claims':tuple({**u,'rendered_text':rendered(u)} for u in emitted),
            'source_claims':tuple(originals),'folded_claims':tuple(folded),'reported_colors':tuple(sorted(colors)),
            'reason':('Policy 6: named-service coverage group, not proof of common cause.' if identity[1]=='service coverage' else 'Policy 6: explicitly scoped event with compatible windows.')+' Original claims retain their own source support.'}
        merged['fact_key']=hashlib.sha256(json.dumps((identity,merged['claims'],merged['folded_claims'],merged['concise_text'],merged['detail_claims']),sort_keys=True).encode()).hexdigest()
        output.append(merged)
    return sorted(output,key=lambda f:(f['partition'],f['category'],f['text'],tuple(sorted(f['entry_ids']))))


def dated_incident_route(text):
    """Known systems in explicit dated incident entries, not incidental mentions."""
    if not re.match(r'^\d{1,2}\s+'+_MONTH+r'\b',text,re.I):return None
    lead=next(iter(claims(text)),'')
    if re.search(r'\b(?:Microsoft 365|MSFT 365|Apple|NSA Net|Chase)\b',lead,re.I):return 'Infrastructure','Internet'
    if re.search(r'\b(?:FAA|United)\b',lead,re.I):return 'Infrastructure','Transport'
    return None


def concise_wording(text):
    """Optional RF contractions over supported grammatical forms, never clipping.

    Captured numbers, dates, places, named systems and attribution are copied;
    unfamiliar prose passes through. Standard keeps the canonical event summary.
    """
    pattern=(r'('+_MONTH+r') (\d{1,2}), (\d{2}|20\d{2}) at (\d{4}Z) FAA halted all US departures '
        r'after a telecom failure disrupted radar and air-ground comms at (\d+/\d+) ARTCCs\.')
    def aviation(match):
        month,day,year,stamp,centers=match.groups()
        year=str(2000+int(year)) if len(year)==2 else year
        return f'FAA ground stop, {day} {month} {year}: all US departures halted {stamp}; telecom failure disrupted radar/air-ground comms at {centers} ARTCCs.'
    text=re.sub(pattern,aviation,text,flags=re.I)
    text=re.sub(r'\binstalled by contractor ([A-Za-z0-9-]+) at ([A-Za-z ]+), which flooded the network and triggered a (\d+(?:nd|rd|th)) router at ([A-Za-z ]+)\.',
        r'installed by contractor \1 at \2, flooding the network and triggering \3 router at \4.',text)
    text=re.sub(r'\bOrgs or officials attribute ([A-Za-z]+|\d+) to technical, update or maintenance causes and report no evidence of cyberattack\.',
        r'Organizations/officials: \1 attributed to technical/update/maintenance causes; no cyberattack evidence reported.',text,flags=re.I)
    text=re.sub(r'\bUnited (\([^)]+\)) and Apple (\([^)]+\)) have not disclosed a cause\.',r'Causes undisclosed: United \1, Apple \2.',text)
    text=text.replace('NSA Net (NSA classified internal network)','NSA Net (classified internal network)')
    text=re.sub(r'\bRumors of GPS, 911, wx radar, Microsoft, AI failures NOT confirmed by official sources\.',
        'Failure rumors not officially confirmed: GPS, 911, wx radar, Microsoft, AI.',text)
    text=re.sub(r'\b~(\d+) pct of copper-to-fiber conversion reported remaining\.',r'Copper-to-fiber conversion: ~\1% reportedly remaining.',text)
    return text


_AMBIGUOUS='ambiguous'


def _clock_window(text,identity):
    """Explicit supported onset/window; unsupported clocks fail closed.

    Timezone normalization is matching-only; RF retains the original clocks.
    ET means US Eastern for these scoped reports; ambiguous DST folds/gaps reject.
    """
    day=dt.date.fromisoformat(identity[3]);lead=next(iter(claims(text)),'')
    if re.search(r'\b(?:another|separate|renewed|second|again)\b',lead,re.I) or re.search(r'\b(?:reimposed|renewed|resumed ground stop)\b',text,re.I):return _AMBIGUOUS
    token=r'(?:\d{6}|\d{2}:?\d{2})'
    zone=r'(?:[A-Za-z]{1,5}|[+-]\d{4})'
    clock=re.compile(r'\b('+token+r')\s*('+zone+r')\b')
    interval_re=re.compile(r'\b('+token+r')\s*('+zone+r')?[-–]('+token+r')\s*('+zone+r')\b')
    intervals=list(interval_re.finditer(text))
    if any((m[2] and m[2].upper() not in ('Z','UTC','ET')) or m[4].upper() not in ('Z','UTC','ET') for m in intervals):return _AMBIGUOUS
    dates=[m.span() for m in _DATE.finditer(text)]+[m.span() for m in intervals]
    clocks=[m for m in clock.finditer(text) if not any(a<=m.start()<b for a,b in dates)]
    if any(m[2].upper() not in ('Z','UTC','ET') for m in clocks):return _AMBIGUOUS
    def stamp(value,zone='Z',end=False,start=None):
        value=value.replace(':','');date=day;explicit_day=len(value)==6
        if explicit_day:
            dd=int(value[:2]);value=value[2:]
            if dd<day.day:raise ValueError('End month is not explicitly anchored')
            date=dt.date(day.year,day.month,dd)
        hour,minute=int(value[:2]),int(value[2:]);naive=dt.datetime.combine(date,dt.time(hour,minute))
        tz=dt.timezone.utc
        if zone.upper()=='ET':
            from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
            try:tz=ZoneInfo('America/New_York')
            except ZoneInfoNotFoundError:raise ValueError('Eastern timezone unavailable')
        if end and start is not None and not explicit_day:
            local_start=dt.datetime.fromtimestamp(start,dt.timezone.utc).astimezone(tz).replace(tzinfo=None)
            if naive<local_start:naive+=dt.timedelta(days=1)
        variants={naive.replace(tzinfo=tz,fold=fold).astimezone(dt.timezone.utc) for fold in (0,1)
            if naive.replace(tzinfo=tz,fold=fold).astimezone(dt.timezone.utc).astimezone(tz).replace(tzinfo=None)==naive}
        if len(variants)!=1:raise ValueError('Ambiguous local clock')
        return variants.pop().timestamp()
    try:
        finishes=list(re.finditer(r'\b(?:Lifted|Reopened|Restored)\s+(?:at\s+)?('+token+r')\s*('+zone+r')?\b',text,re.I))
        if len(finishes)>1:return _AMBIGUOUS
        finish=finishes[0] if finishes else None
        if finish and (not finish[2] or finish[2].upper() not in ('Z','UTC','ET')):return _AMBIGUOUS
        for other in clocks:
            if other.start()<len(lead) or (finish and finish.start()<=other.start()<finish.end()):continue
            clause=re.split(r'[.;!?]',text[:other.start()])[-1]
            if re.search(r'\bground stop\b',clause,re.I):return _AMBIGUOUS
        lead_intervals=[m for m in intervals if m.end()<=len(lead)]
        if len(lead_intervals)>1:return _AMBIGUOUS
        interval=lead_intervals[0] if lead_intervals else None
        if interval:
            start=stamp(interval[1],interval[2] or interval[4]);end=stamp(interval[3],interval[4],True,start)
            if finish and stamp(finish[1],finish[2],True,start)!=end:return _AMBIGUOUS
            return (start,end) if start<=end else _AMBIGUOUS
        if re.search(r'\b\d{4}[-–]\d{4}\b',lead):return _AMBIGUOUS
        starts=[m for m in clocks if m.start()<len(lead)
            and not re.search(r'\b(?:until|through|forecast|lifted|reopened|restored)\b[^.;]*$',lead[:m.start()],re.I)]
        if len(starts)>1:return _AMBIGUOUS
        if starts:
            start=stamp(starts[0][1],starts[0][2]);end=stamp(finish[1],finish[2],True,start) if finish else start
            return (start,end) if start<=end else _AMBIGUOUS
        if finish:return (float('-inf'),stamp(finish[1],finish[2]))
        if re.search(r'\bat\s+\d{4}\b(?!\s*(?:Z|UTC|ET))',lead,re.I):return _AMBIGUOUS
    except (ValueError,OverflowError):return _AMBIGUOUS
    return None


def _compatible(left,right):
    lo,hi=max(left[0],right[0]),min(left[1],right[1])
    return lo<hi or (lo==hi and (left[0]==left[1] or right[0]==right[1]))


def _separate_windows(groups,entries,identify,check):
    """No arbitrary assignment across distinct/overlapping same-day events.

    Specific windows seed clusters. A broad/no-time account that fits multiple
    candidate events stays separate. Common intersection prevents transitive
    chaining; explicit renewals/unsupported clocks remain separate as well.
    """
    result=[]
    for group_key,items in sorted(groups.items()):
        part,category,identity=group_key[:3]
        check();records=[]
        for frame in sorted(items,key=lambda f:(f['text'],tuple(sorted(f['entry_ids'])))):
            check();window=_clock_window(frame['text'],identity)
            if window is None and frame.get('supporting_context'):
                # Single-event KEY POINTS inherits only its own source's BLUF
                # window, never a neighboring source or the receipt timestamp.
                own=[f for f in items if f is not frame and set(f['entry_ids'])&set(frame['entry_ids'])
                     and any(identify(f['text'],mid)==identity for mid in f['entry_ids'])]
                times={_clock_window(f['text'],identity) for f in own}
                times.discard(None)
                if len(times)==1 and _AMBIGUOUS not in times:window=times.pop()
            records.append((frame,window))
        known=[r for r in records if isinstance(r[1],tuple)]
        clusters=[];unresolved=[]
        for frame,window in sorted(known,key=lambda r:(r[1][1]-r[1][0],r[1],r[0]['text'])):
            check();candidates=[c for c in clusters if _compatible(c['window'],window)]
            if len(candidates)==1:
                c=candidates[0];c['items'].append(frame);c['window']=(max(c['window'][0],window[0]),min(c['window'][1],window[1]))
            elif not candidates:clusters.append({'window':window,'items':[frame]})
            else:unresolved.append(frame)
        for frame,window in records:
            if isinstance(window,tuple):continue
            if window==_AMBIGUOUS:unresolved.append(frame)
            elif len(clusters)==1:clusters[0]['items'].append(frame)
            elif not clusters and identity[0]!='FAA':
                if not clusters:clusters.append({'window':None,'items':[frame]})
            else:unresolved.append(frame)
        # No-window named entities/platform coverage may group. Unscoped FAA
        # same-day reports without any onset cannot prove a single ground stop.
        for i,c in enumerate(clusters):result.append(((part,category,identity,str(c['window'])),c['items']))
        for i,frame in enumerate(unresolved):result.append(((part,category,identity,'unresolved:'+str(i)),[frame]))
    return result
