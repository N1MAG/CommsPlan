"""Public-handling intelligence products, frozen separately from source facts.

Policy1/schema7 keeps existing topics and narrative policy. Analyst judgments
are not parsed into fact units, source counts, incident status or conditions.
"""
from __future__ import annotations

from freqinout.core.report_computation_cache import report_computation_scope

from dataclasses import asdict, replace
import datetime as dt
import json
import sqlite3
import time
import uuid

from freqinout.core.intelligence_incidents import digest
from freqinout.core.intelligence_analyst import ASSESSMENT_FIELDS
from freqinout.core.message_intelligence import TOPIC_TAXONOMY
import math
import re

PRODUCTS = {'shift':'SHIFT BRIEF', 'topic':'TOPIC BRIEF',
            'incident':'INCIDENT UPDATE', 'research':'RESEARCH PACKET'}


def _quality_record(db_path,incident_id,group,as_of):
    from freqinout.core.intelligence_evidence_quality import read_evidence_quality
    quality=read_evidence_quality(db_path,incident_id=incident_id,group=group,now=as_of)
    return {'incident_id':incident_id,'group':group,'incident_revision':quality['incident_revision'],
        'quality_revision':quality['quality_revision'],'metrics':quality['metrics'],
        'source_keys':sorted(m['key'] for m in quality['view']['members']),
        'rows':quality['rows'],
        'official_context_items':sum(bool((r.get('official_context') or {}).get('usable')) for r in quality['rows']),
        'review_needed':quality['review_needed'],'limitations':quality['reasons'],
        'radio_lead_seconds':None}


def _quality_metrics(rows,entries):
    """Reproduce denominators/lineage counts from frozen reviewed inputs."""
    by_item={e.item_id:e for e in entries};origins=set();parents=set();union={};copies=unknown=0
    def root(node):
        union.setdefault(node,node)
        while union[node]!=node:
            union[node]=union[union[node]];node=union[node]
        return node
    seen=set()
    for row in rows:
        if row['item_id'] not in by_item or row['evidence_key'] in seen:
            raise ValueError('Quality input repeats or extends outside selected sources')
        seen.add(row['evidence_key']);e=by_item[row['item_id']];parents.add(e.parent_message_id or e.message_id)
        lineage=row['lineage'];status=lineage['status']
        if status=='established_distinct':
            origins.add(lineage['origin_id'])
            origin=('origin',lineage['origin_id'].casefold())
            reporter=('reporter',' '.join(lineage['original_reporter'].casefold().split()))
            union[root(origin)]=root(reporter)
        elif status=='known_copy':copies+=1
        elif status=='unknown':unknown+=1
        else:raise ValueError('Unsupported frozen reviewed lineage')
    return {'linked_items_in_group':len(rows),'parent_messages_in_group':len(parents),
        'reviewed_distinct_origins':len({root(('origin',row['lineage']['origin_id'].casefold()))
            for row in rows if row['lineage']['status']=='established_distinct'}),
        'reviewed_originated_reports':len(origins),'known_copy_items':copies,'unknown_origin_items':unknown}


def _entry_from_state(conn, state):
    from freqinout.core.intelligence_analyst import entry_evidence
    from freqinout.core.traffic_summary_incidents_v1 import _entry
    ev=entry_evidence(conn, state['entry_id'])
    entry=_entry({'evidence':asdict(ev)})
    return replace(entry, event_places=(state['place'],) if state['place'] else (),
                   provenance='imported', direction='incoming')


def _source_matches(entry, evidence):
    return (entry.item_id==evidence.item_id and (entry.body_text or entry.excerpt)==evidence.text
            and entry.traffic_context==evidence.context and not entry.context_conflicted
            and entry.event_ts==evidence.event_ts and entry.received_ts==evidence.received_ts
            and entry.group_name==evidence.group_name and entry.source_family==evidence.source_family)


def _source_revision(conn, entry):
    from freqinout.core.intelligence_incident_store import current_evidence
    if entry.item_id:
        ev=current_evidence(conn,entry.item_id)
        if not _source_matches(entry,ev):
            raise ValueError('Source changed during product generation; regenerate')
        return {'source_entry_id':entry.message_id,'kind':'item','id':entry.item_id,'hash':ev.key}
    row=conn.execute('''SELECT source_family,content_hash,event_ts,received_ts,from_call,group_name,
        state_code,grid,subject,body_preview,topics_json,entities_json,intelligence_json
        FROM message_projection WHERE message_id=? AND deleted=0 AND archived=0 AND inbox_visible=1''',
        (entry.parent_message_id or entry.message_id,)).fetchone()
    if not row:
        raise ValueError('Source hidden or withdrawn; regenerate the product')
    return {'source_entry_id':entry.message_id,'kind':'parent','id':entry.parent_message_id or entry.message_id,
            'hash':digest(tuple(row))}


def _selected_entry(state, scope):
    from freqinout.core.message_intelligence_items import TrafficContext, intelligence_eligible
    return (scope.start_ts<=state['created_ts']<scope.end_ts
        and (not scope.groups or state['group'] in scope.groups)
        and (not scope.sources or 'local_report' in scope.sources)
        and not scope.radio_ids and not scope.states
        and intelligence_eligible(TrafficContext(**state['context']), exercise_mode=scope.traffic_mode=='exercise'))


def _assessment_record(conn, incident_id, entries, *, selected_incident=False):
    from freqinout.core.intelligence_analyst import assessment_view
    from freqinout.core.intelligence_incident_store import current_state, current_evidence
    assessment=assessment_view(conn, incident_id)
    accepted=assessment['accepted']
    if not accepted:
        return None
    state=current_state(conn, incident_id)
    entry_by_item={e.item_id:e for e in entries if e.item_id}
    citations=[]
    for member in state['members']:
        ev=current_evidence(conn, member['evidence']['item_id'])
        entry=entry_by_item.get(ev.item_id)
        if entry is None or not _source_matches(entry, ev):
            # A quoted assessment cannot outrun its frozen source scope.
            return None
        citations.append(entry.message_id)
    return {'state':accepted, 'stale':assessment['stale'], 'source_entry_ids':sorted(set(citations))}


def _incident_base(db_path,scope,incident_id,station_callsign,cancelled):
    """Select the incident before inventory; unrelated exercises cannot block it."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    from freqinout.core.intelligence_incidents import incident_view
    from freqinout.core.traffic_summary_incidents_v1 import _selected, _selected_filters, _frames, _entry, scope_key
    from freqinout.core.traffic_summary import SummarySnapshot, _cancel
    if scope.states:
        raise ValueError('Incident state filtering needs reviewed event geography; choose group/source scope')
    now=time.time();conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN');_cancel(cancelled)
        state=current_state(conn,incident_id)
        from freqinout.core.intelligence_receipts import incident_contains_receipt
        if incident_contains_receipt(conn, state):
            raise ValueError('Incident evidence requires review before generating a new report')
        if state.get('superseded_by'):
            raise ValueError('Incident was merged; select its surviving incident')
        if (scope.traffic_mode=='normal') != (state['partition']=='normal'):
            raise ValueError('Incident traffic context differs from the selected report')
        available=available_evidence_keys(conn,state)
        selected=[m for m in state['members'] if _selected(m,scope)]
        if not selected:
            raise ValueError('Selected incident has no current dated source evidence in this scope')
        view=incident_view(dict(state,members=selected),available_keys=available,now=now)
        if view['unavailable_members']:
            raise ValueError('Correct unavailable incident source links before generating an outgoing product')
        view.update(correction_version=state.get('correction_version',0),
            partial_source_scope=any(not _selected_filters(m,scope) for m in state['members']))
        unknown=sorted(m['key'] for m in state['members'] if m['key'] in available
            and _selected_filters(m,scope) and not m['evidence']['received_ts'])
        ctx=dict(policy_version=1,mode='current',scope_key=scope_key(scope),window=[scope.start_ts,scope.end_ts],
            as_of=now,views=[view],prior_accepted_id='',prior_scope_key='',prior_window=None,prior_views=[],
            baseline_reason='',unknown_receipt_keys=unknown,prior_unknown_receipt_keys=[],
            report_station=station_callsign,baseline_certificate=None)
        ctx['frames']=_frames(ctx)
        entries=tuple(_entry(m) for m in view['members'])
        return SummarySnapshot(str(uuid.uuid4()),dt.datetime.now(dt.timezone.utc).isoformat(),scope,entries,(),
            len({e.parent_message_id for e in entries}),schema_version=6,station_callsign=station_callsign,
            incident_context=ctx)
    finally:
        conn.close()


def generate_product_summary(db_path, scope, *, product='shift', topic='', incident_id='',
                             station_callsign='', cancelled=None, reference_root=None):
    from freqinout.core.traffic_summary import generate_summary, freeze_reporting_snapshot, SummaryLimitError, _cancel
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.intelligence_analyst import current_entry
    if product not in PRODUCTS or scope.traffic_mode=='all':
        raise ValueError('Choose one intelligence product and one traffic context')
    if (product=='topic' and topic not in TOPIC_TAXONOMY) or (product!='topic' and topic):
        raise ValueError('Choose an existing topic for a Topic Brief only')
    if (product=='incident') != bool(incident_id):
        raise ValueError('Select one reviewed incident for an Incident Update only')
    if product=='incident':
        base=_incident_base(db_path,scope,incident_id,station_callsign,cancelled)
    else:
        base=generate_summary(db_path,scope,station_callsign=station_callsign,
                              reference_root=reference_root,cancelled=cancelled)
    entries=list(base.entries)
    if topic:
        entries=[e for e in entries if topic in e.topics]
    ctx={'policy_version':1, 'product':product, 'topic':topic, 'incident_id':incident_id,
         'audience':'public', 'as_of':time.time(), 'entry_revisions':[], 'assessments':[],
         'source_revisions':[],
         'quality':[],
         'limitations':['Stored times do not prove RF acquisition; analyst entries use creation time.',
                       'Counts cover selected eligible items and parents; other traffic and restricted content are not counted.',
                       'Needs are reported needs; silence establishes neither recovery nor normal conditions.']}
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN')
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'intelligence_entry_revisions' in tables:
            if product!='incident':
                rows=conn.execute('''SELECT r.entry_id FROM intelligence_entry_revisions r
                    WHERE revision=(SELECT MAX(n.revision) FROM intelligence_entry_revisions n WHERE n.entry_id=r.entry_id)
                    AND json_extract(state_json,'$.handling')='public'
                    AND json_extract(state_json,'$.withdrawn')=0
                    AND json_extract(state_json,'$.created_ts')>=? AND json_extract(state_json,'$.created_ts')<?
                    ORDER BY revision LIMIT ?''',(scope.start_ts,scope.end_ts,scope.max_records+1)).fetchall()
                if len(rows)>scope.max_records:
                    raise SummaryLimitError('Too many analyst entries; narrow the period')
                for row in rows:
                    _cancel(cancelled)
                    state=current_entry(conn,row[0])
                    if _selected_entry(state,scope) and (not topic or topic in state['topics']):
                        entries.append(_entry_from_state(conn,state))
            for entry in entries:
                if entry.item_id.startswith('analyst:'):
                    state=current_entry(conn,entry.item_id.partition(':')[2])
                    from freqinout.core.intelligence_analyst import entry_evidence
                    ev=entry_evidence(conn,state['entry_id'])
                    if not _source_matches(entry,ev):
                        raise ValueError('Analyst source changed during generation; regenerate')
                    ctx['entry_revisions'].append({'entry_id':state['entry_id'],'revision':state['revision'],
                        'state_hash':digest(state),'source_entry_id':entry.message_id})
        if len(entries)>scope.max_records:
            raise SummaryLimitError('Too much source evidence; narrow the product scope')
        for entry in entries:
            _cancel(cancelled)
            ctx['source_revisions'].append(_source_revision(conn,entry))
        if 'intelligence_assessment_revisions' in tables:
            rows=conn.execute('''SELECT incident_id FROM intelligence_assessment_revisions
                WHERE (?='' OR incident_id=?) GROUP BY incident_id
                ORDER BY MAX(revision) DESC LIMIT 201''',(incident_id,incident_id)).fetchall()
            if len(rows)>200:
                raise SummaryLimitError('More than200 assessed incidents; select one Incident Update')
            for row in rows:
                _cancel(cancelled)
                if incident_id and row[0]!=incident_id:
                    continue
                record=_assessment_record(conn,row[0],entries)
                if record:
                    ctx['assessments'].append(record)
        from freqinout.core.traffic_summary_status_v1 import freeze_status_diagnostics
        status_diagnostics = freeze_status_diagnostics(conn, entries, base.item_diagnostics)
        conn.rollback()
    finally:
        conn.close()
    # Quality is a separate frozen read, stamped as-of and source-revision
    # checked below. No remote refresh or broad global quality inventory runs.
    quality_pairs=[]
    by_id={e.message_id:e for e in entries}
    for record in ctx['assessments']:
        for group in sorted({by_id[key].group_name.strip().lstrip('@').upper() for key in record['source_entry_ids']}):
            quality_pairs.append((record['state']['incident_id'],group))
    if product=='incident':
        quality_pairs.extend((incident_id,g) for g in sorted({e.group_name.strip().lstrip('@').upper() for e in entries}))
    quality_pairs=list(dict.fromkeys(quality_pairs))
    if len(quality_pairs)>16:
        ctx['limitations'].append('Additional group quality requires a narrower product scope; first16 group/incident reviews retained.')
    for identity,group in quality_pairs[:16]:
        _cancel(cancelled)
        quality=_quality_record(db_path,identity,group,ctx['as_of'])
        if not set(quality['source_keys'])<={r['hash'] for r in ctx['source_revisions'] if r['kind']=='item'}:
            ctx['limitations'].append('Group quality outside the selected source window/scope is omitted.')
            continue
        if product=='incident' and quality['incident_revision']!=base.incident_context['views'][0]['revision']:
            raise ValueError('Incident changed while loading quality; regenerate')
        ctx['quality'].append(quality)
    if product=='topic':
        ctx['limitations'].append('Other linked topics: '+(', '.join(sorted({t for e in entries for t in e.topics if t!=topic})) or 'none retained')+'.')
    if scope.states:
        ctx['limitations'].append('State-filtered product omits analyst entries without reviewed structured state metadata.')
    parents={e.parent_message_id or e.message_id for e in entries}
    diagnostics=status_diagnostics
    diagnostics.update(indexed_parents=len({e.parent_message_id for e in entries if e.item_id}),
        legacy_parents=len({e.parent_message_id or e.message_id for e in entries if not e.item_id}),
        total_items=len(entries),excluded_items=0)
    return freeze_reporting_snapshot(replace(base,report_id=str(uuid.uuid4()),
        generated_utc=dt.datetime.now(dt.timezone.utc).isoformat(),schema_version=7,
        entries=tuple(entries),raw_count=len(parents),exclusions=(),context_exclusions=(),
        item_diagnostics=diagnostics,
        source_coverage=tuple('Selected source family: '+f for f in sorted({e.source_family for e in entries})),
        analyst_context=ctx,content_hash='',fact_ledger={},narrative_ledger={}),cancelled=cancelled)


def validate_product_context(snapshot):
    ctx=snapshot.analyst_context
    if (snapshot.schema_version!=7 or not isinstance(ctx,dict) or ctx.get('policy_version')!=1
            or ctx.get('product') not in PRODUCTS or ctx.get('audience')!='public'
            or (snapshot.scope.traffic_mode=='all' and not (snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version') in (2,3,4,5,6,7))):
        raise ValueError('Unsupported frozen analyst product or handling audience')
    if len(json.dumps(ctx).encode())>4194304:
        raise ValueError('Analyst product context exceeds4MiB')
    from freqinout.core.impact_report_policy import enabled as impact_enabled,validate_context
    if impact_enabled(snapshot):validate_context(snapshot)
    product=ctx['product'];topic=ctx['topic']
    if type(ctx.get('as_of')) not in (int,float) or not math.isfinite(ctx['as_of']) or ctx['as_of']<=0:
        raise ValueError('Product requires a finite review time')
    if (product=='topic' and topic not in TOPIC_TAXONOMY) or (product!='topic' and topic):
        raise ValueError('Product topic differs from its selection policy')
    if topic and any(topic not in e.topics for e in snapshot.entries):
        raise ValueError('Topic selection differs from frozen source tags')
    if product=='incident':
        from freqinout.core.traffic_summary_incidents_v1 import validate_incident_context
        validate_incident_context(snapshot)
        if [v['incident_id'] for v in snapshot.incident_context['views']]!=[ctx['incident_id']]:
            raise ValueError('Incident Update must describe exactly its selected incident')
    elif snapshot.incident_context or ctx['incident_id']:
        raise ValueError('Only Incident Update may carry incident report state')
    entries={e.message_id:e for e in snapshot.entries}
    source_ids=[r['source_entry_id'] for r in ctx['source_revisions']]
    if len(source_ids)!=len(set(source_ids)) or set(source_ids)!=set(entries):
        raise ValueError('Product source revision coverage differs from frozen selection')
    if snapshot.raw_count!=len({e.parent_message_id or e.message_id for e in snapshot.entries}):
        raise ValueError('Product counts must describe selected unique parents')
    if len(ctx['quality'])>16 or any(q.get('radio_lead_seconds') is not None for q in ctx['quality']):
        raise ValueError('Product quality exceeds its reviewed scope or claims unproven radio lead')
    if any(not set(q['source_keys'])<={r['hash'] for r in ctx['source_revisions'] if r['kind']=='item'} for q in ctx['quality']):
        raise ValueError('Quality denominator extends outside frozen product evidence')
    for quality in ctx['quality']:
        by_item={e.item_id:e for e in snapshot.entries}
        if (any(type(value) is not int or value<0 for value in quality['metrics'].values())
                or any(by_item[row['item_id']].group_name.strip().lstrip('@').upper()!=quality['group'] for row in quality['rows'])
                or quality['metrics']!=_quality_metrics(quality['rows'],snapshot.entries)
                or sorted(r['evidence_key'] for r in quality['rows'])!=quality['source_keys']
                or quality['official_context_items']!=sum(bool((r.get('official_context') or {}).get('usable')) for r in quality['rows'])):
            raise ValueError('Quality quantities differ from frozen reviewed source inputs')
    local_ids={e.message_id for e in snapshot.entries if e.item_id.startswith('analyst:')}
    if {r['source_entry_id'] for r in ctx['entry_revisions']}!=local_ids:
        raise ValueError('Analyst entry lineage is incomplete')
    seen=set()
    for record in ctx['assessments']:
        state=record['state'];ids=record['source_entry_ids']
        if (state['incident_id'] in seen or state['action']!='accept' or state['handling']!='public'
                or set(state['fields'])!=set(ASSESSMENT_FIELDS) or not state['fields']['bluf']
                or not ids or not set(ids)<=set(entries)):
            raise ValueError('Only one accepted, source-linked public assessment per incident is allowed')
        seen.add(state['incident_id'])
        if (state['partition']=='normal') != (snapshot.scope.traffic_mode=='normal'):
            raise ValueError('Assessment context differs from product sources')
    return ctx


@report_computation_scope
def verify_product_current(db_path, snapshot):
    """Worker-side current distribution guard; frozen offline rendering is audit."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.intelligence_analyst import current_entry
    from freqinout.core.traffic_summary import snapshot_from_dict, snapshot_dict
    snapshot=snapshot_from_dict(snapshot_dict(snapshot))
    ctx=validate_product_context(snapshot)
    if not db_path:
        raise ValueError('Verify public handling against the local intelligence database before distributing')
    if (snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version') in (1,2,3,4,5,6,7):
        from freqinout.core.operator_report_draft import verify_scope_current
        scope = snapshot.item_diagnostics.get('report_preview_v1') or {}
        verify_scope_current(db_path, {'filters':scope['filters'],'search':scope.get('keyword',''),
            'priority_policy':max(2,(snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version',2)),
            'collection':{'sources':tuple({'item_id':e.item_id} for e in snapshot.entries)}})
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN')
        from freqinout.core.impact_report_policy import enabled as impact_enabled
        if impact_enabled(snapshot):
            from freqinout.core.impact_report_collection import verify_facets_current
            verify_facets_current(conn,snapshot)
        entries={e.message_id:e for e in snapshot.entries}
        for record in ctx['source_revisions']:
            if _source_revision(conn,entries[record['source_entry_id']])!=record:
                raise ValueError('Source revision or visibility changed; regenerate before distributing')
        for record in ctx['entry_revisions']:
            state=current_entry(conn,record['entry_id'])
            if state['revision']!=record['revision'] or digest(state)!=record['state_hash']:
                raise ValueError('Analyst entry changed or handling was restricted; regenerate before distributing')
        for record in ctx['assessments']:
            current=_assessment_record(conn,record['state']['incident_id'],snapshot.entries)
            if digest(current)!=digest(record):
                raise ValueError('Accepted assessment or cited evidence changed; regenerate before distributing')
        if ctx['product']=='incident':
            from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
            view=snapshot.incident_context['views'][0]
            state=current_state(conn,ctx['incident_id'])
            if state['revision']!=view['revision'] or not {m['key'] for m in view['members']}<=available_evidence_keys(conn,state):
                raise ValueError('Incident sources or judgments changed; regenerate before distributing')
        # Release the SQLite snapshot before nested independent cache reads.
        conn.rollback()
        for record in ctx['quality']:
            current=_quality_record(db_path,record['incident_id'],record['group'],time.time())
            for field in ('incident_revision','quality_revision','metrics','official_context_items','source_keys','rows'):
                if current[field]!=record[field]:
                    raise ValueError('Evidence quality or official context changed; regenerate before distributing')
        return True
    finally:
        conn.close()


def _judgment_lines(snapshot, *, detailed=False):
    from freqinout.core.traffic_summary_brief_v4 import _safe
    from freqinout.core.traffic_summary_selection_v2 import fact_ledger_from_dict
    ctx=validate_product_context(snapshot);refs=dict(fact_ledger_from_dict(snapshot.fact_ledger).evidence_refs)
    lines=['PRODUCT SCOPE — public-handling analyst material; selected sources only.']
    if detailed and snapshot.incident_context.get('unknown_receipt_keys'):
        lines.append('Unknown receipt time: '+str(len(snapshot.incident_context['unknown_receipt_keys']))+
            ' linked items cannot be assigned to this receipt window. Coverage is incomplete; broader current conditions are not established.')
    limitations=ctx['limitations'] if detailed else [
        'Stored times do not prove RF acquisition; analyst entries use creation time.',
        'Selected eligible items/parents only; needs and broader current conditions remain unconfirmed.',
        *[s for s in ctx['limitations'][3:] if s.startswith(('Other linked topics:','State-filtered'))]]
    for limitation in limitations:
        lines.append('COVERAGE / LIMITATION — '+_safe(limitation))
    if detailed or ctx['assessments']:
        lines.append('ACCEPTED ANALYST JUDGMENTS — separate from received assertions and computed source facts.')
    if detailed and not ctx['assessments']:
        lines.append('No accepted assessment with complete citations in this selection.')
    for index,record in enumerate(ctx['assessments'],1):
        state=record['state']
        stamp=dt.datetime.fromtimestamp(state['reviewed_ts'],dt.timezone.utc).isoformat()
        lines.append(f'ASSESSMENT A{index:03d} — '+_safe(state['actor'])+'; '+stamp+'; revision '+str(state['revision'])+
                     ('; STALE — new linked evidence or incident judgment requires review.' if record['stale'] else '.')+
                     ' Citations '+', '.join(refs[key] for key in record['source_entry_ids'])+'.')
        for key,label in zip(ASSESSMENT_FIELDS,('BLUF','Trend','Agreement / conflicts','Information gaps','Guidance')):
            if state['fields'][key]:
                lines.append('Analyst '+label+': '+_safe(state['fields'][key]))
    return lines


def render_product_brief(snapshot,target_minutes=1.5,notes='',excluded_ids=(),coverage_mode='complete'):
    from freqinout.core.traffic_summary_brief_v4 import BriefResult
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    if excluded_ids:
        raise ValueError('Correct product scope or source links and regenerate instead of excluding frozen citations')
    ctx=validate_product_context(snapshot)
    if ctx['product']=='incident':
        from freqinout.core.traffic_summary_incidents_v1 import render_incident_brief
        result=render_incident_brief(snapshot,target_minutes=target_minutes,notes=notes,coverage_mode=coverage_mode)
    else:
        from freqinout.core.traffic_summary_narrative_v1 import render_narrative_brief
        result=render_narrative_brief(snapshot,target_minutes=target_minutes,notes=notes,coverage_mode=coverage_mode)
    lines=result.text.splitlines()
    title=PRODUCTS[ctx['product']]+(' / '+ctx['topic'] if ctx['topic'] else '')
    lines=[title if line in {'TRAFFIC BRIEF','CURRENT INCIDENT BRIEF'} else
        line.replace('Current ledger state:','Selected-evidence ledger state:') if ctx['product']=='incident' else line for line in lines]
    marker=lines.index('[COMPUTED COUNTS]')
    lines[marker:marker]=_judgment_lines(snapshot)
    text='\n'.join(lines)+'\n'
    if estimate_airtime_seconds(text)>target_minutes*60 and not any(l.startswith('EXTENDED — exceeds target:') for l in lines):
        marker=next(n for n,line in enumerate(lines) if line.startswith('Received claims; unverified.'))
        lines.insert(marker,'EXTENDED — exceeds target: substantive developments and accepted judgment retained.')
        text='\n'.join(lines)+'\n'
    if len(text.encode())>4194304:
        raise ValueError('Product exceeds4MiB; narrow its scope')
    return BriefResult(text,result.continuations,dict(result.accounting,product=ctx['product']),estimate_airtime_seconds(text))


def render_product_detailed(snapshot,notes='',excluded_ids=()):
    if excluded_ids:
        raise ValueError('Correct product source scope and regenerate')
    ctx=validate_product_context(snapshot)
    if ctx['product']=='incident':
        from freqinout.core.traffic_summary_incidents_v1 import render_incident_detailed
        text=render_incident_detailed(snapshot,notes=notes)
    else:
        from freqinout.core.traffic_summary_narrative_v1 import render_narrative_detailed
        text=render_narrative_detailed(snapshot,notes=notes)
    from freqinout.core.traffic_summary_brief_v4 import _safe
    from freqinout.core.traffic_summary_selection_v2 import fact_ledger_from_dict
    lines=text.splitlines()
    title=PRODUCTS[ctx['product']]+' — SOURCE AND ASSESSMENT DETAIL'
    lines=[title if line in {'DETAILED REPORT','CURRENT INCIDENT BRIEF'} else line for line in lines]
    details=_judgment_lines(snapshot,detailed=True)
    ledger=fact_ledger_from_dict(snapshot.fact_ledger);refs=dict(ledger.evidence_refs)
    needs=[]
    pattern=re.compile(r'\b(?:need|request|require)\w*\s+(?:(?:urgent|immediate|additional|more)\s+)?(?:help|aid|assistance|rescue|medical|water|food|fuel|shelter|supplies|equipment)\b',re.I)
    for fact in ledger.facts:
        statement=fact['statement']
        if (pattern.search(statement) and not fact['negated'] and
                not re.search(r'\b(?:fulfilled|delivered|met|completed|no longer)\b',statement,re.I)):
            needs.append('Reported request ['+refs[fact['entry_id']]+']: '+_safe(statement))
    if needs:
        details+=['REPORTED REQUESTS — source claims; fulfillment is unconfirmed; review dates and qualifiers.',*dict.fromkeys(needs)]
    for quality in ctx['quality']:
        m=quality['metrics']
        details+=['EVIDENCE QUALITY — incident '+_safe(quality['incident_id'])+' / group '+_safe(quality['group'] or 'Unassigned')+
            f'; linked items {m["linked_items_in_group"]}; reviewed distinct origins {m["reviewed_distinct_origins"]}; '+
            f'known copies {m["known_copy_items"]}; unknown origins {m["unknown_origin_items"]}; '+
            f'usable reviewed official context items {quality["official_context_items"]} (context does not verify unrelated consequences).',
            'QUALITY AS OF — '+dt.datetime.fromtimestamp(ctx['as_of'],dt.timezone.utc).isoformat()+
            '; no proven radio lead; unreviewed origins do not establish independence.']
        details+=['Quality limitation: '+_safe(reason) for reason in quality['limitations']]
    lines[-1:-1]=details
    result='\n'.join(lines)+'\n'
    if len(result.encode())>4194304:
        raise ValueError('Research detail exceeds4MiB; narrow its scope')
    return result
