"""Worker-owned scoped report previews; immutable evidence remains authoritative."""
from __future__ import annotations

from freqinout.core.report_computation_cache import report_computation_scope

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import replace
from collections import OrderedDict

from freqinout.core.intelligence_collection import (
    read_assessment_sources, read_report_sources, MAX_REPORT_SOURCES, assessment_subset, generate_collection_summary,
)
from freqinout.core.intelligence_traffic_filters import install_scope, normalize_filters
from freqinout.core.intelligence_source_presentation import present_source
from freqinout.core.traffic_summary import SummaryLimitError, _cancel
from freqinout.core.traffic_summary_brief import render_brief, render_detailed

_FRAME = re.compile(r'^([^:\n]+): (.+) \[(F\d+)\]$')


def read_report_catalog(db_path):
    """Catalog metadata only. Never materialize an initial traffic population."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    conn = connect_sqlite_readonly(db_path, row_factory=sqlite3.Row, timeout=.5)
    try:
        return install_scope(conn, normalize_filters({}))[2]
    finally:
        conn.close()


def _scope(filters):
    normalized = normalize_filters(filters)
    if normalized.get('start_ts') is None or normalized.get('end_ts') is None:
        raise ValueError('Choose a received time frame before building a preview.')
    if not normalized.get('report_mode') and normalized.get('traffic_type') not in ('Normal', 'Exercise'):
        raise ValueError('Choose Normal or Exercise traffic for this report.')
    return normalized


def _identity(frame, source_keys):
    # Fnnn ordinals can change on regeneration. Bind edits to actual support.
    support = tuple(sorted((key, source_keys[key]) for key in frame['entry_ids']))
    value = (frame['topic'], support, frame.get('source_spans'), frame.get('segments'))
    if frame.get('fact_key'):value=(*value,frame['fact_key'])
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=list).encode()).hexdigest()


@report_computation_scope
def build_report_preview(db_path, filters, *, search='', excluded_ids=(),
                         target_minutes=1.5, rf_style='standard', station_callsign='', cancelled=None,
                         operator_builder=False, source_pool=None):
    from freqinout.core.message_intelligence_item_store import read_intelligence_review
    _cancel(cancelled)
    scope = _scope(filters)
    if target_minutes not in (1.5, 3, 5, 10):
        raise ValueError('Choose a supported report length.')
    if rf_style not in ('standard', 'concise-v2'):
        raise ValueError('Choose Standard or Concise.')
    if source_pool is not None and (source_pool.get('filters') != scope or source_pool.get('search','') != str(search or '')):
        raise ValueError('Cached sources belong to a different scope. Query the new filters before regenerating.')
    report_scope = bool(operator_builder and scope.get('report_mode'))
    source_limit = MAX_REPORT_SOURCES if report_scope else 200
    result = read_intelligence_review(db_path, search=search, filters=scope, include_catalog=False, limit=source_limit, cancelled=cancelled, priority_policy=7 if report_scope else 5) if source_pool is None else {
        'has_more':False,'rows':source_pool['sources'],'coverage':source_pool['coverage']}
    _cancel(cancelled)
    if result['has_more'] or len(result.get('rows', ())) > source_limit:
        raise SummaryLimitError(f'More than {source_limit:,} reports match. Refine the time frame, topic or other filters before building a preview.')
    if not result['rows'] and not operator_builder:
        raise ValueError('No report text matches this scope. Refine the filters; indexing may still be incomplete.')
    reader = (lambda path, rows: read_report_sources(path, rows, cancelled=cancelled)) if report_scope else read_assessment_sources
    available = (reader(db_path, result['rows']) if result['rows'] else {'sources':(), 'expected_keys':{}}) if source_pool is None else source_pool['available']
    if any('4 MiB' in str(s.get('load_error', '')) for s in available['sources']):
        raise SummaryLimitError('Matching source text exceeds 4 MiB. Refine the time frame or topic before building a preview.')
    excluded = set(excluded_ids)
    if operator_builder:
        from freqinout.core.operator_report_text import report_text
        checked=[]
        for source in available['sources']:
            parsed=report_text(source.get('text') or '',counted_header_newline=True)
            reasons=tuple(source.get('report_blockers') or ())
            if not parsed['copy_key']:
                reasons+=tuple(parsed['limitations']) or ('Report text could not be decoded; inspect the original.',)
            if parsed['quote_only'] or any('reply boundary is ambiguous' in reason for reason in parsed['limitations']):
                reasons+=('Quoted acknowledgement is not new report content',)
            checked.append({**source,'report_blockers':tuple(dict.fromkeys(reasons))})
        available={**available,'sources':tuple(checked)}
    impact=operator_builder and scope.get('report_mode')
    if impact:
        from freqinout.core.impact_report_collection import eligible
        usable=tuple(s for s in available['sources'] if eligible(s,scope['include_exercises']))
    else:usable = tuple(s for s in available['sources'] if not s.get('report_blockers'))
    included = tuple(s['item_id'] for s in usable if s['item_id'] not in excluded)
    if not included and operator_builder:
        views = tuple({**source, **present_source(source), 'included':False,'report_eligible':any(s['item_id']==source['item_id'] for s in usable),
            'report_blockers':() if impact and any(s['item_id']==source['item_id'] for s in usable) else source.get('report_blockers',()),
            'traffic_label':_traffic_label(source,impact), 'removed':source['item_id'] in excluded, 'narrated':False} for source in available['sources'])
        return {'snapshot':None, 'priority_policy':7 if report_scope else 5, 'collection':assessment_subset(available,()), 'available':available,
            'filters':scope,'search':str(search or ''),'target_minutes':target_minutes,'rf_style':rf_style,
            'sections':(), 'sources':views, 'groups':_groups(views),'inventory_ids':(), 'text':'', 'detailed':'',
            'continuations':(), 'airtime_seconds':0, 'coverage':result['coverage'],
            'excluded_ids':tuple(sorted(excluded)), 'unavailable_count':len(available['sources'])-len(usable)}
    if not included:
        raise ValueError('No eligible sources remain. Restore a source or change the scope.')
    selected = assessment_subset(available, included)
    if selected['report_blockers'] and not impact:
        raise ValueError(selected['report_blockers'][0])
    if impact:
        from freqinout.core.impact_report_collection import generate_impact_summary
        snapshot=generate_impact_summary(db_path,selected,scope,station_callsign=station_callsign,cancelled=cancelled,_defer_freeze=True)
    else:snapshot = generate_collection_summary(db_path, selected, station_callsign=station_callsign, cancelled=cancelled)
    from freqinout.core.traffic_summary import freeze_reporting_snapshot
    snapshot = freeze_reporting_snapshot(replace(snapshot,
        scope=replace(snapshot.scope, start_ts=scope['start_ts'], end_ts=scope['end_ts']),
        item_diagnostics={**snapshot.item_diagnostics, **({'operator_report_v1':{'version':1,'topic':scope.get('topic',''),'topics':scope.get('topics',())}} if operator_builder and not impact else {}), 'report_preview_v1': {
            'policy_version': 1,
            'filters': scope, 'keyword': str(search or ''), 'coverage': result['coverage'],
            'query_as_of': time.time()}}), cancelled=cancelled)
    brief = render_brief(snapshot, target_minutes=target_minutes, rf_style=rf_style)
    detailed = render_detailed(snapshot)
    frames = {f['finding_id']: f for f in snapshot.narrative_ledger['frames']}
    keys = {e.message_id: selected['expected_keys'][e.item_id] for e in snapshot.entries}
    source_ids = {e.message_id: e.item_id for e in snapshot.entries}
    sections = OrderedDict()
    from freqinout.core.report_claims import finding_lines,sectioned
    for topic,wording,finding,line in finding_lines(brief.text,sections=sectioned(snapshot)):
        frame = frames.get(finding)
        if not frame or (not sectioned(snapshot) and topic != frame['topic']):
            raise ValueError('Rendered finding does not match frozen evidence.')
        topic=frame['topic']
        section = sections.setdefault(topic, {'topic': topic, 'paragraphs': [], 'source_ids': []})
        ids = tuple(source_ids[key] for key in frame['entry_ids'])
        section['paragraphs'].append({'id': _identity(frame, keys), 'finding_id': finding,
            'text': wording, 'line': line, 'source_ids': ids, 'source_detail': frame['source_detail']})
        section['source_ids'].extend(key for key in ids if key not in section['source_ids'])
    views = []
    eligible_ids={s['item_id'] for s in usable}
    narrated = {key for section in sections.values() for key in section['source_ids']}
    for source in available['sources']:
        _cancel(cancelled)
        view = {**source, **present_source(source), 'report_eligible':source['item_id'] in eligible_ids,
                'report_blockers':() if impact and source['item_id'] in eligible_ids else source.get('report_blockers',()),
                'traffic_label':_traffic_label(source,impact), 'included': source['item_id'] in included,
                'removed': source['item_id'] in excluded, 'narrated': source['item_id'] in narrated}
        views.append(view)
    # Inventory-only sources stay visible without inventing a narrative assertion.
    inventory = tuple(s['item_id'] for s in usable if s['item_id'] in included and s['item_id'] not in narrated)
    preview = {'snapshot': snapshot, 'priority_policy':7 if report_scope else 5, 'collection': selected, 'available': available,
            'computed_status': tuple(line for line in brief.text.splitlines() if line.startswith('Reporting stations, latest within selected period — ')),
            'status_source_ids': tuple(source_ids[r['entry_id']] for r in (snapshot.item_diagnostics.get('station_status_v1') or {}).get('records', ()) if r['entry_id'] in source_ids),
            'filters': scope, 'search': str(search or ''), 'target_minutes': target_minutes,
            'rf_style': rf_style, 'sections': tuple(sections.values()), 'sources': tuple(views),
            'inventory_ids': inventory, 'text': brief.text, 'detailed': detailed,
            'continuations': brief.continuations, 'airtime_seconds': brief.airtime_seconds,
            'coverage': result['coverage'], 'excluded_ids': tuple(sorted(excluded)),
            'unavailable_count': len(available['sources'])-len(usable), 'accounting':brief.accounting}
    if operator_builder: preview['groups']=_groups(views)
    return preview


def _groups(views):
    from freqinout.core.operator_report_text import report_text
    groups={}
    for source in views:
        parsed=report_text(source.get('text') or '', counted_header_newline=True)
        key=parsed['copy_key'] or source['item_id']
        key=hashlib.sha256((key+str(source.get('report_partition'))).encode()).hexdigest()
        group=groups.setdefault(key, {'id':key,'title':source['title'],'summary':source['summary'],
            'item_ids':[],'sources':[],'included_ids':[]})
        group['item_ids'].append(source['item_id']); group['sources'].append(source)
        if source['included']: group['included_ids'].append(source['item_id'])
    return tuple(groups.values())


def _traffic_label(source,impact):
    kind=source.get('context') or 'unknown'
    if impact:
        from freqinout.core.intelligence_report_facets import reporting_facets
        kind=reporting_facets(source.get('text','')).get('simulation') or kind
    return {'real':'Normal','unknown':'Normal','exercise':'Exercise','test':'Test'}.get(kind,'Needs review')
