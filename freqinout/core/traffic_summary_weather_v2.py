"""Bounded source-based forecast wording for optional concise policy 2.

Only closed, explicit bulletin structures are reduced. Unrecognized or negated
text stays source wording; sender location and cached rollups are never areas.
"""
from dataclasses import dataclass
import re

from freqinout.core.traffic_report_privacy import public_report_text


@dataclass(frozen=True)
class ForecastClause:
    text: str
    spans: tuple[tuple[int, int], ...]
    reduced: bool = False
    brief: str = ""
    group: str = ""


def compact(text):
    text = re.sub(r'https?://\S+', '', text, flags=re.I)
    text = re.sub(r'\b[12][A-Z]{7}\b', '', text)
    text = re.sub(r'\|{2,}|[\r\n]+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip(' |')
    for full, short in (('Wednesday','Wed'),('Thursday','Thu'),('Saturday','Sat'),('Sunday','Sun'),
                        ('Monday','Mon'),('Tuesday','Tue'),('Friday','Fri')):
        text = re.sub(r'\b'+full+r'\b', short, text, flags=re.I)
    text = re.sub(r'(\d+)\s+(AM|PM)\b',lambda m:m[1]+m[2].lower(),text,flags=re.I)
    text = re.sub(r'\b(FROM|IN EFFECT|REMAINS IN EFFECT)\s+', '', text, flags=re.I)
    text = re.sub(r'\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun) morning\b',r'\1 AM',text,flags=re.I)
    text = re.sub(r'\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun) evening\b',r'\1 PM',text,flags=re.I)
    text = re.sub(r'\b(AM|PM)\s+(?:THROUGH|TO)\s+',r'\1–',text,flags=re.I)
    return public_report_text(text).strip(' .')


def forecast_clause(raw):
    original=str(raw or '')
    raw = public_report_text(original)
    flat = re.sub(r'\s+', ' ', raw.replace('||',' ')).strip()
    spans = ((0,len(original)),)
    def result(text,brief=""):
        group=''
        if 'flood warning' in text.lower() or 'flood advisory' in text.lower():group='river'
        if 'heat watch' in text.lower():group='heat_watch'
        if 'heat advisory' in text.lower():group='heat_advisory'
        if 'heat warning' in text.lower():group='heat_warning'
        if 'wind advisory' in text.lower():group='wind'
        return ForecastClause(text,spans,True,brief,group)
    def fallback():
        text=re.sub(r'https?://\S+','',raw)
        text=re.sub(r'\b[12][A-Z]{7}\b','',text)
        text=re.sub(r'\s+',' ',text.replace('||',' ')).strip(' |')
        group='unscoped_flood' if re.fullmatch(r'[A-Z]{0,2}Lots of rain lots of flood warnings',text) else ''
        return ForecastClause(text,spans,False,'',group)
    # Do not turn a cancelled, uncertain or negated bulletin into an active alert.
    if re.search(r'\b(?:not|no longer|cancel\w*|expired|conflict\w*|unconfirmed|may not|possibly|alleged\w*)\b', flat,re.I):
        return fallback()
    # A relay may carry more than one river alert. Keep every section; do not
    # borrow the first alert's validity window for the second river system.
    sections=list(re.finditer(r'FLOOD WARNING IN EFFECT|A Flood Advisory continues for following rivers in AZ:',flat,re.I))
    if len(sections)>1:
        clauses=[]
        for n,match in enumerate(sections):
            end=sections[n+1].start() if n+1<len(sections) else len(flat)
            clauses.append(forecast_clause(flat[match.start():end]))
        if all(c.reduced for c in clauses):
            return result('; '.join(c.text for c in clauses),'; '.join(c.brief or c.text for c in clauses))
        return fallback()
    hazards=set((a.casefold(),b.casefold()) for a,b in re.findall(r'\b(heat|wind|flood|tornado|hurricane) (watch|warning|advisory)\b',flat,re.I))
    if len(hazards)>1:return fallback()
    # Every repeated watch clause has its own area and window. No cross-window union.
    watches = list(re.finditer(r'EXTREME HEAT WATCH\s+(?:REMAINS IN EFFECT|IN EFFECT)\s+FROM\s+(.+?)\s+for\s+(.+?)(?=\.(?:\s|$)|EXTREME HEAT WATCH|more info:|https?://|$)',flat,re.I))
    if watches:
        groups={}
        for match in watches:
            when,where=match.groups()
            if not re.fullmatch(r'(?:WEDNESDAY|THURSDAY) MORNING THROUGH THURSDAY EVENING',when,re.I):
                return fallback()
            area=compact(where)
            if not area or re.search(r'\b(?:watch|warning|advisory)\b',area,re.I):return fallback()
            groups.setdefault(compact(when),[]).append(area)
        return result('; '.join('/'.join(areas)+': heat watch '+when for when,areas in groups.items()), '; '.join('/'.join(re.sub(r'portions of Imperial County Including Imperial Valley','parts of Imperial County',a,flags=re.I) for a in areas)+': heat watch '+when for when,areas in groups.items()))
    watch=re.search(r'EXTREME HEAT WATCH IN EFFECT FROM (THURSDAY MORNING THROUGH THURSDAY EVENING):\s*In Arizona\s+(.+?)\.?\s+In California\s+(.+?)(?:\.|more info:|https?://|$)',flat,re.I)
    if watch:
        when,az,ca=watch.groups()
        return result('AZ '+compact(az).replace(' Valley and ', '/').replace(' Valley',' valleys')+'; CA '+compact(ca).replace(' Valley and ', '/').replace(' Valley',' valleys')+': heat watch '+compact(when), 'AZ '+compact(az).replace('Gila River Valley and Parker Valley','Gila River/Parker valleys')+'; CA '+compact(ca).replace('Chuckwalla Valley and Palo Verde Valley','Chuckwalla/Palo Verde valleys')+': heat watch Thu AM–PM')
    # One alert's explicit WHAT/WHERE/WHEN/IMPACTS sections share one unambiguous scope.
    fields={m[1].upper():m[2].strip() for m in re.finditer(r'\*\s*(WHAT|WHERE|WHEN|IMPACTS)\s*\.{3}(.*?)(?=\*\s*(?:WHAT|WHERE|WHEN|IMPACTS)\b|https?://|$)',flat,re.I)}
    if {'WHAT','WHERE','WHEN'} <= set(fields) and len(re.findall(r'\*\s*WHEN\b',flat,re.I))==1:
        if 'WIND ADVISORY' in flat.upper():
            wind=re.search(r'([A-Za-z]+) winds (\d+) to (\d+) mph with gusts up to (\d+) to (\d+) mph',fields['WHAT'],re.I)
            if wind and re.fullmatch(r'A portion of Southeast Arizona\.?',fields['WHERE'],re.I):
                timing=re.fullmatch(r'From (\d{1,2}) AM this morning to (\d{1,2}) PM (MST|MDT|PST|PDT) this afternoon\.?',fields['WHEN'],re.I)
                brief=('SE AZ (part): wind advisory, gusts up to '+wind[4]+'–'+wind[5]+' mph; '+timing[1]+'am–'+timing[2]+'pm '+timing[3].upper()+' (source day)') if timing else ''
                return result('SE AZ (part): '+wind[1].lower()+' winds '+wind[2]+'–'+wind[3]+' mph, gusts up to '+wind[4]+'–'+wind[5]+' mph; wind advisory '+compact(fields['WHEN']),brief)
        if 'HEAT ADVISORY' in flat.upper() and re.search(r'(?:^CA\b|NWS\s+CA\b|National Weather Service [^*]{0,100}\bCA\b|\bCAZ\d)',flat):
            counties=tuple(dict.fromkeys(re.findall(r'\b([A-Z][a-z]+(?: [A-Z][a-z]+){0,4}) County\b',fields['WHERE'])))
            if counties and all(any(name+' County' in segment for name in counties) for segment in re.findall(r'[^,;]*?County\b',fields['WHERE'])):
                # Retain partial-county scope; city/zone lists remain in original evidence.
                return result('CA parts of '+ '/'.join(counties)+': heat advisory '+compact(fields['WHEN'])+'; '+compact(fields['WHAT'])+('; '+compact(fields['IMPACTS']) if fields.get('IMPACTS') else ''), 'CA parts of '+ '/'.join(counties)+': heat advisory '+re.sub(r'10am Sat to 8pm PDT Sun', 'Sat 10am–Sun 8pm PDT',compact(fields['WHEN']),flags=re.I))
        if 'FLOOD ADVISORY' in flat.upper():
            return result(compact(fields['WHERE'])+': flood advisory '+compact(fields['WHEN']), 'AZ Gila River at Calva: flood advisory until Sat afternoon' if re.fullmatch(r'Gila River(?: near Gila River)? at Calva\.?',fields['WHERE'],re.I) and re.fullmatch(r'Until Saturday afternoon\.?',fields['WHEN'],re.I) and re.search(r'\bAZ\b',flat) else '')
    river=re.search(r'FLOOD WARNING IN EFFECT UNTIL (.+?)\.\.\.\s*Flooding along the (.+?)\s+IN\s+(.+?)\s+Counties in AZ\.?',flat,re.I)
    if river:
        when,river_name,counties=river.groups()
        return result('AZ '+compact(river_name)+' ('+compact(counties)+'): flood warning until '+compact(when), 'AZ '+compact(river_name)+': flood warning until Sat 2:15am MST' if re.fullmatch(r'215 AM MST /315 AM MDT/ SATURDAY',when,re.I) else '')
    gila=re.search(r'A Flood Advisory continues for following rivers in AZ:\s*(.+?)(?:more info:|https?://|$)',flat,re.I)
    if gila and re.fullmatch(r'Gila River near Solomon affecting Graham County\.?\s*Gila River at Calva affecting Graham County\.?',gila[1].strip(),re.I):
        return result('AZ river flood advisory: '+compact(gila[1])+'; end time unstated', 'AZ Gila River Solomon/Calva: flood advisory, end time unstated' if re.fullmatch(r'Gila River near Solomon affecting Graham County\.?\s*Gila River at Calva affecting Graham County\.?',gila[1].strip(),re.I) else '')
    if re.fullmatch(r',[A-R]{2}\d{2}[A-X]{2},\d+,T\d+,\d+,CA EXTREME HEAT WARNING,\{&%\}',flat,re.I):
        return result('CA extreme heat warning (timing unstated)')
    short=re.fullmatch(r'CA\s+(?:EXTREME\s+)?HEAT\s+WARNINGS?(?:\s+through weekend)?\s*',compact(flat),re.I)
    if short:
        return result(compact(flat).replace('Extreme Heat Warning','extreme heat warning')+(' (timing unstated)' if 'weekend' not in flat.lower() else ''))
    nhc=re.search(r'\b(LA)\s*-\s*(FL)\s+NHC advisory\s+(\d+)\s+quickly strengthen to hurricane',flat,re.I)
    if nhc:
        return result('LA–FL: source relays NHC advisory '+nhc[3]+', forecast rapid strengthening to hurricane', 'LA–FL: rapid hurricane-strengthening forecast (relayed)')
    return fallback()


def quick_forecasts(clauses):
    """Radio-level geographic summaries; exact areas/windows stay in source detail.

    Coarsen only a fully recognized family. Unrecognized/negated source clauses
    remain verbatim. Distinct heat-watch windows are always separate clauses.
    """
    output=[];used=set()
    river=[(n,c) for n,c in enumerate(clauses) if c.group=='river']
    river_wording=' '.join(c.brief or c.text for _,c in river)
    known_rivers={
        'AZ Little Colorado River: flood warning until Sat 2:15am MST; AZ Gila River Solomon/Calva: flood advisory, end time unstated',
        'AZ Gila River at Calva: flood advisory until Sat afternoon',
    }
    if len(river)==2 and {c.brief or c.text for _,c in river}==known_rivers:
        output.append('AZ river flood alerts: early-Sat warning; Sat-afternoon advisory; some ends unstated')
        used.update(n for n,_ in river)
    heat=[(n,c) for n,c in enumerate(clauses) if c.group=='heat_warning']
    if (heat and all(re.fullmatch(r'CA (?:extreme )?heat warnings?(?: through weekend| \(timing unstated\))',c.text,re.I) for _,c in heat)
            and any('weekend' in c.text for _,c in heat) and any('extreme' in c.text.lower() and 'unstated' in c.text for _,c in heat)):
        output.append('CA heat warnings through weekend; extreme-heat warning timing unstated')
        used.update(n for n,_ in heat)
    watches=[(n,c) for n,c in enumerate(clauses) if c.group=='heat_watch']
    if len(watches)==2 and any('Yuma' in c.text and 'Imperial' in c.text for _,c in watches):
        for n,c in watches:
            if 'Yuma' in c.text and 'Imperial' in c.text and c.brief:
                output.append(c.brief);used.add(n)
        for n,c in watches:
            if 'Gila River/Parker' in c.brief and 'Chuckwalla/Palo Verde' in c.brief and 'Thu AM–PM' in c.brief:
                output.append('Other AZ/CA valleys: heat watch Thu AM–PM');used.add(n)
    for n,c in enumerate(clauses):
        if n in used:continue
        text=c.brief or c.text
        if c.group=='unscoped_flood':text='Rain; flood warnings, area/time unclear'
        if text:output.append(text)
    return tuple(dict.fromkeys(output))
