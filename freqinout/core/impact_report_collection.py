"""Worker-only collection freeze for the versioned impact-report product."""
from __future__ import annotations
from dataclasses import asdict,replace
import datetime as dt
import json,sqlite3,time,uuid
from freqinout.core.traffic_summary import SummarySnapshot,SummaryScope,freeze_reporting_snapshot,_cancel
from freqinout.core.intelligence_collection import read_report_sources,MAX_REPORT_SOURCES,source_evidence
from freqinout.core.traffic_summary_incidents_v1 import _entry
from freqinout.core.traffic_summary_products_v1 import _source_revision
from freqinout.core.intelligence_report_facets import reporting_facets
from freqinout.core.intelligence_receipts import contains_rrsr


def eligible(source,include_exercises=False):
    blockers=tuple(source.get('report_blockers') or ())
    allowed='Incomplete, conflicting or test traffic requires source review before report building'
    if any(reason!=allowed for reason in blockers):return False
    if blockers and not (include_exercises and source.get('context')=='test'):return False
    facet=reporting_facets(source.get('text',''),parent_text=source.get('parent_text'))
    if facet.get('source_blocked') or facet.get('content_usable') is False:return False
    if facet.get('simulation_conflicted'):return False
    simulation=facet.get('simulation','')
    if simulation and source.get('context') not in ('unknown',simulation):return False
    if simulation and not include_exercises:return False
    return (bool(source.get('body_complete')) and not source.get('conflicted') and not source.get('load_error')
        and source.get('context') in (('real','unknown','exercise','test') if include_exercises else ('real','unknown'))
        and not contains_rrsr(source.get('text',''),source.get('parent_text',''),source.get('subject','')))


def _condition_expression(conn):
    from freqinout.core.message_projection_store import _inbox_content_expressions
    source,native=_inbox_content_expressions(conn)
    return source.replace('message_projection.', 'p.'),native.replace('message_projection.', 'p.')


def _metadata(conn,parent,condition_expr=None):
    from freqinout.core.message_projection_payload import report_condition_metadata
    if condition_expr is None:condition_expr=_condition_expression(conn)
    source_expr,native_expr=condition_expr
    row=conn.execute('SELECT p.intelligence_json,p.entities_json,'+native_expr+',p.message_type,'+source_expr+' FROM message_projection p WHERE p.message_id=? AND p.deleted=0 AND p.archived=0 AND p.inbox_visible=1',(parent,)).fetchone()
    if not row:raise ValueError('A report source is no longer available.')
    return report_condition_metadata(*row)


def _bulletin_parent(conn,parent):
    row=conn.execute('SELECT source_text FROM message_intelligence_parents WHERE parent_id=? AND is_bulletin=1',(parent,)).fetchone()
    return row[0] if row else None


def generate_impact_summary(db_path,collection,scope,*,station_callsign='',cancelled=None,_defer_freeze=False):
    """Never relax incident/legacy collection eligibility. New context is explicit."""
    _cancel(cancelled)
    current=read_report_sources(db_path,collection['sources'],assessment=False,cancelled=cancelled)
    if current['expected_keys']!=collection['expected_keys']:raise ValueError('Source review changed; refresh the report.')
    sources=tuple(current['sources']);include=scope['include_exercises']
    if not sources:raise ValueError('Selected impact sources are incomplete, conflicting or out of scope.')
    prepared=[]
    for source in sources:
        _cancel(cancelled)
        if not eligible(source,include):raise ValueError('Selected impact sources are incomplete, conflicting or out of scope.')
        prepared.append(_entry({'evidence':asdict(source_evidence(source))}))
    entries=tuple(prepared)
    conn=sqlite3.connect('file:'+str(db_path)+'?mode=ro',uri=True,timeout=.5)
    try:
        if cancelled:conn.set_progress_handler(lambda:int(bool(cancelled())),2000)
        conn.execute('BEGIN')
        revisions=[];metadata={};parents={}
        condition_expr=_condition_expression(conn)
        for entry in entries:
            _cancel(cancelled)
            revisions.append(_source_revision(conn,entry))
            metadata[entry.message_id]=_metadata(conn,entry.parent_message_id,condition_expr)
            parents[entry.message_id]=_bulletin_parent(conn,entry.parent_message_id)
    except sqlite3.OperationalError:
        _cancel(cancelled)
        raise
    finally:conn.close()
    if any(r['hash']!=collection['expected_keys'][e.item_id] for r,e in zip(revisions,entries)):
        raise ValueError('Source revision changed during preparation.')
    facets={}
    for entry in entries:
        _cancel(cancelled)
        facets[entry.message_id]=reporting_facets(entry.body_text,metadata[entry.message_id],entry.topics,entry.source_family,parent_text=parents[entry.message_id],priority_policy=7)
    contexts={e.message_id:{'kind':s['context'],'effective_kind':facets[e.message_id].get('simulation') or s['context'],'exercise_id':s.get('exercise_id',''),'parent_id':s['parent_id']} for e,s in zip(entries,sources)}
    mode='normal' if all(c['effective_kind'] in ('real','unknown') for c in contexts.values()) else 'all'
    report_scope=SummaryScope(scope['start_ts'],scope['end_ts'],max_records=MAX_REPORT_SOURCES,traffic_mode=mode)
    ctx={'policy_version':1,'product':'research','topic':'','incident_id':'','audience':'public','as_of':time.time(),
        'entry_revisions':[],'assessments':[],'source_revisions':revisions,'quality':[],
        'limitations':['Selected received reports only; source claims remain unverified.']}
    diagnostic={'indexed_parents':len({e.parent_message_id for e in entries}),'legacy_parents':0,'total_items':len(entries),'excluded_items':0,
        'operator_report_v1':{'version':7,'include_exercises':include,'contexts':contexts,'facets':facets,
            'categories':scope.get('report_categories',()),'report_status':scope['report_status'],
            **({'report_statuses':scope['report_statuses']} if 'report_statuses' in scope else {}),
            'filters':scope}}
    snapshot=SummarySnapshot(str(uuid.uuid4()),dt.datetime.now(dt.timezone.utc).isoformat(),report_scope,entries,(),len({e.parent_message_id for e in entries}),
        source_coverage=tuple(sorted({e.source_family for e in entries})),schema_version=7,station_callsign=station_callsign,
        analyst_context=ctx,item_diagnostics=diagnostic)
    return snapshot if _defer_freeze else freeze_reporting_snapshot(snapshot,cancelled=cancelled)


def verify_facets_current(conn,snapshot):
    from freqinout.core.intelligence_incident_store import current_evidence
    from freqinout.core.impact_report_policy import validate_context
    options=validate_context(snapshot)
    condition_expr=_condition_expression(conn)
    for e in snapshot.entries:
        ev=current_evidence(conn,e.item_id)
        c=options['contexts'][e.message_id]
        if ev.context!=c['kind'] or ev.exercise_id!=c['exercise_id'] or ev.parent_id!=c['parent_id']:
            raise ValueError('Exercise/source context changed; refresh the report.')
        parent=_bulletin_parent(conn,ev.parent_id)
        live=reporting_facets(ev.text,_metadata(conn,ev.parent_id,condition_expr),ev.topics,ev.source_family,priority_policy=options['version'],parent_text=parent)
        if json.dumps(live,sort_keys=True)!=json.dumps(options['facets'][e.message_id],sort_keys=True):
            raise ValueError('Reported priority, status, origin or geography changed; refresh the report.')
