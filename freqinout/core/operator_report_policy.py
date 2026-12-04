"""Versioned operator-report presentation; received entries remain immutable."""
from __future__ import annotations
from dataclasses import replace
import re

from freqinout.core.message_intelligence import collect_topic_evidence, TOPIC_TAXONOMY
from freqinout.core.traffic_summary_narrative_facts_v1 import narrative_for_entry
from freqinout.core.traffic_summary_facts_v1 import primary_report_topic
from freqinout.core.traffic_report_privacy import public_report_text

POLICY_KEY = 'operator_report_v1'
_QUALIFIER = re.compile(r'^(?:no\b|without\b|until\b|through\b|according to\b|it (?:remains|will)|(?:reopens?|restored)\b)',re.I)
_CONTEXT = re.compile(r'\b(?:false|untrue|incorrect|retract\w*|correction|unconfirmed|uncertain|conflict\w*|den(?:y|ies|ied)|not|no|without|may|might|alleged|suspected|report was|report is|remains open)\b', re.I)
_UPDATE = re.compile(r'\b(?:correction|update|reopen\w*|restor\w*|retract\w*|cancel\w*|confirmed|unconfirmed|remains|still|now (?:open|closed))\b', re.I)
_ACK = re.compile(r'^(?:(?:thank(?:s| you)(?: sir)?|received|ack(?:nowledged)?|i got this|copy|roger)[.!* ]*)$',re.I)
_SERVICE = re.compile(r'\b(?:power|electric\w*|water|utility|pipeline|internet|telecom\w*|server\w*|cloud|rail|road|bridge|dam)\b', re.I)
_IMPACT = re.compile(r'\b(?:outage\w*|disrupt\w*|clos\w*|down|fail\w*|damag\w*|explosion|fire|reopen\w*|restor\w*|shutdown)\b', re.I)


def _spans(text):
    """Operator policy only: retain sentence boundaries after UTC times.

    Decimal points have no following space. Common titles and dotted initials
    remain intact; uncertain segmentation is presentation, never copy identity.
    """
    start=0
    for match in re.finditer(r'[;\n|]+|[.!?](?=\s+[A-Za-z])',text):
        if match.group() == '.':
            token=text[:match.start()].split()[-1] if text[:match.start()].split() else ''
            if token.lower() in {'mr','mrs','ms','dr','st','jr','sr','vs'} or re.fullmatch(r'(?:[A-Za-z]\.)+[A-Za-z]',token): continue
        yield start,match.end()
        start=match.end()
    yield start,len(text)

_ROUTINE = re.compile(r'(?:[A-Za-z /]+:\s*)?no new (?:messages|reports|traffic|developments)[.! ]*',re.I)


def enabled(snapshot):
    return (snapshot.item_diagnostics.get(POLICY_KEY) or {}).get('version') == 1


def frames_for_report(snapshot, facts, *, cancelled=None):
    from freqinout.core.operator_report_text import report_text
    options = snapshot.item_diagnostics[POLICY_KEY]
    selected_topics = tuple(options.get('topics', ())) or ((options['topic'],) if options.get('topic') else ())
    units = {}
    for unit in facts.units:
        for key in unit.entry_ids: units.setdefault(key, []).append(unit)
    grouped = {}; frames = []
    for entry in snapshot.entries:
        if cancelled and cancelled():
            from freqinout.core.traffic_summary import SummaryCancelled
            raise SummaryCancelled('Report cancelled')
        raw = entry.body_text or entry.excerpt
        parsed = report_text(raw)
        body = parsed['authored_text'].strip()
        if _ROUTINE.fullmatch(body): continue
        if parsed['quote_only'] or not body or _ACK.fullmatch(body) or any('reply boundary is ambiguous' in reason for reason in parsed['limitations']): continue
        inferred = collect_topic_evidence({'body':body})
        reference = collect_topic_evidence({'body':parsed['quoted_text']}) if parsed['quoted_text'] else {}
        for selected in selected_topics or ('',):
            body=parsed['authored_text'].strip()
            support_pieces=[body]
            if selected:
                pieces = [body[a:b].strip() for a,b in _spans(body) if body[a:b].strip() and not _ROUTINE.fullmatch(body[a:b].strip())]
                indices = {n for n,piece in enumerate(pieces) if selected in collect_topic_evidence({'body':piece})
                    or (selected == 'Infrastructure' and _SERVICE.search(piece) and _IMPACT.search(piece))}
                if not indices and selected in reference and _UPDATE.search(body):
                    # Quotation supplies the subject only; retain the authored
                    # correction and never republish the old quoted assertion.
                    body = 'Update to quoted '+selected+' report: '+body
                    pieces = [body]; indices={0}
                if not indices: continue
                # Follow the selected passage through its referential update,
                # retraction, impact or uncertainty. A distinct topic's clause
                # cannot enter merely because it contains "may" or "no".
                for n in tuple(indices):
                    following=n+1
                    while following < len(pieces):
                        piece=pieces[following]
                        topics=collect_topic_evidence({'body':piece})
                        qualifier=bool(_CONTEXT.search(piece) or _QUALIFIER.search(piece) or _UPDATE.search(piece))
                        other=bool(topics and selected not in topics)
                        if not qualifier or (other and not re.search(r'^(?:no|without)\s+(?:reported\s+)?(?:injur|casualt|death)',piece,re.I)): break
                        indices.add(following);following+=1
                support_pieces=[pieces[n] for n in sorted(indices)]
                body = ' '.join(support_pieces)
                topic = selected
            else:
                topic = primary_report_topic(replace(entry,body_text=body,excerpt=body))
                if not any(u.mandatory for u in units.get(entry.message_id, ())) and not collect_topic_evidence({'body':body}):
                    continue
            candidate = narrative_for_entry(replace(entry,body_text=body,excerpt=body))
            text = public_report_text('Reported: '+body).strip()
            if not text: continue
            # Full semantic payload determines equivalence, never an excerpt or
            # rounded/fuzzy similarity. Same wording does not imply confirmation.
            key = (topic, parsed['copy_key'], snapshot.scope.traffic_mode)
            if not parsed['copy_key']: key += (entry.message_id,)
            if key not in grouped:
                frame = {'topic':topic,'text':text,'entry_ids':(), 'unit_ids':(), 'source_spans':(),
                    'source_detail':bool(parsed['limitations']) or not candidate.complete,
                    'reason':'Selected received content; matching copies retain all source references.',
                    'kind':'operator_report'}
                grouped[key]=frame; frames.append(frame)
            frame = grouped[key]
            frame['entry_ids'] += (entry.message_id,)
            exact_spans=[]
            for piece in support_pieces:
                offset=raw.find(piece)
                if offset>=0 and raw.find(piece,offset+1)<0: exact_spans.append((entry.message_id,offset,offset+len(piece)))
            support_ids={f['fact_id'] for f in facts.facts if f['entry_id']==entry.message_id and any(a<=f['start'] and f['end']<=b for _,a,b in exact_spans)}
            supporting_units=[u.unit_id for u in units.get(entry.message_id,()) if (u.support_fact_ids or u.fact_ids) and set(u.support_fact_ids or u.fact_ids)<=support_ids]
            frame['unit_ids']=tuple(dict.fromkeys((*frame['unit_ids'],*supporting_units)))
            if not exact_spans:
                frame['source_detail']=True
            frame['source_spans'] += tuple(exact_spans)
            frame['reason']='Selected authored content; source spans locate supporting text, with full items retained for context.'
    frames.sort(key=lambda frame: TOPIC_TAXONOMY.index(frame['topic']) if frame['topic'] in TOPIC_TAXONOMY else 99)
    for n,frame in enumerate(frames,1): frame['finding_id']=f'F{n:03d}'
    return {'policy_version':1,'source_hash':facts.snapshot_hash,'frames':tuple(frames)}


def render_operator_report(snapshot, *, target_minutes=1.5, notes='', rf_style='standard'):
    """Full outgoing text with a small protected identity and count block."""
    from freqinout.core.traffic_summary_brief_v4 import BriefResult
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    from freqinout.core.traffic_summary_concise_v2 import tighten
    import datetime as dt
    start=dt.datetime.fromtimestamp(snapshot.scope.start_ts,dt.timezone.utc).strftime('%d %b %Y %H:%M')
    end=dt.datetime.fromtimestamp(snapshot.scope.end_ts,dt.timezone.utc).strftime('%d %b %Y %H:%M')
    station=snapshot.station_callsign or 'Unknown'
    lines=(["EXERCISE EXERCISE EXERCISE"] if snapshot.scope.traffic_mode == 'exercise' else [])+[f'TRAFFIC REPORT DE {station}',f'{start} – {end} UTC',
        'COMMSPLAN-TRAFFIC-SUMMARY:v1:'+snapshot.report_id,'Received claims; unverified.','']
    frames=snapshot.narrative_ledger['frames']
    for frame in frames:
        text=re.sub(r'\s+',' ',public_report_text(frame['text'])).strip()
        if rf_style != 'standard': text=tighten(text)
        lines += [f"{frame['topic']}: {text} [{frame['finding_id']}]",'']
    if not frames: lines.append('No topic-relevant development was extracted from the selected reports.')
    if notes: lines += ['OPERATOR NOTES',public_report_text(notes),'']
    if rf_style == 'standard':
        lines += ['[COMPUTED COUNTS]',f'{len(frames)} developments; {len(snapshot.entries)} received items.', '[/COMPUTED COUNTS]']
    lines.append('end report de '+station)
    text='\n'.join(lines)+'\n'
    return BriefResult(text,(),{'target_seconds':target_minutes*60,'operator_report':1},estimate_airtime_seconds(text))
