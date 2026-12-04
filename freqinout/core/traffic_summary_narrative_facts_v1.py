"""Conservative source-linked reading candidates for operator-reviewed briefs.

A candidate is a presentation aid, not a complete extraction or verification.
The original source always remains authoritative and available in Detailed.
"""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class NarrativeCandidate:
    text: str
    spans: tuple[tuple[int, int], ...]
    complete: bool
    reason: str


# Split transport and author-supplied whitespace boundaries without inventing
# sentence boundaries or losing the byte/character locations of source text.
_DELIMITER = re.compile(r'\|{2,}|\r\n|\r|\n|[ \t]{2,}')
_URL = re.compile(r'https?://\S+', re.I)
_BREVITY = re.compile(r'(?<!\S)[12][A-Z]{7}(?!\S)')
_SECONDARY = re.compile(r'\b(?:QST|VIA HTRS|REUTERS|AFP|BLOOMBERG|ASSOCIATED PRESS|BBC|SECONDARY BULLETIN)\b', re.I)
# A small closed list of ordinary prose words may be lowercased; source-specific
# names, acronyms, units and unknown tokens retain their original spelling.
_LOWER = frozenset('ABOUT AGAIN AFTER AGAINST ALONGSIDE AND APPEARS ARE AS AT ATTRIBUTES BEFORE BEHIND BEING BETWEEN BOTH BUT BY CAUSED CAUSING CITYWIDE CLAIM CLAIMS CLOSED CONFIRMED CONFIRMS CONFLICTING CONTACT CONTACTS CUT DAMAGE DAMAGED DEATH DECEASED DEPLOYED DESTROY DIED DOWN DUE DURING EARLY EFFECT ENDS ENFORCES EQUIPMENT EVALUATING EVENING EXPLICITLY FAILURE FATALITY FIRST FLOWING FOLLOWING FOR FORCES FROM GENERALLY HIGH HIGHWAY HIGHWAYS IDENTIFIED IMPACT INJURIES INJURED INSTITUTE INTERNET INVESTIGATING INVESTIGATION ISOLATED ISOLATION LAB LANE LATE LEAK LEAKS LINKS LOCAL MAJOR MEDICAL MORNING NEAR NEARBY NEGATIVE NORMAL NORMALLY OCCURRED OFF OFFICIAL OUTAGE OUTAGES PATIENT PLACED POWER QUARANTINE RADIUS RAIN RECENT RECOVER REMAINS REPEATEDLY REPORT REPORTS REPORTED RESCUED RESPONSE RESTORED ROAD ROADS SCREENING SECURED SEVERED SHUT SHOOTING SLOW SOURCE STATUS STRIKE STRIKES SUSPECTED TARGET TARGETS TEST TESTS THE THEIR THERE THROUGH TRACING TRAFFIC TRAVELED UNCONFIRMED UNINTERRUPTED UNKNOWN UNREST UNTIL VIA WARNING WAS WATCH WATER WERE WHEN WHERE WHILE WITH WITHOUT'.split())


def _segments(text):
    pos = 0
    for match in _DELIMITER.finditer(text):
        yield pos, match.start()
        pos = match.end()
    yield pos, len(text)


def _trim(text, start, end):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _format_words(text):
    def case(match):
        word = match.group()
        return word.lower() if word in _LOWER else word
    return re.sub(r'\b[A-Z]+\b', case, text)


def _clean(text):
    text = _BREVITY.sub('', _URL.sub('', text))
    text = re.sub(r'^\s*there\s+(?:is|are)\s+', '', text, flags=re.I)
    # Do not erase the attribution implicit in "reported that".
    text = re.sub(r'^\s*(?:it\s+is\s+)?reported\s+that\s+', 'Reported: ', text, flags=re.I)
    return re.sub(r'\s+', ' ', _format_words(text)).strip(' \t|')



# These templates require explicit labeled sections and all named components.
# Any ambiguity or conflict returns None so the source-preserving path runs.
_OUTBREAK = re.compile(
    r'IMPORTED OUTBREAK:\s*(?P<authority>[A-Z][A-Z0-9/&.-]*(?: [A-Z][A-Z0-9/&.-]*){0,5})\s+'
    r'(?:CONFIRMS|REPORTS|SAYS)\s+(?P<first>1ST EVER|FIRST EVER|1ST|FIRST)\s+'
    r'(?P<disease>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,2})\s+CASE\s*(?:&|AND)\s*DEATH\s+IN\s+'
    r'(?P<city>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,2})(?= {2,}|\|\||$)', re.I)
_TRAVEL = re.compile(r'PATIENT\s+TRAVELED\s+FROM\s+(?P<origin>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,2})\s+VIA\s+(?P<route>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,2})(?= {2,}|\|\||$)', re.I)
_OUTBREAK_CONTACTS = re.compile(r'CONTAINMENT TRACING:\s*(?P<count>\d+)\s+(?P<risk>HIGH-RISK\s+)?CONTACTS\s+IDENTIFIED\s*(?:&|AND)\s*ISOLATED(?:\s+IN\s+(?P<facility>[A-Z][A-Z -]*? HOSPITAL))?(?= {2,}|\|\||$)', re.I)
_SCREENING = re.compile(r'ENHANCED SCREENING ACTIVATED AT AIRPORTS\s*(?:&|AND)\s*BORDER CROSSINGS', re.I)
_INCIDENT = re.compile(r'INCIDENT REPORT:\s*(?P<age>\d+)YO\s+RESEARCH TECH\s+AT\s+(?P<institute>[A-Z][A-Z -]+? INSTITUTE)\s+DECEASED\s+(?P<date>[A-Z]{3,9}\s+\d{1,2})\s+FOLLOWING SEVERE PNEUMONIA DIAGNOSIS\s*\((?P<source>[^()]+)\)', re.I)
_LAB_CONTACTS = re.compile(r'(?P<count>\d+)\s+CONTACTS\s+PLACED UNDER MEDICAL ISOLATION', re.I)
_HOSPITAL = re.compile(r'(?:(?<=\s\s)|(?<=\|\|)|^)(?P<hospital>[A-Z][A-Z-]{0,64}(?: [A-Z][A-Z-]{0,64}){0,12} HOSPITAL)\s+ENFORCES QUARANTINE PROTOCOLS\s*\((?P<source>[^()]+)\)',re.I)
_PATHOGEN = re.compile(r'(?P<authority>[A-Z][A-Z-]+)\s+REPORTS PATHOGEN TESTS NEGATIVE FOR\s+(?P<pathogen>[A-Z]\.\s*[A-Z][A-Z-]+)(?= {2,}|\|\||$)', re.I)
_ENDING = re.compile(r'ATTRIBUTES FATALITY TO\s+(?P<fragment>[A-Z]{3,5})\s*\|{2,}\s*$', re.I)
_CONFLICT = re.compile(r'\b(?:NOT|NO|NEVER|NEITHER|NOR|WITHOUT|DENY|DENIES|DENIED|DENIAL|DISPUTE|DISPUTED|CONTRADICT\w*|UNCONFIRMED|UNCERTAIN|CONFLICTING|SUSPECTED|POSSIBLE|POSSIBLY|MAY|MIGHT|ALLEGED|FALSE|UNTRUE|FABRICAT\w*|INCORRECT|RETRACT\w*|CORRECTION|ERRONEOUS|UNSUPPORTED|UNSUBSTANTIATED)\b', re.I)


def _one(pattern, raw):
    matches = list(pattern.finditer(raw))
    return matches[0] if len(matches) == 1 else None


def _proper(value):
    # Preserve common multi-letter acronyms while rendering place names legibly.
    preserve = {'DRC', 'USA', 'UK', 'UAE', 'MOH', 'WHO', 'CDC', 'US', 'UN', 'SAR', 'RFE', 'NV', 'NM', 'AZ', 'CA', 'AL', 'CO'}
    words = []
    for word in value.split():
        words.append(word.upper() if word.upper() in preserve else word.title())
    return ' '.join(words)


def _ordered_spans(matches):
    spans = sorted(match if isinstance(match,tuple) else match.span() for match in matches if match is not None)
    if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        return None
    return tuple(spans)


def _medical_bulletin(raw):
    if _CONFLICT.search(raw):
        return None
    outbreak, travel = _one(_OUTBREAK, raw), _one(_TRAVEL, raw)
    contacts, screening = _one(_OUTBREAK_CONTACTS, raw), _one(_SCREENING, raw)
    if outbreak and travel and contacts and screening:
        dates = list(re.finditer(r'\b\d{1,2}/\d{1,2}\b', raw))
        if len({date.group() for date in dates}) > 1:
            return None
        spans = _ordered_spans((outbreak, travel, contacts, screening, *dates))
        if spans is None:
            return None
        date = f" ({dates[0].group()})" if dates else ''
        authority = _proper(outbreak['authority'])
        disease, city = _proper(outbreak['disease']), _proper(outbreak['city'])
        origin, route = _proper(travel['origin']), _proper(travel['route'])
        risk = ' high-risk' if contacts['risk'] else ''
        facility = f" in {_proper(contacts['facility'])}" if contacts['facility'] else ''
        article='an' if disease[0].lower() in 'aeiou' else 'a'
        text = (f'A relayed bulletin attributed {article} {disease} case and death in {city} to {authority}{date}. '
                f'The patient traveled from {origin} via {route}. '
                f"It reported {contacts['count']}{risk} contacts isolated and enhanced airport and border screening.")
        return NarrativeCandidate(text, spans, False, 'Condensed reported claims; review omitted source details in Detailed.')
    incident, lab_contacts = _one(_INCIDENT, raw), _one(_LAB_CONTACTS, raw)
    hospital, pathogen, ending = _one(_HOSPITAL, raw), _one(_PATHOGEN, raw), _one(_ENDING, raw)
    if all((incident, lab_contacts, hospital, pathogen, ending)):
        if ending['fragment'].upper() in {'SARS','MERS','COVID','FLU','AIDS'}:
            return None  # A complete disease/acronym is not a truncated cause.
        spans = _ordered_spans((incident, lab_contacts, hospital, pathogen, ending))
        if spans is None:
            return None
        institute, facility = _proper(incident['institute']), _proper(hospital['hospital'])
        agency = _proper(pathogen['authority'])
        organism = pathogen['pathogen'][0].upper() + pathogen['pathogen'][1:].lower()
        text = (f"A relayed bulletin reported that a research technician at {institute} died {_proper(incident['date'])}; "
                f"{lab_contacts['count']} contacts were isolated and {facility} enforced quarantine protocols. "
                f"It reported negative {organism} tests. "
                f"The source ends at '{ending['fragment']}'; its abbreviated cause remains unresolved.")
        return NarrativeCandidate(text, spans, False, 'Condensed reported claims; source ending and omitted details require review in Detailed.')
    return None


# General, strictly matched wire-bulletin patterns. These produce incomplete
# candidates: omitted source details remain available in the paired appendix.
_CARRIER = re.compile(r'\bVIA\s+(?P<carrier>[A-Z0-9-]{2,16})\s*:', re.I)
_NET_CITY = re.compile(r'\bSTRIKING\s+(?P<city>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,3})\s+DATA CENTERS AND TELECOM\b',re.I)
_NET_OUTAGES = re.compile(r'(?<=DATA CENTERS AND TELECOM\.)\s*(?P<provider>[^:;\r\n]{1,100}?)\s+REPORT(?:S|ED)?\s+LOCAL OUTAGES\b',re.I)
_NOT_CITYWIDE = re.compile(r'\bNOT CITYWIDE NET SHUTDOWN\b', re.I)
_NO_INDEPENDENT = re.compile(r'\bNO INDEP(?:ENDENT)? CONFIRM(?:ATION)?\s+(?:U\s+)?(?P<city>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,3})\s+AIR DEFENSE COLLAPSE AND\s+(?P<actor>[A-Z][A-Z-]+)\s+AIR CONTROL\b', re.I)
_SUBSEA_LINKS = re.compile(r'\bSUBSEA FIBER:\s*(?P<count>DUAL|TWO|\d+)\s+CABLE(?:S)?\s+CUT\s+SEVERS?\s+(?P<link1>[A-Z]{2}-[A-Z]+)\s*&\s*(?P<link2>[A-Z]{2}-[A-Z]+(?: [A-Z]+)?)\s+LINKS\b', re.I)
_SUBSEA_INVESTIGATION = re.compile(r'\b(?P<agency>[A-Z][A-Z0-9-]{1,15})\s+INVESTIGATION\s+EXPLICITLY EVALUATING\s+PHYSICAL SABOTAGE\s*/\s*INTERDICTION SCENARIOS\s+ALONGSIDE\s+EQUIP(?:MENT)? FAILURE\s*\((?P<cite>[^()]{1,80})\)', re.I)
_PIPE_REGION = re.compile(r'^(?:QST\s+)?(?:\d{8}\s+\d{4}Z\s+)?(?P<region>[A-Z][A-Z-]*(?: [A-Z][A-Z-]*){0,5})\s+PIPELINE CONFLICT:',re.I)
_PIPE_TARGET = re.compile(r'\b(?P<actor>[A-Z][A-Z-]+)\s+DRONES TARGET\s+(?P<target>[A-Z0-9 -]+?)\s*\(GRID\s+[A-Z0-9]+\)\s*\((?P<cite>[^()]{1,80})\)', re.I)
_PIPE_SHUT = re.compile(r'\b(?P<outlet>[A-Z][A-Z0-9-]+):\s*DAMAGED PIPELINE SHUT DOWN AGAIN\s*\((?P<cite>[^()]{1,80})\)', re.I)
_PIPE_FLOW = re.compile(r'\bCONFLICTING RPTS PIPELINE FLOWING NORMALLY\s*/\s*UNINTERRUPTED\s*\((?P<outlet>[^()]{1,80})\)', re.I)
_PIPE_COMMENT = re.compile(r'(?P<officials>[A-Z][A-Z /-]+?)\s+NO OFFICIAL COMMENT\s*\((?P<outlet>[^()]{1,80})\)', re.I)

_CARGO_NAME = re.compile(r'^(?:QST\s+)?(?:\d{8}\s+\d{4}Z\s*-\s*)?(?P<ship>[A-Z][A-Z0-9]*(?: [A-Z][A-Z0-9]*){0,11})\s+SUNK:',re.I)
_CARGO_EVENT = re.compile(r'\bCARGO SHIP SUNK VIA DRONE STRIKE OFF\s+(?P<place>[A-Z][A-Z ]{1,50}?)\s*\(GRID\s+[A-Z0-9]+\)', re.I)
_CARGO_CASUALTIES = re.compile(r'\b(?P<rescued>\d+)\s+RESCUED BY\s+(?P<rescuers>[A-Z][A-Z ]{1,40}?)\s*\((?P<injured>\d+)\s+INJ\)\s+(?P<killed>\d+)\s+KIA\b', re.I)
_CARGO_CLAIM = re.compile(r'\bATTRIBUTION:\s*(?P<claimant>[A-Z][A-Z-]+)\s+CLAIMS\s+(?P<count>\d+)x\s+(?P<actor>[A-Z][A-Z-]+)\s+DRONES\s+(?P<investigator>[A-Z][A-Z-]+)\s+INVESTIGATING\b', re.I)
_CARGO_DATE = re.compile(r'\b(?P<date>\d{8}\s+\d{4}Z)\b')
_OFFENSIVE = re.compile(r'\b(?P<actor>[A-Z0-9-]+\s*/\s*[A-Z0-9-]+)\s+ANNOUNCED MAJOR COUNTEROFFENSIVE TO RECOVER\s+(?P<place1>[A-Z0-9-]+(?: [A-Z0-9-]+){0,3})\s*&\s*(?P<place2>[A-Z][A-Z ]+?)\s*\((?P<source>[^()]{1,80})\)', re.I)
_AIRSTRIKES = re.compile(r'\b(?P<coalition>[A-Z][A-Z ]*?COALITION)\s*/\s*(?P<spokesperson>[A-Z-]+)\s+(?P<attacks>\d+)\s+JET AIRSTRIKES DESTROY\s+(?P<count>\d+)\s+HIGH-VALUE\s+(?P<target>[A-Z-]+)\s+TARGETS\s*\((?P<source>[^()]{1,80})\)', re.I)
_CEASEFIRE = re.compile(r'\bESCALATION ENDS CEASEFIRE FOLLOWING\s+(?P<actor>[A-Z-]+)\s+GAINS AT\s+(?P<places>[A-Z/ -]+?)\s*\((?P<source>[^()]{1,80})\)', re.I)


def _bulletin_result(text, matches):
    spans = _ordered_spans(matches)
    if spans is None:
        return None
    return NarrativeCandidate(text, spans, False,
        'Condensed attributed claims; source details and unresolved context remain in Detailed.')


def _short_place(value):
    pieces = []
    for word in value.split():
        parts = word.split('-')
        pieces.append('-'.join(part.upper() if len(part) <= 3 else part.title() for part in parts))
    return ' '.join(pieces)


def _unaccounted_conflicts(raw, matches):
    for marker in _CONFLICT.finditer(raw):
        if not any(match.start() <= marker.start() and marker.end() <= match.end() for match in matches):
            return True
    return False


def _wire_bulletin(raw):
    carrier, city = _one(_CARRIER, raw), _one(_NET_CITY, raw)
    outages, not_citywide, unconfirmed = _one(_NET_OUTAGES, raw), _one(_NOT_CITYWIDE, raw), _one(_NO_INDEPENDENT, raw)
    if all((carrier, city, outages, not_citywide, unconfirmed)) and city['city'].casefold() == unconfirmed['city'].casefold():
        # Do not let an extra negation or uncertain marker invert a selected claim.
        if not _unaccounted_conflicts(raw, (not_citywide, unconfirmed)):
            place = _proper(city['city'])
            text = (f"A bulletin relayed via {carrier['carrier']} reported local outages in {place} ({outages['provider']}), not a citywide shutdown. "
                    f"It said wider claims of {place} air-defense collapse and {_proper(unconfirmed['actor'])} air control lacked independent confirmation.")
            result = _bulletin_result(text, (carrier, city, outages, not_citywide, unconfirmed))
            if result:
                return result
    links, investigation = _one(_SUBSEA_LINKS, raw), _one(_SUBSEA_INVESTIGATION, raw)
    if links and investigation and not _CONFLICT.search(raw):
        count = 'a dual cable cut' if links['count'].upper()=='DUAL' else links['count'].lower()+' cables cut'
        text = (f"A relayed bulletin reported {count}, disrupting {_short_place(links['link1'])} and "
                f"{_short_place(links['link2'])} links. {investigation['agency']} was investigating "
                f"physical sabotage or interdiction alongside equipment failure ({investigation['cite']}).")
        result = _bulletin_result(text, (links, investigation))
        if result:
            return result
    target, shutdown = _one(_PIPE_TARGET, raw), _one(_PIPE_SHUT, raw)
    flow, comment = _one(_PIPE_FLOW, raw), _one(_PIPE_COMMENT, raw)
    if all((target, shutdown, flow, comment)):
        # "No official comment" is an intended negation; other negations or
        # unparsed contradictions are left in the source-preserving fallback.
        if not _unaccounted_conflicts(raw, (flow, comment)):
            dates = list(_CARGO_DATE.finditer(raw))
            if len(dates) > 1:
                return None
            date = dates[0] if dates else None
            region = _one(_PIPE_REGION, raw)
            region_text = f"{_proper(region['region'])} pipeline facility " if region else ''
            target_text = re.sub(r'\bStn\b', 'station', _proper(target['target']))
            date_text = f" ({date['date']})" if date else ''
            text = (f"A relayed bulletin reported {_proper(target['actor'])} drones targeted {region_text}{target_text} "
                    f"({target['cite']}){date_text}. {shutdown['outlet']} reported the damaged pipeline shut down again "
                    f"({shutdown['cite']}), while {_proper(flow['outlet'])} reported normal, uninterrupted flow. "
                    f"{_proper(comment['outlet'])} reported no official comment from {_proper(comment['officials'])}.")
            result = _bulletin_result(text, (region.span('region') if region else None, date, target, shutdown, flow, comment))
            if result:
                return result
    cargo_name, cargo_event = _one(_CARGO_NAME, raw), _one(_CARGO_EVENT, raw)
    casualties, claim = _one(_CARGO_CASUALTIES, raw), _one(_CARGO_CLAIM, raw)
    if all((cargo_name, cargo_event, casualties, claim)) and not _CONFLICT.search(raw):
        dates = list(_CARGO_DATE.finditer(raw))
        if len(dates) > 1:
            return None
        date = dates[0] if dates else None
        date_text = f" ({date['date']})" if date else ''
        text = (f"A relayed bulletin reported the cargo ship {_proper(cargo_name['ship'])} sank after a drone strike "
                f"off {_proper(cargo_event['place'])}{date_text}. {casualties['rescued']} were rescued by "
                f"{_proper(casualties['rescuers'])}, including {casualties['injured']} injured; {casualties['killed']} were killed. "
                f"{_proper(claim['claimant'])} attributed it to {claim['count']} {claim['actor']} drones; {_proper(claim['investigator'])} was investigating.")
        result = _bulletin_result(text, (cargo_name.span('ship'), cargo_event, casualties, claim, date))
        if result:
            return result
    offensive, airstrikes, ceasefire = _one(_OFFENSIVE, raw), _one(_AIRSTRIKES, raw), _one(_CEASEFIRE, raw)
    if all((offensive, airstrikes, ceasefire)) and not _CONFLICT.search(raw):
        text = (f"A relayed bulletin said {offensive['actor']} announced a counteroffensive to recover "
                f"{_proper(offensive['place1'])} and {_proper(offensive['place2'])} ({offensive['source']}). "
                f"{_proper(airstrikes['coalition'])} / {_proper(airstrikes['spokesperson'])} reported "
                f"{airstrikes['attacks']} airstrikes destroyed {airstrikes['count']} high-value {_proper(airstrikes['target'])} targets ({airstrikes['source']}). "
                f"It said escalation ended the ceasefire after {_proper(ceasefire['actor'])} gains at {_proper(ceasefire['places'])} ({ceasefire['source']}).")
        result = _bulletin_result(text, (offensive, airstrikes, ceasefire))
        if result:
            return result
    return None

def _direct_report(raw,entry):
    text=re.sub(r'\s+',' ',_BREVITY.sub('',re.sub(r'\|{2,}',' ',raw))).strip().strip('|')
    if re.search(r'\b(?:not|possible|possibly|suspected|unconfirmed|may|might|alleged|denied|disputed)\b',text,re.I):return None
    fire=re.fullmatch(r'(.+?)\s+Fire nearby residents on prepare to (evac\w*) status\.?',text,re.I)
    if fire and not _CONFLICT.search(text):
        place=_proper(fire[1])
        return NarrativeCandidate(f'Residents near a fire in {place} were advised to prepare to evacuate. '
            'This report does not establish an evacuation order.',((0,len(raw)),),bool(getattr(entry,'body_complete',False)),'Condensed explicit evacuation-preparation status.')
    pipeline=re.fullmatch(r'(.+?)\s+gas pipeline explosion and fire\.\s*No injuries reported\.(?:\s*(\.\.\.bad timing.*))?',text,re.I)
    if pipeline and not (pipeline[2] and re.search(r'\b(?:evac\w*|missing|need\w*|request\w*|injur\w*|killed|dead|death\w*|outage\w*|unsafe|unavailable|no fuel)\b',pipeline[2],re.I)):
        injury_in_text=re.search(r'No\s+injuries\s+reported\.',text,re.I)
        if any(not (injury_in_text.start()<=m.start()<injury_in_text.end()) for m in _CONFLICT.finditer(text)):return None
        injury_end=re.search(r'No\s+injuries\s+reported\.',raw,re.I)
        if injury_end is None:return None
        place=pipeline[1]
        place=re.sub(r'(?i)^far\s+s\.?e\.?\s+', 'southeastern ',place)
        place=re.sub(r'\bNM\b','New Mexico',place)
        return NarrativeCandidate(f'A gas pipeline explosion and fire were reported in {place}; no injuries were reported.',
            ((0,injury_end.end()),),bool(getattr(entry,'body_complete',False)) and not bool(pipeline[2]),'Condensed explicit pipeline impact and linked injury qualifier.')
    leak=re.fullmatch(r'(.+?)\s+lab leak\.?',text,re.I)
    if leak and not _CONFLICT.search(text) and not re.search(r'\b(?:claimed|reported)\b',text,re.I):
        places=tuple(getattr(entry,'event_places',()) or ())
        if places and all(word.casefold() in leak[1].casefold() for place in places for word in re.findall(r'\w+',place)):
            return NarrativeCandidate(f'A separate message reported a lab leak in {_proper(leak[1])}; '
                'this traffic does not independently establish the claim or a connection to other medical reports.',((0,len(raw)),),bool(getattr(entry,'body_complete',False)),'Condensed attributed lab-leak claim; no corroboration inferred.')
    return None


_UNEXPECTED_IMPACT=re.compile(r'\b(?:positive|evacuat\w*|missing|death\w*|dead|died|killed|KIA|injur\w*|fatal\w*|casualt\w*|cancel\w*|suspend\w*|lifted|withdra\w*|reopen\w*|restor\w*|discharg\w*|released|(?:need|request)\w*\s+(?:help|aid|rescue|water|food|fuel|medical)|\d+\s+(?:additional\s+|more\s+)?(?:dead|death\w*|killed|KIA|injur\w*|INJ|casualt\w*|contacts?|cases?))\b',re.I)


def _has_unrepresented_impact(raw,candidate):
    pieces=[];start=0
    for a,b in sorted(candidate.spans):
        pieces.append(raw[start:a]);start=b
    pieces.append(raw[start:])
    remainder=' '.join(pieces)
    remainder=re.sub(r'\b(?:CASUALTIES|CONTAINMENT ACTIONS|OFFICIAL FINDINGS|IMPORTED OUTBREAK|INCIDENT REPORT|ATTRIBUTION)\s*:', ' ',remainder,flags=re.I)
    return bool(_UNEXPECTED_IMPACT.search(remainder))


def narrative_for_entry(entry):
    """Return a traceable candidate with no invented event claims.

    Dense bulletins keep their source fragments and are marked incomplete;
    callers must preserve and flag the original source for review.
    """
    raw = str(getattr(entry, 'body_text', '') or getattr(entry, 'excerpt', '') or '')
    specialized = (_direct_report(raw,entry) or _medical_bulletin(raw) or _wire_bulletin(raw)) if len(raw.encode('utf-8')) <= 16384 else None
    if specialized is not None and not _has_unrepresented_impact(raw,specialized):
        return specialized
    segments = []
    for start, end in _segments(raw):
        start, end = _trim(raw, start, end)
        if start < end and _clean(raw[start:end]):
            segments.append((start, end))
    if not segments:
        return NarrativeCandidate('', (), False, 'No retained source text')
    is_secondary = bool(_SECONDARY.search(raw))
    # Keep every substantive fragment: arbitrary segment selection can remove
    # an attribution or separate a negation from the claim it qualifies.
    # Dense sources remain incomplete candidates until a reviewer accounts for
    # the underlying assertions, regardless of their retained text length.
    dense = ((is_secondary and (len(raw) > 240 or len(segments) > 4))
             or (len(raw) > 240 and sum(raw.count(mark) for mark in ('.', ';')) >= 2))
    selected = segments
    pieces = [_clean(raw[start:end]) for start, end in selected]
    # Multi-space and transport boundaries are not evidence of distinct claims;
    # join with spaces instead of inventing semicolons or causal relationships.
    text = ' '.join(piece for piece in pieces if piece)
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    if not re.match(r'^(?:reported|according to)\b', text, re.I):
        text = 'Reported: ' + text
    # A terminal field-like fragment is not silently completed into a word.
    uncertain_end = bool(re.search(r'\b(?:TO|FROM|FOR|AS|WITH)\s+([A-Z]{3,4})\s*(?:\|{2,})?\s*$', raw))
    if uncertain_end:
        text += ' [Source ends at this fragment; context may be incomplete.]'
    from freqinout.core.traffic_summary_facts_v1 import extract_traffic_facts
    has_unparsed = any(not fact.parsed for fact in extract_traffic_facts(entry))
    complete = (bool(getattr(entry, 'body_complete', False)) and not dense and not has_unparsed
                and len(selected) == len(segments) and not uncertain_end)
    if dense:
        reason = 'Dense source; remaining details require review in Detailed.'
    elif uncertain_end:
        reason = 'Source ends in a potentially incomplete fragment.'
    elif not getattr(entry, 'body_complete', False):
        reason = 'Retained source is a preview; original evidence may contain more.'
    elif len(selected) != len(segments):
        reason = 'Some source content is omitted; review Detailed.'
    elif has_unparsed:
        reason = 'Unparsed source content requires review in Detailed.'
    else:
        reason = 'All retained source segments represented; claims remain unverified.'
    return NarrativeCandidate(text, tuple(selected), complete, reason)
