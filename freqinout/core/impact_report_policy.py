"""Version two: source-linked impact aggregation and RF-duration budgeting.

Pure rendering only. Source/roster I/O and facet freezing are worker boundaries.
"""
from __future__ import annotations
from collections import defaultdict
import datetime as dt
import re
import hashlib,json
from dataclasses import replace
from freqinout.core.impact_report_categories import CATEGORIES
from freqinout.core.intelligence_aviation import aviation_impact
from freqinout.core.operator_report_text import report_text
from freqinout.core.operator_report_policy import _spans, _ACK, _CONTEXT, _UPDATE
from freqinout.core.traffic_report_privacy import public_report_text
from freqinout.core.traffic_airtime import estimate_airtime_seconds

from freqinout.core.impact_report_categories import SECTOR_HOMES as SECTOR
_COLOR_ORDER={'red':0,'yellow':1,'unknown':2,'green':3}
_CONTEXTUAL = re.compile(r'^(?:it|this|that|no|without|until|through|according|batteries|backup|restor|reopen|correction|expected high|forecast timing)\b',re.I)
_MATERIAL = re.compile(r'\b(?:cloudy|temperature|required|ambulance\w*|outage|unavailable|down|disrupt\w*|clos\w*|block\w*|fail\w*|restor\w*|reopen\w*|hazard\w*|warn\w*|advisory|watch|forecast|snow|rain|wind|flood\w*|fire|explosion|injur\w*|dead|death|shortage|request|need|contamin\w*|evacuat\w*|threat|attack|shelter|medical|hospital|fuel|water|food)\b',re.I)
_ROUTINE = re.compile(r'^(?:(?:overall|status|operations?|all operations?)\s*[:=]?\s*)?(?:all\s+)?(?:normal|green|stable|clear|no (?:issues|traffic|change|problems)|ntr|[A-Z]{2}[ -]?NTR)[.! ]*$',re.I)
_PROTOCOL = re.compile(r'^(?:DTG|TO|FROM|SUBJECT|SUBJ|PRECEDENCE|STATION TYPE|GRID|UNCLAS|PERIOD|REPORT ID|COMMSPLAN-|<|:hdr_|:mg:)\b',re.I)


def enabled(snapshot):return (snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version') in (2,3,4,5,6,7)


def partition(entry, context):
    kind=context.get('effective_kind',entry.traffic_context)
    if kind in ('real','unknown'):return 'normal'
    identity=str(context.get('exercise_id') or entry.parent_message_id or entry.message_id)
    return ('exercise:' if kind=='exercise' else 'test:')+identity


def validate_context(snapshot):
    options=snapshot.item_diagnostics.get('operator_report_v1') or {}
    if not enabled(snapshot):raise ValueError('Unsupported impact reporting policy.')
    if snapshot.schema_version!=7 or snapshot.analyst_context.get('product')!='research' or snapshot.analyst_context.get('assessments') or snapshot.incident_context:
        raise ValueError('Impact reporting requires its own received-source collection.')
    if type(options.get('include_exercises')) is not bool:raise ValueError('Verify exercise inclusion.')
    contexts=options.get('contexts',{});facets=options.get('facets',{})
    ids={e.message_id for e in snapshot.entries}
    if set(contexts)!=ids or set(facets)!=ids:raise ValueError('Impact source context coverage differs.')
    for e in snapshot.entries:
        c=contexts[e.message_id]
        facet=facets[e.message_id]
        if facet.get('simulation_conflicted') or (facet.get('simulation') and e.traffic_context not in ('unknown',facet['simulation'])):
            raise ValueError('Conflicting simulated-content declarations require source review.')
        if not e.body_complete or e.context_conflicted or e.traffic_context not in ('real','unknown','exercise','test'):
            raise ValueError('Incomplete/conflicting sources cannot enter an impact report.')
        if c.get('kind')!=e.traffic_context or c.get('parent_id')!=e.parent_message_id:
            raise ValueError('Impact source context changed.')
        if c.get('effective_kind',e.traffic_context)!=(facets[e.message_id].get('simulation') or e.traffic_context):
            raise ValueError('Simulated-content classification differs from frozen source facts.')
        if partition(e,c)!='normal' and not options['include_exercises']:
            raise ValueError('Exercise/test content was not requested.')
    normal=all(partition(e,contexts[e.message_id])=='normal' for e in snapshot.entries)
    if snapshot.scope.traffic_mode!=('normal' if normal else 'all'):
        raise ValueError('Impact report context does not match its selected sources.')
    return options


def _route(text,*,executive=False,aviation=False):
    """One home per authored development; no full-source duplication."""
    t=text.lower()
    if re.search(r'\b(?:fire|explosion|smoke|hazmat|hazardous release|evacuat\w*)\b',t):return 'Fire & hazardous incidents','Incident'
    if re.search(r'\b(?:injur\w*|ambulance\w*|medical|hospital|illness|disease|health|casualt\w*|fatal\w*|death|dead)\b',t):return 'Health & medical','Medical'
    if aviation and aviation_impact(text):return 'Infrastructure','Transport'
    if re.search(r'\b(?:power|electric\w*|batter(?:y|ies)|generator)\b',t):return 'Infrastructure','Power'
    if re.search(r'\b(?:internet|i/net)\b',t):return 'Infrastructure','Internet'
    if executive and re.search(r'\b(?:telephone|cellphone|cellular|mobile phone)\b',t):return 'Infrastructure','Communications'
    if re.search(r'\b(?:communications?|comms|telecom|repeater)\b',t):return 'Infrastructure','Communications'
    if executive and re.search(r'\b(?:boil(?: water)? advisory|water (?:crews|facilit\w*|scada|distribution|treatment|pressure))\b',t):return 'Infrastructure','Water'
    if re.search(r'\b(?:water (?:service|system|plant)|sewer|wastewater)\b',t):return 'Infrastructure','Water'
    if re.search(r'\b(?:pipeline|gas (?:service|line)|utility)\b',t):return 'Infrastructure','Utilities'
    if re.search(r'\b(?:road|bridge|highway|interstate|rail|lane|detour)\b',t) and re.search(r'\b(?:closed|closure|blocked|out|damage|delay|reopen|restor)\w*\b',t):return 'Infrastructure','Transport'
    if re.search(r'\b(?:weather|forecast|snow|rain|storm|wind|flood|tornado|hurricane|heat|temperature)\w*\b',t):return 'Weather','Weather'
    if re.search(r'\b(?:fuel|diesel|gasoline|propane|food|water|supplies|delivery|logistics)\b',t):return 'Supplies & logistics','Supplies'
    if re.search(r'\b(?:security|crime|violence|attack|shooting|threat|riot|unrest|sabotage)\w*\b',t):return 'Security & public safety','Public safety'
    if re.search(r'\b(?:shelter|displaced|homeless|housing|refuge|community assistance)\w*\b',t):return 'Shelter & community support','Shelter'
    return 'General situation','Situation'


def _bulletin_route(text):
    """Route a complete numbered observation without borrowing other items."""
    lead=text.split('.',1)[0]
    if re.search(r'\b(?:MSFT|Microsoft|cyber|Barracuda|Outlook|Chrome|Check Point)\b',lead,re.I):
        return 'Infrastructure','Internet'
    if re.search(r'\b(?:FAA|ground stop|gnd stop|flights?|flts|air traffic)\b',lead,re.I):
        return 'Infrastructure','Transport'
    if re.search(r'\b(?:measles|PAHO)\b',text,re.I):
        return 'Health & medical','Medical'
    if re.search(r'\b(?:SDNY|indicted|alleged.*plot)\b',text,re.I):
        return 'Security & public safety','Public safety'
    return _route(text,executive=True)


def _remarks(parsed,facet,*,executive=False,bulletins=False,aviation=False):
    if facet.get('structured') and not bulletins:
        body=str(facet.get('remarks') or '')
    else:
        body=str(facet.get('authored_text',parsed['authored_text']))
    if not body.strip() or _ACK.fullmatch(body.strip()):return ()
    if bulletins:
        from freqinout.core.intelligence_bulletin import parse_bulletin
        bulletin=parse_bulletin(body)
        if bulletin.recognized:
            # Full spans preserve timing, attribution and negative evidence.
            # Triggers/handling remain available in retained source detail.
            return tuple(item.text for item in bulletin.items)
        if facet.get('structured'):
            body=str(facet.get('remarks') or '')

    if aviation and re.search(r'(?m)^BLUF:[ \t]*',body):
        # A supported structured narrative keeps the complete BLUF, including
        # lifting time, attribution and negative evidence. Separate publisher
        # assessments and guidance are retained in source detail, not events.
        sections=re.split(r'(?m)^(BLUF|KEY POINTS|ASSESSMENT|MAGNET GUIDANCE|FULL REPORT):[ \t]*',body)
        content={sections[n]:sections[n+1].strip() for n in range(1,len(sections)-1,2)}
        return tuple(content[name] for name in ('BLUF','KEY POINTS') if content.get(name))

    # Remove only known default answers adjacent to their literal prompts.
    # Star markers can be doubled by decoded form presentation; free remarks
    # (including negation and quantities containing asterisks) remain unchanged.
    body=re.sub(r'Do you have any traffic\?\s*\*+No\s*(?=What is your status\?)',' ',body,flags=re.I)
    body=re.sub(r'What is your status\?\s*\*+All operations normal\b',' ',body,flags=re.I)
    lines=[]
    for line in body.splitlines():
        line=line.strip()
        if not line or _PROTOCOL.search(line):continue
        if executive and (re.match(r'(?i)^(?:So what:|https?://|Station activity level on)',line)):continue
        line=re.sub(r'^(?:Remarks|Comment(?:s)?)\s*:\s*','',line,flags=re.I)
        line=re.sub(r'(?:Do you have any traffic|What is your status|What is the current forecast weather for today at your QTH|Current expected high temperature range)\?\s*\*?',' ',line,flags=re.I)
        line=re.sub(r'\b(?:No\s+)?All operations normal\b|\bComment(?:s)?\s*:', ' ',line,flags=re.I)
        if re.search(r'\?\s*\*',line):
            # Known questionnaire delimiters: retain answers, not the questions.
            line=re.sub(r'[^*?]*\?\s*\*',' ',line)
        if not _ROUTINE.fullmatch(line):lines.append(line)
    text=' '.join(lines)
    pieces=[text[a:b].strip(' |;') for a,b in _spans(text) if text[a:b].strip(' |;')]
    developments=[]
    for p in pieces:
        if _ROUTINE.fullmatch(p):continue
        if executive and (re.match(r'(?i)^(?:So what:|(?:[A-Z]{2}: )?https?://)',p)):continue
        if ((executive and re.match(r'(?i)^(?:cause|origin|extent|duration)\b.*\b(?:undetermined|unknown|uncertain|unconfirmed)\b',p)) or _CONTEXTUAL.search(p) or (_CONTEXT.search(p) and not _MATERIAL.search(p))) and developments:
            # Retain adjacent corrections/timing/backup qualifiers with their lead.
            developments[-1]+=' '+p
        elif _MATERIAL.search(p) or (aviation and aviation_impact(p)) or facet.get('priority')=='priority' or (executive and re.search(r'(?i)\bunable to (?:connect|reach)\b',p)):developments.append(p)
    return tuple(developments)


def _selected_colors(options):
    if 'report_statuses' in options:
        values=options['report_statuses']
        if not isinstance(values,(tuple,list)) or any(c not in ('red','yellow','green') for c in values):
            raise ValueError('Choose valid report conditions.')
        return set(values)
    legacy=options.get('report_status','all')
    return set(_COLOR_ORDER) if legacy=='all' else {legacy}


def _place_selected(states, options):
    """A regional report narrates matching impacts; other evidence stays in sources."""
    if options['version'] < 7:
        return True
    filters=options.get('filters') or {}
    selected=filters.get('reported_states')
    regions=filters.get('reported_regions')
    if regions is None and filters.get('reported_region'):
        regions=(filters['reported_region'],)
    if selected is None and regions is None:
        return True
    from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
    return any((selected is None or state in selected)
               and (regions is None or STATE_TO_FEMA_REGION.get(state) in regions) for state in states)


def build_frames(snapshot,facts,*,cancelled=None):
    options=validate_context(snapshot);chosen=set(options.get('categories') or CATEGORIES)
    entries={e.message_id:e for e in snapshot.entries};groups={};status_rows=defaultdict(list)
    def frame(category,text,ids,*,part='normal',color='unknown',computed=False,essential=True,subcat='',location='',priority=False,source_text='',reported_states=()):
        if category not in chosen or not _place_selected(reported_states,options):return
        text=re.sub(r'\s+',' ',public_report_text(text)).strip()
        title=category if part=='normal' else ('EXERCISE / ' if part.startswith('exercise:') else 'TEST / ')+category
        key=(part,category,color,computed,text)
        geography = {}
        if options['version'] >= 7:
            from freqinout.core.intelligence_report_locations import location_fields
            geography = {**location_fields(reported_states), 'reported_states':tuple(reported_states)}
            key += (geography['location_key'],subcat,priority)
        if key not in groups:
            groups[key]={'topic':title,'category':category,'text':text,'entry_ids':(), 'unit_ids':(), 'source_spans':(),
                'source_detail':False,'reason':'Source-linked impact reporting policy 2.','kind':'impact_report',
                'partition':part,'color':color,'computed':computed,'essential':essential,'subcategory':subcat,
                'location':location,'priority_report':priority,**geography,
                'fact_key':hashlib.sha256(json.dumps((part,category,color,computed,subcat,location,text),ensure_ascii=False).encode()).hexdigest()}
        f=groups[key];f['entry_ids']=tuple(dict.fromkeys((*f['entry_ids'],*ids)))
        for mid in ids:
            raw=entries[mid].body_text or entries[mid].excerpt
            offset=raw.find(source_text) if source_text else -1
            if computed:span=(mid,0,len(raw))
            elif offset>=0 and raw.find(source_text,offset+1)<0:span=(mid,offset,offset+len(source_text))
            else:
                f['source_detail']=True
                continue
            if span not in f['source_spans']:f['source_spans']+= (span,)
        return f
    for e in snapshot.entries:
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Report cancelled')
        p=partition(e,options['contexts'][e.message_id]);facet=options['facets'][e.message_id]
        if facet.get('status','unknown') not in _selected_colors(options):continue
        local_ncs=facet.get('form_id')=='LOCAL_NCS_REPORT'
        parsed=report_text(e.body_text or e.excerpt, counted_header_newline=options['version']>=5)
        if parsed['quote_only'] or any('reply boundary is ambiguous' in s for s in parsed['limitations']):continue
        states=tuple(facet.get('states') or ())
        if options['version'] >= 7 and not local_ncs:
            from freqinout.core.intelligence_report_locations import source_states
            states=source_states(parsed['authored_text'],facet)
        location=states[0] if len(states)==1 else 'area unreported' if not states else 'multiple areas'
        origin=str(facet.get('origin_call') or ('' if facet.get('forwarded') else e.from_call)).strip().upper()
        from freqinout.core.operator_identity import canonical_callsign
        origin=canonical_callsign(origin) if origin else ''
        priority=facet.get('priority')=='priority'
        reported_sectors=dict(facet.get('sectors') or {})
        # Filter urgency may be Red solely from a declared file precedence.
        # Calculated service-condition counts keep the actual reported status.
        status=facet.get('reported_status',facet.get('status','unknown'))
        if facet.get('structured') or (local_ncs and status in ('red','yellow','green')):
            reported_sectors['overall']=status
        for sector,color in reported_sectors.items():
            if sector not in SECTOR:continue
            category,sub=SECTOR[sector]
            if category not in chosen:continue
            color=color if color in _COLOR_ORDER else 'unknown'
            # Never borrow an unattributed report's station identity.
            identity=origin or 'unattributed:'+e.message_id
            if not _place_selected(states,options):continue
            status_rows[(p,category,sub,identity)].append((e,color,location,states))
        developments=_remarks(parsed,facet,executive=options['version']>=3,bulletins=options['version']>=4,aviation=options['version']>=5)
        if options['version']>=6:
            from freqinout.core.intelligence_event_condensation import split_incidents
            developments=tuple(piece for value in developments for piece in split_incidents(value))
        for development in developments:
            category,sub=(_bulletin_route(development) if options['version']>=4 and facet.get('bulletin_recognized') else _route(development,executive=options['version']>=3,aviation=options['version']>=5))
            if options['version']>=6:
                from freqinout.core.intelligence_event_condensation import dated_incident_route
                category,sub=dated_incident_route(development) or (category,sub)
            if category not in chosen:continue
            # An explicit sector color applies only to its own subcategory.
            sector_colors=[color for name,color in (facet.get('sectors') or {}).items() if name in SECTOR and SECTOR[name]==(category,sub)]
            color=next(iter(set(sector_colors))) if len(set(sector_colors))==1 else 'unknown'
            if local_ncs:
                color=status
            lead='' if options['version']>=3 else ('Priority; ' if priority else '')+(color.title()+' — ' if color!='unknown' else '')
            development_states_tuple=states
            if options['version'] >= 7 and not local_ncs:
                from freqinout.core.intelligence_report_locations import development_states
                fallback=states if not facet.get('bulletin_recognized') and (len(states)==1 or facet.get('structured')) else ()
                development_states_tuple=development_states(development,fallback)
            lead_location=(development_states_tuple[0] if len(development_states_tuple)==1 else 'area unreported') if options['version']>=7 else location
            if local_ncs and facet.get('affected_area'):
                area=facet['affected_area']
                lead_location=f'{area}, {lead_location}' if lead_location!='area unreported' else area
            if lead_location not in ('area unreported','multiple areas') and not re.search(r'\b'+re.escape(lead_location)+r'\b',development,re.I):lead+=lead_location+': '
            display_development=development
            if options['version']>=7 and len(development_states_tuple)==1:
                state=development_states_tuple[0]
                display_development=re.sub(r'^(?:STATE|ST)\s*(?::|=|\[)\s*'+re.escape(state)+r'\]?\s+', '', development, flags=re.I)
                if display_development!=development:lead=lead_location+': '
            text=public_report_text(lead+display_development).strip()
            frame(category,text,(e.message_id,),part=p,color=color,subcat=sub,location=location,priority=priority,source_text=development,reported_states=development_states_tuple)
    aggregates=defaultdict(lambda:defaultdict(list))
    for (p,category,sub,origin),rows in status_rows.items():
        known=[r for r in rows if r[0].event_ts>0];unknown=[r for r in rows if r[0].event_ts<=0]
        newest=max((r[0].event_ts for r in known),default=0)
        selected=[r for r in known if r[0].event_ts==newest]+unknown
        colors={r[1] for r in selected};locations={r[2] for r in selected}
        color=next(iter(colors)) if len(colors)==1 else 'unknown'
        location=next(iter(locations)) if len(locations)==1 else 'area unreported'
        places=tuple(sorted({state for row in selected for state in row[3]}))
        if options['version']>=7:
            from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
            regions={STATE_TO_FEMA_REGION[state] for state in places}
            region_key=next(iter(regions)) if len(regions)==1 else 'MULTI:'+','.join(places) if places else 'UNKNOWN'
            aggregate_key=(p,category,color,region_key)
            location='/'.join(places) or 'area unreported'
        else:aggregate_key=(p,category,color)
        aggregates[aggregate_key][sub].append((origin,location,tuple(r[0].message_id for r in selected)))
    overall=defaultdict(lambda:defaultdict(list))
    for aggregate_key,subs in aggregates.items():
        p,category,color=aggregate_key[:3]
        region_key=aggregate_key[3] if options['version']>=7 else ''
        states=tuple(sorted({state for rows in subs.values() for _,place,_ in rows for state in place.split('/') if state in STATE_TO_FEMA_REGION})) if options['version']>=7 else ()
        if category=='General situation' and 'Overall' in subs and _selected_colors(options)==set(_COLOR_ORDER):
            overall[(p,region_key) if options['version']>=7 else p][color].extend(subs['Overall'])
            subs={k:v for k,v in subs.items() if k!='Overall'}
            if not subs:continue
        pieces=[];ids=[];places=set()
        for sub,rows in sorted(subs.items()):
            attributed=sum(not origin.startswith('unattributed:') for origin,_,_ in rows)
            unattributed=len(rows)-attributed
            phrase=f'{sub.lower()} {attributed}'
            if unattributed:phrase+=f'; {unattributed} unattributed report'+('s' if unattributed!=1 else '')
            pieces.append(phrase)
            for _,place,support in rows:ids.extend(support);places.add(place)
        # One compact category/color rollup, with state breakdown in Detailed.
        location=', '.join(sorted(places)) if len(places)<=3 else f'{len(places)} reported areas'
        if options['version']>=7:
            by_place=defaultdict(list)
            for sub,rows in sorted(subs.items()):
                places_in_sub=defaultdict(list)
                for row in rows:places_in_sub[row[1]].append(row)
                for place,local_rows in sorted(places_in_sub.items()):
                    count=sum(not origin.startswith('unattributed:') for origin,_,_ in local_rows)
                    phrase=f'{sub.lower()} {count}'
                    if len(local_rows)>count:phrase+=f' (+{len(local_rows)-count} unattributed reports)'
                    by_place[place].append(phrase)
            text=color.title()+' — '+'; '.join(place+': '+', '.join(values) for place,values in sorted(by_place.items()))+' reporting stations.'
        else:text=color.title()+' — '+location+': '+', '.join(pieces)+' reporting stations.'
        regional_frame=frame(category,text,tuple(dict.fromkeys(ids)),part=p,color=color,computed=True,
            essential=color in ('red','yellow'),subcat='Status',location=location,reported_states=states)
        if options['version']>=7 and regional_frame is not None and region_key.startswith('R'):regional_frame['region_summary']=region_key
    for overall_key,colors in overall.items():
        p,region_key=overall_key if options['version']>=7 else (overall_key,'')
        states=tuple(sorted({state for rows in colors.values() for _,place,_ in rows for state in place.split('/') if state in STATE_TO_FEMA_REGION})) if options['version']>=7 else ()
        counts={color:sum(not origin.startswith('unattributed:') for origin,_,_ in rows) for color,rows in colors.items()}
        ids=tuple(dict.fromkeys(mid for rows in colors.values() for _,_,support in rows for mid in support))
        unattributed=sum(origin.startswith('unattributed:') for rows in colors.values() for origin,_,_ in rows)
        wording='Overall — '+', '.join(f'{color} {counts.get(color,0)}' for color in ('red','yellow','green','unknown'))+' reporting stations.'
        if unattributed:wording+=f' {unattributed} unattributed reports.'
        if options['version']>=7:
            by_place=defaultdict(lambda:defaultdict(int))
            for color,rows in colors.items():
                for origin,place,_ in rows:
                    if not origin.startswith('unattributed:'):by_place[place][color]+=1
            wording='Overall — '+'; '.join(place+': '+', '.join(f'{color} {number}' for color,number in sorted(counts.items(),key=lambda row:_COLOR_ORDER[row[0]])) for place,counts in sorted(by_place.items()))+' reporting stations.'
            if unattributed:wording+=f' {unattributed} unattributed reports.'
        regional_frame=frame('General situation',wording,ids,part=p,computed=True,essential=True,subcat='Overall',reported_states=states)
        if options['version']>=7 and regional_frame is not None and region_key.startswith('R'):regional_frame['region_summary']=region_key
    frames=list(groups.values())
    if options['version']>=6:
        from freqinout.core.intelligence_event_condensation import condense_events
        frames=condense_events(frames,entries,cancelled=cancelled,location_scoped=options['version']>=7)
        if options['version']>=7:
            from freqinout.core.intelligence_report_locations import finalize_frames
            frames=list(finalize_frames(frames,entries,cancelled=cancelled))
            for regional_frame in frames:
                if regional_frame.get('computed') and regional_frame.get('region_summary'):
                    region=regional_frame['region_summary']
                    regional_frame.update(location_key='region:'+region,location_heading='REGION '+str(int(region[1:])),location_sort=(0,int(region[1:]),''))
    elif options['version']>=3:
        from freqinout.core.report_claims import consolidate
        frames=consolidate(frames)
    frames.sort(key=lambda f:(f['partition']!='normal',f['partition'],*((f['location_sort'],) if options['version']>=7 else ()),CATEGORIES.index(f['category']),_COLOR_ORDER[f['color']],not f['priority_report'],f['computed'],f['text']))
    for n,f in enumerate(frames,1):f['finding_id']=f'F{n:03d}'
    return {'policy_version':1,'source_hash':facts.snapshot_hash,'frames':tuple(frames),'impact_policy':2}


def _header(snapshot):
    first=dt.datetime.fromtimestamp(snapshot.scope.start_ts,dt.timezone.utc)
    last=dt.datetime.fromtimestamp(snapshot.scope.end_ts,dt.timezone.utc)
    start=first.strftime('%d %b %Y %H:%M')
    end=last.strftime('%d %b %H:%M' if first.year==last.year else '%d %b %Y %H:%M')
    station=snapshot.station_callsign or 'Unknown'
    lines=[f'REPORT DE {station}',f'{start}–{end} UTC','COMMSPLAN-TRAFFIC-SUMMARY:v1:'+snapshot.report_id,'Received claims; unverified.','']
    return lines,station


def render(snapshot,*,target_minutes=1.5,notes='',rf_style='standard'):
    from freqinout.core.traffic_summary_brief_v4 import BriefResult
    from freqinout.core.traffic_summary_concise_v2 import tighten
    options=validate_context(snapshot);frames=list(snapshot.narrative_ledger['frames'])
    header,station=_header(snapshot)
    if 'report_statuses' in options:
        header.insert(-1,' / '.join(c.title() for c in ('red','yellow','green') if c in _selected_colors(options))+' reports within this period.')
    elif options.get('report_status') not in ('','all',None):header.insert(-1,str(options['report_status']).title()+' reports within this period.')
    if snapshot.scope.traffic_mode=='all':header.insert(-1,'Includes separately labeled exercise/test traffic.')
    def body(selected,omitted=0):
        lines=list(header);lastpart='normal';lasttopic=None;lastplace=None
        for f in selected:
            if f['partition']!=lastpart:
                if f['partition']!='normal':lines+=['EXERCISE EXERCISE EXERCISE' if f['partition'].startswith('exercise:') else 'TEST TEST TEST']
                lastpart=f['partition']
            wording=f.get('concise_text',f['text']) if options['version']>=6 and rf_style!='standard' else f['text']
            text=re.sub(r'\s+',' ',public_report_text(wording)).strip()
            if options['version']>=7 and len(f.get('reported_states',()))==1 and f['location_key'].startswith('state:'):
                # The source state is already carried by the protected heading.
                text=re.sub(r'^'+re.escape(f['reported_states'][0])+r':\s+', '', text)
            if rf_style!='standard':
                text=tighten(text)
                if options['version']>=6:
                    from freqinout.core.intelligence_event_condensation import concise_wording
                    text=concise_wording(text)
            if options['version']>=7 and f.get('condition_note'):
                text+=' '+f['condition_note']
            if options['version']>=7:
                place=(f['partition'],f['location_heading'])
                if place!=lastplace:
                    lines += [f['location_heading']];lastplace=place;lasttopic=None
            if options['version']>=3:
                topic=(f['partition'],f['topic'])
                if topic!=lasttopic:lines += [f['topic'].upper()];lasttopic=topic
                lines += [f"{text} [{f['finding_id']}]",'']
            else:lines += [f"{f['topic']}: {text} [{f['finding_id']}]",'']
        if options['version']>=6 and rf_style!='standard':
            background=sum(len(f.get('detail_claims',())) for f in selected)
            if background:lines += [f'{background} background details retained in source companion.','']
        if omitted:lines += [f'{omitted} routine status summaries retained in source detail.','']
        if not selected:lines += ['No substantive development extracted; review source detail.','']
        if notes:lines+=['OPERATOR NOTES',public_report_text(notes),'']
        if rf_style=='standard':
            normal=sum(partition(e,options['contexts'][e.message_id])=='normal' for e in snapshot.entries)
            lines+=['[COMPUTED COUNTS]',f'{normal} normal; {len(snapshot.entries)-normal} simulated.','[/COMPUTED COUNTS]']
        lines.append('end report de '+station)
        return '\n'.join(lines)+'\n'
    essential=[f for f in frames if f['essential']]
    optional=[f for f in frames if not f['essential']]
    # Priority observations come first for allocation; canonical report order is
    # restored before rendering. Never cut a sentence or lose source references.
    selected=list(essential)
    selected_ids={id(frame) for frame in selected}
    optional_ids={id(frame) for frame in optional}
    for f in sorted(optional,key=lambda x:(_COLOR_ORDER[x['color']],CATEGORIES.index(x['category']))):
        candidate_ids=selected_ids|{id(f)}
        candidate=[g for g in frames if id(g) in candidate_ids]
        omitted=len(optional)-len(optional_ids & candidate_ids)
        if estimate_airtime_seconds(body(candidate,omitted))<=target_minutes*60:
            selected=candidate;selected_ids=candidate_ids
    selected=[f for f in frames if id(f) in selected_ids]
    omitted=len(optional)-len(optional_ids & selected_ids)
    text=body(selected,omitted)
    actual=estimate_airtime_seconds(text)
    return BriefResult(text,(),{'target_seconds':target_minutes*60,'impact_policy':2,
        'refinement_required':actual>target_minutes*60,'routine_summaries_in_detail':omitted,
        **({'background_details_in_companion':sum(len(f.get('detail_claims',())) for f in selected) if rf_style!='standard' else 0} if options['version']>=6 else {}),
        'selected_finding_ids':tuple(f['finding_id'] for f in selected)},actual)


def validate_computed_text(snapshot,text,expected,*,target_minutes=None):
    """Calculated counts/partition labels cannot be changed as factual prose."""
    if not enabled(snapshot):return
    from freqinout.core.report_claims import finding_lines,sectioned
    options=validate_context(snapshot)
    wanted={fid:body for _,body,fid,_ in finding_lines(expected,sections=sectioned(snapshot))}
    actual={fid:body for _,body,fid,_ in finding_lines(text,sections=sectioned(snapshot))}
    if sectioned(snapshot):
        headings={f['topic'].upper() for f in snapshot.narrative_ledger['frames']}
        if options['version']>=7:headings.update(f['location_heading'] for f in snapshot.narrative_ledger['frames'])
        def section_sequence(value):
            result=[]
            for line in value.splitlines():
                if line in headings or line in ('EXERCISE EXERCISE EXERCISE','TEST TEST TEST'):result.append(line)
                elif re.search(r'\[(F\d+)\]$',line):result.append(re.search(r'\[(F\d+)\]$',line).group(1))
            return result
        if section_sequence(text)!=section_sequence(expected):
            raise ValueError('Keep report category headings and supported finding order intact.')
    for f in snapshot.narrative_ledger['frames']:
        if options['version']>=7 and f.get('condition_note') and f['finding_id'] in wanted and f['condition_note'] not in actual.get(f['finding_id'],''):
            raise ValueError('Keep reported condition differences with their source-linked finding.')
        if f.get('computed') and f['finding_id'] in wanted and actual.get(f['finding_id'])!=wanted[f['finding_id']]:
            raise ValueError('Calculated status summaries are protected. Change sources or filters and refresh.')
    prefixes=('EXERCISE EXERCISE EXERCISE','TEST TEST TEST','Includes separately labeled exercise/test traffic.','observations within this period.','routine status summaries retained in source detail.')
    if (snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version',0)>=6:
        prefixes+=('background details retained in source companion.',)
    protected=lambda value:[l for l in value.splitlines() if any(p in l for p in prefixes)]
    if protected(text)!=protected(expected):raise ValueError('Keep simulated-content and report-coverage labels intact.')
    def sequence(value):
        return [line if line in ('EXERCISE EXERCISE EXERCISE','TEST TEST TEST') else re.search(r'\[(F\d+)\]$',line).group(1) for line in value.splitlines() if line in ('EXERCISE EXERCISE EXERCISE','TEST TEST TEST') or re.search(r'\[(F\d+)\]$',line)]
    if sequence(text)!=sequence(expected):raise ValueError('Keep exercise/test labels before their supported findings.')
    if estimate_airtime_seconds(text)>(target_minutes or 1.5)*60:
        raise ValueError('This report exceeds the selected target. Refine categories/region or increase the target and refresh.')


def render_detailed(snapshot,*,notes=''):
    """Full companion with effective partitions, never legacy mixed-context totals."""
    from freqinout.core.traffic_summary_brief_v4 import _source_lines
    options=validate_context(snapshot);header,station=_header(snapshot);lines=header+['DETAILED SOURCE COMPANION','']
    for f in snapshot.narrative_ledger['frames']:
        if options['version']>=7:lines += [f['location_heading']]
        lines += [f"{f['topic']}: {f['text']} [{f['finding_id']}]",
            'Supporting received items: '+', '.join(f['entry_ids']), 'Partition: '+f['partition'],'']
        if options['version']>=7 and f.get('condition_note'):
            lines += [f['condition_note'], 'Reported source conditions: '+json.dumps(f.get('reported_conditions',()),sort_keys=True)]
        for claim in f.get('claims',()):
            lines += ['Claim: '+claim['text'],'Claim support: '+', '.join(claim['entry_ids'])]
        if options['version']>=6 and f.get('event_summary'):
            lines += ['Event scope: '+json.dumps(f['event_identity']), 'Original claim support (not independent confirmations):']
            for claim in f['source_claims']:
                lines += ['Original: '+claim['text'],'Original support: '+', '.join(claim['entry_ids'])]
            for claim in f.get('detail_claims',()):
                lines += ['Concise background detail: '+claim['text'],'Reason: '+claim['reason']]
            for claim in f['folded_claims']:
                lines += ['Consolidated wording: '+claim['text'],'Basis: '+claim['reason']]
    normal=sum(partition(e,options['contexts'][e.message_id])=='normal' for e in snapshot.entries)
    lines += ['[COMPUTED COUNTS]',f'{normal} real-world source items; {len(snapshot.entries)-normal} exercise/test items.','[/COMPUTED COUNTS]','']
    for number,e in enumerate(snapshot.entries,1):
        part=partition(e,options['contexts'][e.message_id]);facet=options['facets'][e.message_id]
        context='REAL-WORLD' if part=='normal' else 'EXERCISE EXERCISE EXERCISE' if part.startswith('exercise:') else 'TEST TEST TEST'
        lines += [f'SOURCE R{number:03d} — '+context,
            'Context partition: '+part,
            f'Received source: {e.source_family}; from: {e.from_call or "Unreported"}; item: {e.item_id}',
            f'Event timestamp: {e.event_ts:g}; receipt timestamp: {e.received_ts:g}',
            'Reported facets: '+json.dumps({k:v for k,v in facet.items() if k not in ('authored_text','remarks')},ensure_ascii=False,sort_keys=True),
            *_source_lines(public_report_text(e.body_text or e.excerpt)),'']
    if notes:lines += ['OPERATOR NOTES',public_report_text(notes),'']
    lines.append('end report de '+station)
    return '\n'.join(lines)+'\n'
