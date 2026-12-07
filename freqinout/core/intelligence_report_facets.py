"""Pure, conservative reporting facets from retained text and metadata."""
from __future__ import annotations

from freqinout.core.report_computation_cache import cached_report_computation

import json
import re
from collections.abc import Mapping

from freqinout.core.commstat_sitrep import COMMSTAT_STATUS_FIELD_KEYS, expand_plus_shorthand, normalize_commstat_text
from freqinout.core.intelligence_report_geography import reported_states
from freqinout.core.js8_spotter_decode import split_spotter_form_text, parse_spotter_bracket_fields
from freqinout.core.js8_spotter_status import classify_spotter_status
from freqinout.core.impact_report_categories import SECTOR_HOMES
from freqinout.core.intelligence_aviation import aviation_impact
from freqinout.core.message_summary import local_ncs_effective_priority, local_ncs_reported_condition
from freqinout.core.reported_condition import most_serious_condition, declared_report_priority, ADVERSE_REPORT_PRIORITIES

_COLORS = {'1': 'green', '2': 'yellow', '3': 'red', '4': 'unknown', '5': 'unknown',
           'green': 'green', 'yellow': 'yellow', 'red': 'red', 'unknown': 'unknown'}
_FIELDS = {key.replace('_', ' '): key for key in COMMSTAT_STATUS_FIELD_KEYS}
_DECLARED = re.compile(r'(?im)^\s*(?:msg\s+)?(?:precedence|prec)\s*[:=]\s*(emergency|urgent|priority|immediate|flash|routine)\s*[.!]?\s*$')
_LABELED = re.compile(r'(?im)^\s*(overall|power|water|medical|communications|travel|internet|fuel|food|crime|civil[ _]unrest|political)\s*:\s*(green|yellow|red|unknown|[1-5])\s*$')
_REMARKS = re.compile(r'(?im)(?:^|[|\n])\s*remarks\s*:\s*')
_QUOTE = re.compile(r'(?im)^\s*(?:-{3,}\s*original message\s*-{3,}|>).*$', re.I)
_SIM_HEADER = re.compile(r'^[ \t]*(EXERCISE|EXERCIZE|DRILL|TEST(?:[ \t]+DEMO)?|TESTING)[ \t]*(?:[:|\-]|$)', re.I)

_COMMON = {'1':'green', '2':'yellow', '3':'red', '4':'unknown'}
_CELL = {'1':'green', '2':'yellow', '3':'yellow', '4':'red', '5':'unknown'}
_SPOTTER_FIELDS = {
    '301': ((1,'communications',_COMMON),(2,'communications',_CELL),(3,'communications',_COMMON),
            (4,'internet',_COMMON),(5,'water',_COMMON),(6,'power',_COMMON),
            (7,'fuel',_COMMON),(8,'communications',_COMMON)),
    '304': ((0,'communications',_COMMON),(1,'communications',_CELL),(2,'communications',_COMMON),
            (3,'internet',_COMMON),(4,'water',_COMMON),
            (5,'power',{'1':'green','2':'yellow','3':'yellow','4':'yellow','5':'red','6':'unknown'}),
            (6,'fuel',{'1':'green','2':'yellow','3':'yellow','4':'red','5':'unknown'}),
            (7,'communications',_COMMON)),
    '701B': ((4,'power',{'1':'green','2':'red','3':'yellow'}),
             (5,'communications',_COMMON),(6,'travel',_COMMON),(7,'resources',_COMMON)),
}


_RADIO_DECLARED = re.compile(r'(?im)^\s*(?:precedence|prec)\s*[:=]\s*(?:RR\s*[-–]\s*)?(routine)\s*[.!]?\s*$')
_DECODED_BOX = re.compile(r'(?m)^Box (\d+) - ([^:\n]+):[ \t]*\n')


def decoded_spotter_fields(text):
    """Recognize the supported decoded form; never turn its labels into events."""
    matches = list(_DECODED_BOX.finditer(text))
    if not matches or matches[0].start() != 0:
        return {}
    fields = {}
    names = {'1': 'Recipient (TO)', '3': 'Message Precedence', '5': 'Category Impacted', '13': 'Narrative'}
    for n, match in enumerate(matches):
        key, label = match.groups()
        if key in fields or (key in names and label.strip() != names[key]):
            return {}
        end = matches[n+1].start() if n+1 < len(matches) else len(text)
        fields[key] = text[match.end():end].strip()
    if not {'1', '3', '5', '13'} <= fields.keys():
        return {}
    return {'precedence': fields['3'], 'narrative': fields['13']}


def _spotter_sectors(form, response):
    buckets = {}
    for index, name, codes in _SPOTTER_FIELDS.get(form, ()):
        buckets.setdefault(name, []).append(codes.get(response[index:index+1], 'unknown'))
    result = {}
    for name, values in buckets.items():
        result[name] = ('red' if 'red' in values else 'yellow' if 'yellow' in values else
                        'green' if all(value == 'green' for value in values) else 'unknown')
    return result


def _metadata(value):
    if isinstance(value, Mapping): return dict(value)
    try:
        parsed = json.loads(value or '{}')
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _local_ncs_metadata(meta, nested, source_family):
    if str(source_family or '').strip().lower() != 'local_report':
        return {}
    for record in (meta, nested, _metadata(meta.get('entities')), _metadata(nested.get('entities'))):
        local = _metadata(record.get('local_ncs'))
        if str(local.get('source_app') or '').strip().casefold() == 'local ncs':
            return local
    return {}


@cached_report_computation
def reporting_facets(text, metadata=None, topics=(), source_family='', *, priority_policy=5, parent_text=None):
    """Return only explicit supported facts, with no file access or mutation."""
    if priority_policy >= 4 and parent_text and parent_text != text:
        return _scoped_item_facets(text, parent_text, metadata, topics, source_family, priority_policy)
    from freqinout.core.operator_report_text import report_text
    original_text = str(text or '')
    parsed = report_text(original_text, counted_header_newline=priority_policy >= 5)
    bad = not parsed['copy_key'] or any('reply boundary is ambiguous' in reason for reason in parsed['limitations'])
    text = '' if bad else parsed['authored_text']
    quote = _QUOTE.search(text)
    if quote and any('after the signature' in reason for reason in parsed['limitations']):
        text = ''; bad = True
        parsed['limitations'] += ('Signed and appended material has ambiguous quoted context.',)
    if quote:
        text = text[:quote.start()].rstrip()
    has_quote = bool(quote or parsed['quoted_text'])
    authored_text = text
    bulletin = None
    if priority_policy >= 4 and not bad:
        from freqinout.core.intelligence_bulletin import parse_bulletin
        bulletin = parse_bulletin(text)
        if bulletin.recognized:
            # Conditional fields are not transport/status/event facts. Retain
            # genuine message headers (including simulation declarations).
            prefix = text[:bulletin.items[0].start] if bulletin.items else ''
            text = prefix + '\n' + '\n'.join(item.text for item in bulletin.items)

    from freqinout.core.message_intelligence_items import classify_traffic_context, _present, _EXERCISE, _TEST
    context = classify_traffic_context(text)
    header_simulation = _SIM_HEADER.match(text)
    if header_simulation:
        simulation = 'test' if header_simulation.group(1).upper().startswith('TEST') else 'exercise'
    elif context.kind in ('exercise', 'test'):
        simulation = context.kind
    elif context.conflicted:
        simulation = 'exercise' if _present(_EXERCISE, text) else 'test' if _present(_TEST, text) else ''
    else:
        simulation = ''
    simulation_conflicted = context.conflicted or bool(header_simulation and context.kind not in ('unknown', simulation))
    meta = _metadata(metadata)
    nested = _metadata(meta.get('metadata'))
    trusted_condition_entities = _metadata(meta.get('inbox_condition_entities'))
    # Only parsed precedence fields and native receipt evidence are authority;
    # computed classification fields must never feed back into the Red rule.
    priority_metadata = {key: record[key] for record in (nested, meta)
                         for key in ('precedence','prec') if key in record}
    priority_metadata.update(trusted_condition_entities)
    source_priority = declared_report_priority(
        meta.get('inbox_condition_source_text') or original_text,
        priority_metadata, source_family)
    local_ncs = _local_ncs_metadata(meta, nested, source_family)
    legacy_declared = '' if has_quote or bad else str(nested.get('precedence') or nested.get('prec') or meta.get('precedence') or meta.get('prec') or '').strip().lower()
    declared_values = set() if has_quote or bad else {str(record.get(key) or '').strip().lower()
        for record in (nested, meta) for key in ('precedence', 'prec')}
    remark_boundary = _REMARKS.search(text)
    header = text[:remark_boundary.start()] if remark_boundary else text
    declarations = tuple(match.group(1).lower() for match in _DECLARED.finditer(header.replace('|','\n')))
    decoded = decoded_spotter_fields(text) if priority_policy >= 5 and not local_ncs else {}
    if priority_policy >= 5:
        declarations += tuple(match.group(1).lower() for match in _RADIO_DECLARED.finditer(header))
        if decoded.get('precedence', '').lower() in {'routine','priority','emergency','urgent','immediate','flash'}:
            declarations += (decoded['precedence'].lower(),)
    declared_values.update(declarations)
    if not legacy_declared and declarations:
        legacy_declared = declarations[0]
    priority_values = {'priority', 'urgent', 'emergency', 'immediate', 'flash'}
    legacy_priority = ('priority' if legacy_declared in priority_values else 'routine'
                       if legacy_declared == 'routine' else 'unknown')
    payload = _metadata(meta.get('raw_payload') or meta.get('payload'))
    nested_payload = _metadata(nested.get('raw_payload') or nested.get('payload'))
    sources = (nested, meta, payload, nested_payload)
    origin = next((str(record[key]).strip().upper() for record in sources
                   for key in ('relay_origin', 'origin_call', 'cssr_from') if record.get(key)), '')
    if bad or has_quote or not re.fullmatch(r'[A-Z0-9/]{3,32}', origin): origin = ''
    status, sectors, remarks, form_id, structured = 'unknown', {}, '', '', False
    uncertain_condition = False
    condition_evidence = ()
    file_priority = source_priority
    if file_priority:
        declared_values.add(file_priority)
    explicit_colors = set()
    limitations = list(parsed['limitations'])
    if has_quote: limitations.append('Quoted material excluded from report facets.')
    wire = normalize_commstat_text(text)
    marker = '{F%}' if '{F%}' in wire else '{&%}' if '{&%}' in wire else ''
    forwarded = marker == '{F%}' or any(
        str(record.get('subtype') or '').strip().upper() == 'COMMSTAT_FWD'
        or record.get('forwarded') in (True, 1, '1', 'true', 'True') for record in sources)
    if local_ncs:
        status = local_ncs_reported_condition(local_ncs) or 'unknown'
        form_id = 'LOCAL_NCS_REPORT'
        origin, forwarded = '', False
    elif marker:
        from freqinout.core.inbox_content_evidence import commstat_wire_fields
        condition_wire = commstat_wire_fields(text)
        code = expand_plus_shorthand(condition_wire[0]) if condition_wire else ''
        if len(code) == 12 and code.isdigit():
            structured, form_id = True, 'COMMSTAT_12'
            sectors = {name: _COLORS.get(color, 'unknown') for name, color in zip(COMMSTAT_STATUS_FIELD_KEYS, code)}
            status = sectors.pop('overall')
            remarks = condition_wire[1]
        else:
            limitations.append('CommStat status is incomplete or unsupported.')
    elif re.match(r'^\s*(?:F!|MCF)\d{3}[A-Z]?\b', text, re.I):
        form, response, remainder, _ = split_spotter_form_text(text)
        form_id = form.upper().removeprefix('F!')
        fields = parse_spotter_bracket_fields(remainder)
        free = re.sub(r'\b[A-Z0-9]{2}\[.*?\]', ' ', remainder, flags=re.I)
        remarks = ' '.join(part for part in (free.strip(), *(fields.get(k, '') for k in ('CM', 'DE', 'NA', 'NE', 'AV', 'RM'))) if part)
        spot_priority = str(fields.get('PR') or '').strip().lower()
        if spot_priority:
            declared_values.add(spot_priority)
        if legacy_priority == 'unknown' and spot_priority in priority_values | {'routine'}:
            legacy_priority = 'routine' if spot_priority == 'routine' else 'priority'
        if form_id == '701B' and re.fullmatch(r'[0-9]+', response or ''):
            spot_declared = {'1':'routine', '2':'priority', '3':'priority', '4':'priority'}.get(response[:1], 'unknown')
            declared_values.add(spot_declared)
            if legacy_priority == 'unknown':
                legacy_priority = spot_declared
        if form_id in {'104', '301', '304', '701B', '701C'}:
            structured = True
            from freqinout.core.inbox_content_evidence import spotter_response_is_valid
            safe = response if spotter_response_is_valid(form_id, response) else ''
            sectors = _spotter_sectors(form_id, safe)
            if form_id == '304':
                status = ('red' if 'red' in sectors.values() else 'yellow' if 'yellow' in sectors.values() else
                          'green' if sectors and all(v == 'green' for v in sectors.values()) else 'unknown')
            else:
                status = classify_spotter_status(form_id, safe)[0]
            if status == 'unknown': limitations.append('Spotter status is incomplete or unknown.')
        elif form_id == '103':
            structured = True
            weather = {'1':'Sunny','2':'Partly cloudy','3':'Cloudy','4':'Light rain','5':'Moderate rain',
                       '6':'Heavy rain','7':'Snow','8':'Sleet or ice','9':'Thunderstorms','A':'Severe weather expected'}
            temp = {'1':'Below 0F','2':'0F–32F','3':'32F–55F','4':'55F–75F','5':'75F–85F','6':'85F–95F','7':'Above 95F'}
            pieces = []
            if len(response) > 2 and response[2].upper() in weather: pieces.append('Forecast: '+weather[response[2].upper()])
            if len(response) > 3 and response[3] in temp: pieces.append('Expected high: '+temp[response[3]])
            remarks = '; '.join((*pieces, remarks)) if remarks else '; '.join(pieces)
    elif decoded:
        structured, form_id = True, 'DECODED_SPOTTER'
        remarks = decoded.get('narrative', '')
    else:
        observed = {}
        for match in _LABELED.finditer(header.replace('|','\n')):
            key = _FIELDS[match.group(1).lower().replace('_', ' ')]
            observed.setdefault(key, set()).add(_COLORS[match.group(2).lower()])
        fields = {key: next(iter(colors)) if len(colors) == 1 else 'unknown' for key, colors in observed.items()}
        explicit_colors.update(fields.values())
        if any(len(colors) > 1 for colors in observed.values()):
            limitations.append('Conflicting status fields remain unknown.')
            uncertain_condition = True
        if fields:
            structured, form_id = True, 'DECODED_STATUS'
            status = fields.pop('overall', 'unknown'); sectors = fields
            if any(len(colors) > 1 for colors in observed.values()): status = 'unknown'
            remarks = text[remark_boundary.end():].strip() if remark_boundary else ''
    # Both workspaces consume the same retained structured evidence. Decoded
    # presentation text is never the authority for an original wire response.
    if not bad and not has_quote and not local_ncs:
        from freqinout.core.inbox_content_evidence import content_evidence, spotter_wire_response, commstat_wire_fields
        from freqinout.core.message_projection_payload import ProjectedMessagePayload
        condition_entities = {**nested, **meta, **_metadata(meta.get('inbox_condition_entities'))}
        for key in ('priority','status','severity','reported_status','reporting_facets'):
            if key not in trusted_condition_entities:
                condition_entities.pop(key, None)
        family = str(source_family or '').strip().lower()
        if not family:
            family = 'commstat' if marker or form_id == 'DECODED_STATUS' else 'spotter' if form_id else ''
        condition_type = str(meta.get('inbox_condition_message_type') or ('F!' + form_id if form_id in {'103','104','301','304','701B','701C'} else ''))
        evidence = content_evidence(ProjectedMessagePayload('', '', family,
            message_type=condition_type, body_preview=text, entities=condition_entities))
        condition_evidence = evidence.evidence
        for candidate in (condition_entities.get('commstat_raw_evidence'),
                          condition_entities.get('commstat_decoded_evidence')):
            native_wire = commstat_wire_fields(str(candidate or ''))
            if native_wire:
                native_code = expand_plus_shorthand(native_wire[0])
                sectors = {name: _COLORS.get(color, 'unknown')
                           for name, color in zip(COMMSTAT_STATUS_FIELD_KEYS, native_code)}
                status = sectors.pop('overall', 'unknown')
                remarks = native_wire[1]
                form_id = 'COMMSTAT_12'
                break
        # Existing native projections may retain only human-readable answers in
        # their body. Recover sector details from the same exact original used
        # by the Inbox filter, without replacing the authored display text.
        declared_form = condition_type if condition_type.startswith(('F!','MCF')) else ''
        for candidate in (condition_entities.get('spotter_raw_evidence'), text):
            native_form, native_response = spotter_wire_response(str(candidate or ''), declared_form)
            if native_form:
                if not structured:
                    remarks = text
                sectors = _spotter_sectors(native_form, native_response)
                form_id = native_form
                break
        if evidence.conditions:
            status = most_serious_condition((status, *sectors.values(), evidence.reported_condition))
            if evidence.reported_condition != 'unknown':
                structured = True
        elif evidence.evidence:
            uncertain_condition = True
    status = most_serious_condition((status, *sectors.values(), *explicit_colors))
    if uncertain_condition and status == 'green':
        status = 'unknown'
    reported_status = status
    if file_priority in ADVERSE_REPORT_PRIORITIES:
        status = 'red'
        reason = f'Declared precedence: {file_priority.title()} (Red filter)'
        condition_evidence = tuple(dict.fromkeys((*condition_evidence, reason)))
    # A reported adverse condition outranks routine precedence. Green evidence
    # supplies routine only when no explicit priority or adverse status exists.
    colors = {status, *sectors.values(), *explicit_colors}
    priority = ('priority' if declared_values & priority_values or colors & {'red', 'yellow'}
                else 'routine' if 'routine' in declared_values or 'green' in colors
                else 'unknown')
    if priority_policy == 2:
        priority = legacy_priority
    if bulletin and bulletin.recognized:
        if any(item.priority for item in bulletin.items):
            priority = 'priority'
        limitations.extend(bulletin.limitations)
    if local_ncs:
        captured_priority = str(local_ncs.get('priority') or '').strip().upper()
        declared_values = {captured_priority.lower()}
        priority = local_ncs_effective_priority(local_ncs)
    category_statuses = {}
    for sector, color in sectors.items():
        home = SECTOR_HOMES.get(sector)
        if home:
            category_statuses.setdefault(home[0], set()).add(color)
    category_statuses = {key: tuple(sorted(value)) for key, value in category_statuses.items()}
    from freqinout.core.impact_report_categories import CATEGORY_TOPICS
    from freqinout.core.message_intelligence import collect_topic_evidence
    event_text = '\n'.join(item.text for item in bulletin.items) if bulletin and bulletin.recognized else remarks if decoded else text
    authored_topics = collect_topic_evidence({'body': event_text + '\n' + remarks})
    categories = set(category_statuses)
    if priority_policy >= 5 and aviation_impact(event_text):
        categories.add('Infrastructure')
    categories.update(category for category, members in CATEGORY_TOPICS.items() if any(topic in authored_topics for topic in members))
    if bulletin and bulletin.recognized:
        from freqinout.core.impact_report_policy import _bulletin_route
        categories.update(_bulletin_route(item.text)[0] for item in bulletin.items)
    result = {'priority': priority, 'status': status, 'sectors': sectors, 'states': reported_states(event_text if priority_policy >= 4 else text),
            'reported_status': reported_status, 'condition_evidence': condition_evidence,
            'remarks': remarks, 'structured': structured, 'form_id': form_id, 'origin_call': origin,
            'forwarded': forwarded,
            'categories': tuple(sorted(categories)), 'category_statuses': category_statuses, 'quoted': has_quote,
            'authored_text': authored_text if priority_policy >= 4 else text,
            'simulation': simulation, 'simulation_conflicted': simulation_conflicted,
            'limitations': tuple(limitations)}
    if priority_policy != 2:
        result['declared_priority'] = tuple(sorted(declared_values & (priority_values | {'routine'})))
    if priority_policy >= 4:
        result['bulletin_recognized'] = bool(bulletin and bulletin.recognized)
        result['bulletin_priority'] = bool(not local_ncs and bulletin and any(item.priority for item in bulletin.items))
    if priority_policy >= 5:
        result['content_usable'] = not bad
    if priority_policy >= 7 and structured:
        from freqinout.core.intelligence_report_locations import source_states
        result['states'] = source_states(text, result)
    if local_ncs:
        from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
        affected_state = str(local_ncs.get('affected_state') or '').strip().upper()
        if affected_state not in STATE_TO_FEMA_REGION:
            affected_state = ''
        if affected_state and set(result['states']) - {affected_state}:
            result['limitations'] += ('Affected state differs from geography in the authored report text.',)
        result['states'] = (affected_state,) if affected_state else ()
        result.update(affected_state=affected_state,
                      affected_area=str(local_ncs.get('affected_area') or '').strip(),
                      captured_priority=captured_priority,
                      confirmed_state=str(local_ncs.get('confirmed_state') or '').strip())
    return result


def _scoped_item_facets(text, parent_text, metadata, topics, family, policy):
    """Bind legacy split children to their unchanged parent's authored spans.

    No regrouping or item identity changes: saved evidence and manual grouping
    remain intact. Ambiguous mappings fail closed instead of guessing context.
    """
    from freqinout.core.operator_report_text import report_text
    from freqinout.core.intelligence_bulletin import parse_bulletin
    parsed=report_text(str(parent_text), counted_header_newline=policy >= 5)
    parent=reporting_facets(str(parent_text),metadata,topics,family,priority_policy=policy)
    raw_parent=str(parent_text).replace('\r\n','\n').replace('\r','\n').replace('\\n','\n')
    text=str(text).replace('\r\n','\n').replace('\r','\n')
    blocked=not parsed['copy_key'] or parsed['quote_only'] or any('reply boundary is ambiguous' in s for s in parsed['limitations'])
    bulletin=parse_bulletin(parsed['authored_text'])
    start=raw_parent.find(text)
    if start<0 or raw_parent.find(text,start+1)>=0:
        blocked=True
    selected=[]
    if not blocked and bulletin.recognized:
        for span in bulletin.items:
            offset=raw_parent.find(span.text)
            if offset<0 or raw_parent.find(span.text,offset+1)>=0:
                continue
            if start<=offset and offset+len(span.text)<=start+len(text):
                selected.append(span)
        scoped='PRIORITY ITEMS:\n'+'\n'.join(f'{n}. {span.text}' for n,span in enumerate(selected,1)) if selected else ''
        blocked=not bool(selected)
    elif not blocked:
        scoped=text if text in parsed['authored_text'] else ''
        blocked=not bool(scoped)
    else:scoped=''
    result=reporting_facets(scoped,metadata,topics,family,priority_policy=policy)
    if bulletin.recognized and result['form_id'] != 'LOCAL_NCS_REPORT':
        result['bulletin_priority']=any(span.priority for span in selected)
        if result['bulletin_priority']:
            result['priority']='priority'
        elif not (set(result.get('declared_priority',()))-{'routine'}) and not ({result['status'],*result['sectors'].values()} & {'red','yellow'}):
            result['priority']='routine' if 'routine' in result.get('declared_priority',()) else 'unknown'
    if bulletin.recognized and not parent['simulation_conflicted']:
        result['simulation']=parent['simulation']
        result['simulation_conflicted']=False
    result['source_blocked']=blocked
    if blocked:
        result['limitations']+=('Split source is outside an unambiguous authored parent region.',)
    return result
