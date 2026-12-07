"""Frozen incident/current-change report policy 1, pinned to snapshot schema6.

Accepted incident judgments and source assertions stay visibly distinct. Changes
are additions to retained evidence, never inferred occurrence or RF acquisition.
"""
from __future__ import annotations

from dataclasses import asdict, replace
import datetime as dt
import json
import time
import uuid

from freqinout.core.intelligence_incidents import digest, incident_view

POLICY_VERSION = 1


def scope_identity(scope):
    return {key: value for key, value in asdict(scope).items() if key not in {'start_ts','end_ts','max_records'}}


def scope_key(scope):
    return digest({'scope':scope_identity(scope), 'incident_policy':1, 'fact_policy':2, 'narrative_policy':1})


def _entry(member):
    from freqinout.core.traffic_summary import ReportEntry
    e = member['evidence']
    return ReportEntry(message_id='item:'+e['item_id'], source_family=e.get('source_family','unknown'),
        from_call=e.get('from_call',''), group_name=e.get('group_name',''), reported_state='', grid='',
        received_ts=e['received_ts'], event_ts=e['event_ts'], severity=e.get('severity','unknown'),
        excerpt=e['text'], topics=tuple(e['topics']), body_text=e['text'], body_complete=e['body_complete'],
        parent_message_id=e['parent_id'], item_id=e['item_id'], traffic_context=e['context'],
        source_refs=('item:'+e['item_id'],))


def _selected_filters(member, scope):
    e = member['evidence']
    return ((not scope.groups or e.get('group_name','').lstrip('@').upper() in scope.groups)
        and (not scope.sources or e.get('source_family','').lower() in scope.sources)
        and (not scope.radio_ids or e.get('radio_id','') in scope.radio_ids))


def _selected(member, scope):
    return _selected_filters(member,scope) and 0 < member['evidence']['received_ts'] <= scope.end_ts


def comparable(current, baseline):
    if not baseline:
        return 'No previously accepted incident brief for this scope.'
    old = baseline.get('incident_context',{})
    if current.get('report_station','') != old.get('report_station',''):
        return 'Report station differs from the accepted brief.'
    if current.get('unknown_receipt_keys',[]) != old.get('unknown_receipt_keys',[]):
        return 'Unknown receipt-time evidence coverage changed after acceptance.'
    if old.get('policy_version') != POLICY_VERSION or old.get('scope_key') != current['scope_key']:
        return 'Scope, traffic context or reporting policy differs from the accepted brief.'
    if current['window'][0] != old.get('window',[None,None])[1]:
        return 'Receipt windows are not adjacent; a gap or overlap requires a new baseline.'
    previous = {v['incident_id']:v for v in old.get('views',[])}
    views = {v['incident_id']:v for v in current['views']}
    for key, value in previous.items():
        if key not in views:
            return 'An earlier incident is outside current visibility or selection.'
        now = views[key]
        if now.get('partial_source_scope') != value.get('partial_source_scope'):
            return 'The incident evidence coverage boundary changed after acceptance.'
        if now.get('correction_version',0) != value.get('correction_version',0):
            return 'Incident links or scope were corrected after the accepted brief.'
        old_keys = {m['key'] for m in value['members']}
        if not old_keys <= {m['key'] for m in now['members']} or now['unavailable_members']:
            return 'Previously cited evidence changed or is no longer visible.'
    return ''


def _inventory(conn, scope, *, now, cancelled=None):
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    from freqinout.core.traffic_summary import SummaryCancelled
    from freqinout.core.intelligence_receipts import contains_rrsr, receipt_free_scope
    conn.create_function('mi_rrsr', -1, contains_rrsr, deterministic=True)
    receipt_scope = receipt_free_scope(conn)
    views, unknown = [], set()
    rows = conn.execute('''SELECT incident_id FROM intelligence_incident_revisions r WHERE revision=(
        SELECT MAX(revision) FROM intelligence_incident_revisions n WHERE n.incident_id=r.incident_id)
        AND json_extract(state_json,'$.superseded_by') IS NULL
        AND NOT EXISTS (SELECT 1 FROM json_each(r.state_json,'$.members') m
            LEFT JOIN message_intelligence_parents ip ON ip.parent_id=json_extract(m.value,'$.evidence.parent_id')
            WHERE mi_rrsr(json_extract(m.value,'$.evidence.text'),ip.source_text)
              OR EXISTS (SELECT 1 FROM message_projection p WHERE p.message_id=json_extract(m.value,'$.evidence.parent_id') AND NOT (''' + receipt_scope + ''')))
        ORDER BY revision DESC LIMIT 201''').fetchall()
    if len(rows)>200:
        raise ValueError('More than200 retained incidents; incident reporting bound reached')
    for row in rows:
        if cancelled and cancelled(): raise SummaryCancelled('Incident report cancelled')
        state = current_state(conn,row[0])
        from freqinout.core.intelligence_receipts import incident_contains_receipt
        if incident_contains_receipt(conn, state):
            continue
        if (scope.traffic_mode=='normal') != (state['partition']=='normal'): continue
        available = available_evidence_keys(conn,state)
        unknown.update(m['key'] for m in state['members'] if m['key'] in available
                       and _selected_filters(m,scope) and not m['evidence']['received_ts'])
        selected = [m for m in state['members'] if _selected(m,scope)]
        if not selected: continue
        partial = len([m for m in state['members'] if _selected_filters(m,scope)]) != len(state['members'])
        view = incident_view(dict(state,members=selected),available_keys=available,now=now)
        view.update(correction_version=state.get('correction_version',0),partial_source_scope=partial)
        views.append(view)
    return views, sorted(unknown)


def _frames(context):
    prior = {v['incident_id']:v for v in context.get('prior_views',[])}
    delta = context['mode'] == 'changes' and not context['baseline_reason']
    frames = []
    for view in context['views']:
        old = prior.get(view['incident_id']) if delta else None
        old_keys = {m['key'] for m in old['members']} if old else set()
        selected = [m for m in view['members'] if m['key'] not in old_keys]
        old_resolution_keys = {r.get('digest',digest(r)) for r in old['resolutions']} if old else set()
        changed_resolution = [r for r in view['resolutions'] if digest(r) not in old_resolution_keys]
        judgment_change = old is not None and (view['status'] != old['status'] or view['standing'] != old['standing'])
        if delta and old and not selected and not changed_resolution and not judgment_change and not view['standing']:
            continue
        carry = bool(delta and old and not selected and view['standing'])
        members = view['members'] if not delta or carry or not old else selected
        frames.append({'finding_id':f'F{len(frames)+1:03d}', 'incident_id':view['incident_id'],
            'entry_ids':['item:'+m['evidence']['item_id'] for m in members], 'carry_forward':carry,
            'support_entry_ids':['item:'+m['evidence']['item_id'] for m in view['members']],
            'new_to_ledger':bool(delta and selected), 'resolutions':changed_resolution,
            'judgment_change':judgment_change})
    return frames


def validate_incident_context(snapshot):
    ctx = snapshot.incident_context
    if (not isinstance(ctx,dict) or ctx.get('policy_version') != POLICY_VERSION
            or ctx.get('mode') not in {'current','changes'} or ctx.get('scope_key') != scope_key(snapshot.scope)
            or ctx.get('window') != [snapshot.scope.start_ts,snapshot.scope.end_ts]):
        raise ValueError('Frozen incident report context differs from scope or policy')
    if ctx.get('report_station') != snapshot.station_callsign:
        raise ValueError('Frozen incident station differs from report identity')
    if ctx.get('prior_accepted_id'):
        from freqinout.core.intelligence_acceptance import verify_acceptance
        certificate=verify_acceptance(ctx.get('baseline_certificate'))
        expected_prior=(certificate['accepted_id'],certificate['scope_key'],certificate['window'],
                        certificate['views'],certificate['unknown_receipt_keys'])
        actual_prior=(ctx['prior_accepted_id'],ctx['prior_scope_key'],ctx['prior_window'],ctx['prior_views'],ctx['prior_unknown_receipt_keys'])
        if digest(expected_prior)!=digest(actual_prior):
            raise ValueError('Frozen comparison differs from the signed accepted baseline')
    if len(json.dumps(ctx).encode()) > 4194304 or len(ctx['views']) > 200:
        raise ValueError('Incident report context exceeds its bounded scope')
    entries = {e.message_id: e for e in snapshot.entries}
    expected_entries = {}
    ids = set()
    for view in ctx['views']:
        if view['incident_id'] in ids:
            raise ValueError('One incident cannot be rendered twice for multiple topics')
        ids.add(view['incident_id'])
        from freqinout.core.intelligence_incidents import accept_resolution, normalize_identity
        if view.get('accepted_status') not in {'active','quiet','unknown'}:
            raise ValueError('Frozen analyst status is not a supported lifecycle judgment')
        normalize_identity(view['identity'])
        for resolution in view['resolutions']:
            if resolution['effective_ts']>ctx['as_of']:
                raise ValueError('Future restoration cannot be accepted as current resolution')
            supporting = [m for m in view['members'] if m['key']==resolution['evidence_key']]
            if len(supporting)!=1 or accept_resolution({'members':supporting},**resolution)!=resolution:
                raise ValueError('Frozen resolution differs from its source evidence')
        recomputed = incident_view(dict(view,status=view['accepted_status']),
            available_keys={m['key'] for m in view['members']},now=ctx['as_of'])
        if view['unavailable_members']:
            recomputed['status']='unknown'
        for field in ('status','age_seconds','stale','topics','resolutions','resolution_review_scopes'):
            if recomputed[field] != view[field]:
                raise ValueError('Frozen incident lifecycle differs from evidence and accepted judgment')
        if view['partition'] != 'normal' and not (snapshot.scope.traffic_mode == 'exercise' and view['partition'].startswith('exercise:')):
            raise ValueError('Incident traffic context differs from report')
        if view['partition'] == 'normal' and snapshot.scope.traffic_mode != 'normal':
            raise ValueError('Normal incident cannot enter an exercise report')
        for member in view['members']:
            from freqinout.core.intelligence_incidents import evidence_from_dict
            ev = evidence_from_dict(member['evidence'])
            if ev.key != member['key'] or ev.partition != view['partition'] or not _selected(member,snapshot.scope):
                raise ValueError('Incident source link differs from frozen source/context')
            entry = _entry(member)
            if entry.message_id in expected_entries and expected_entries[entry.message_id] != entry:
                raise ValueError('Conflicting incident source revisions')
            expected_entries[entry.message_id] = entry
    if expected_entries != entries or ctx.get('frames') != _frames(ctx):
        raise ValueError('Incident report selection differs from its frozen evidence')
    # An edited digest cannot authorize a delta with incomparable frozen inputs.
    pseudo_baseline = {'incident_context':{'policy_version':POLICY_VERSION,
        'scope_key':ctx.get('prior_scope_key'), 'window':ctx.get('prior_window'), 'views':ctx.get('prior_views',[]),
        'unknown_receipt_keys':ctx.get('prior_unknown_receipt_keys',[])}} if ctx.get('prior_accepted_id') else None
    if pseudo_baseline:
        pseudo_baseline['incident_context']['report_station']=ctx['baseline_certificate']['body']['report_station']
    reason = comparable(ctx,pseudo_baseline) if ctx['mode']=='changes' else ''
    if reason != ctx['baseline_reason']:
        raise ValueError('Incident baseline comparability differs from frozen inputs')
    return ctx


def generate_incident_summary(db_path, scope, *, mode='current', station_callsign='', cancelled=None, **unused):
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    from freqinout.core.traffic_summary import SummarySnapshot, SummaryCancelled, freeze_reporting_snapshot
    import sqlite3
    if mode not in {'current','changes'} or scope.traffic_mode == 'all':
        raise ValueError('Choose a current or change brief in one traffic context')
    if scope.states:
        raise ValueError('Incident state filtering needs reviewed event geography; choose group/source scope')
    conn = connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    now = time.time()
    ctx = {'policy_version':1, 'mode':mode, 'scope_key':scope_key(scope),
           'window':[scope.start_ts,scope.end_ts], 'as_of':now, 'views':[],
           'prior_accepted_id':'', 'prior_scope_key':'', 'prior_window':None, 'prior_views':[], 'baseline_reason':'',
           'unknown_receipt_keys':[], 'prior_unknown_receipt_keys':[]}
    ctx.update(report_station=station_callsign,baseline_certificate=None)
    baseline = None
    try:
        conn.execute('BEGIN')
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_incident_revisions'").fetchone()
        if exists:
            ctx['views'],ctx['unknown_receipt_keys'] = _inventory(conn,scope,now=now,cancelled=cancelled)
        partitions = {v['partition'] for v in ctx['views']}
        if len(partitions)>1:
            raise ValueError('Separate exercises need separate incident briefs')
        if exists and mode=='changes':
            row = conn.execute('''SELECT b.accepted_id,c.certificate_json FROM intelligence_accepted_briefs b
                JOIN intelligence_acceptance_certificates c ON c.accepted_id=b.accepted_id
                WHERE b.scope_key=? ORDER BY b.accepted_ts DESC,b.accepted_id DESC LIMIT 1''',(ctx['scope_key'],)).fetchone()
            if row:
                from freqinout.core.intelligence_acceptance import verify_acceptance
                certificate=json.loads(row[1]); old=verify_acceptance(certificate)
                identity=conn.execute('SELECT public_key FROM intelligence_acceptance_identity WHERE singleton=1').fetchone()
                if not identity or identity[0]!=certificate['public_key']:
                    raise ValueError('Baseline signer differs from this local acceptance ledger')
                from freqinout.core.intelligence_receipts import incident_contains_receipt
                if not any(incident_contains_receipt(conn, view) for view in old['views']):
                    baseline = {'incident_context':dict(old,policy_version=1)}
                    ctx.update(prior_accepted_id=row[0],prior_scope_key=old['scope_key'],
                               prior_window=old['window'],prior_views=old['views'],
                               prior_unknown_receipt_keys=old.get('unknown_receipt_keys',[]),baseline_certificate=certificate)
        entries = {}
        for view in ctx['views']:
            for member in view['members']:
                e = _entry(member); entries[e.message_id] = e
        from freqinout.core.traffic_summary_status_v1 import freeze_status_diagnostics
        diagnostics = freeze_status_diagnostics(conn, tuple(entries.values()))
        conn.rollback()  # Release the read snapshot before CPU-only rendering.
    finally:
        conn.close()
    ctx['baseline_reason'] = comparable(ctx,baseline) if mode=='changes' else ''
    ctx['frames'] = _frames(ctx)
    snapshot = SummarySnapshot(str(uuid.uuid4()),dt.datetime.now(dt.timezone.utc).isoformat(),scope,
        tuple(entries.values()),(),len({e.parent_message_id for e in entries.values()}),schema_version=6,
        station_callsign=station_callsign,incident_context=ctx,item_diagnostics=diagnostics)
    return freeze_reporting_snapshot(snapshot,cancelled=cancelled)


def render_incident_brief(snapshot, target_minutes=1.5, excluded_ids=(), notes='', coverage_mode='complete'):
    from freqinout.core.traffic_summary_brief_v4 import BriefResult, _header, _safe
    from freqinout.core.traffic_summary_selection_v2 import fact_ledger_from_dict
    from freqinout.core.traffic_summary_narrative_facts_v1 import narrative_for_entry
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    ctx = validate_incident_context(snapshot)
    if excluded_ids:
        raise ValueError('Incident evidence is selected by reviewed links; correct links and regenerate')
    ledger = fact_ledger_from_dict(snapshot.fact_ledger)
    title = 'CURRENT INCIDENT BRIEF' if ctx['mode']=='current' else 'CHANGES SINCE ACCEPTED BRIEF'
    header = _header(snapshot,ledger,title)
    start = header.index('[COMPUTED COUNTS]'); lines = header[:start]
    if ctx['baseline_reason']:
        lines += ['BASELINE — '+ctx['baseline_reason']]
    elif ctx['prior_accepted_id']:
        lines += ['Compared with accepted brief '+_safe(ctx['prior_accepted_id'])+'.']
        lines += ['Acceptance signer '+digest(ctx['baseline_certificate']['public_key'])[:16]+
                  '; a file signature alone does not establish this station\'s ledger identity.']
    lines += ['Received claims; unverified. Incident labels/status are analyst judgments; source times do not prove acquisition.']
    lines += ['Analyst review as of '+dt.datetime.fromtimestamp(ctx['as_of'],dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')+'.']
    if ctx['unknown_receipt_keys']:
        lines += [f'Unknown receipt time: {len(ctx["unknown_receipt_keys"])} linked items cannot be assigned to this receipt window. Coverage is incomplete.']
    entries = {e.message_id:e for e in snapshot.entries}
    by_id = {v['incident_id']:v for v in ctx['views']}
    for frame in ctx['frames']:
        view = by_id[frame['incident_id']]
        text = _safe(view['label'])+' — '+_safe(view['identity']['place'])+'. '
        if frame['carry_forward']:
            age = 'unknown age' if view['age_seconds'] is None else f'{view["age_seconds"]/3600:.1f} hours since latest source event'
            text += 'Analyst-selected standing issue ('+age+'). '
        if frame['new_to_ledger']:
            text += 'Added evidence since prior acceptance; occurrence/acquisition may be earlier. '
        for key in frame['entry_ids']:
            entry = entries[key]
            candidate = narrative_for_entry(entry)
            statement = candidate.text if candidate.complete else entry.body_text
            text += _safe(statement)+' '
        for resolution in frame['resolutions']:
            text += 'Analyst accepted resolution for '+_safe(resolution['scope'])+': '+_safe(resolution['quote'])+' '
        text += 'Current ledger state: '+view['status']+'.'
        if view['status']=='quiet': text += ' No recent dated evidence; resolution is not established.'
        if view['stale']: text += ' Evidence stale or event time unknown.'
        if view['unavailable_members']: text += ' Some linked evidence is unavailable; current state unknown.'
        if view.get('partial_source_scope'): text += ' Selected source scope only.'
        topics = ', '.join(view['topics']) or 'Unclassified'
        lines.append(_safe(topics)+': '+text+' ['+frame['finding_id']+']')
    if not ctx['frames']:
        lines += ['No new selected evidence or accepted incident changes. Silence does not establish normal conditions.']
    if notes: lines += ['OPERATOR NOTES',_safe(notes)]
    lines += header[start:]
    lines.insert(lines.index('[/COMPUTED COUNTS]'),f'Unknown receipt-time linked items {len(ctx["unknown_receipt_keys"])}; not assigned to receipt window.')
    lines.insert(lines.index('[/COMPUTED COUNTS]'),f'Incidents {len(ctx["views"])}; rendered developments {len(ctx["frames"])}; accepted baseline '+(ctx['prior_accepted_id'] or 'none')+'.')
    lines += [f'end report de {_safe(snapshot.station_callsign) or "Unknown"}']
    text = '\n'.join(lines)+'\n'
    if estimate_airtime_seconds(text)>target_minutes*60:
        lines.insert(len(header[:start]),'EXTENDED — exceeds target: substantive incident developments retained.')
        text = '\n'.join(lines)+'\n'
    if len(text.encode())>4194304:
        raise ValueError('Incident narrative exceeds4MiB; narrow its scope')
    return BriefResult(text,(),{'incident_count':len(ctx['views']),'rendered_incidents':len(ctx['frames'])},estimate_airtime_seconds(text))


def render_incident_detailed(snapshot, notes='', excluded_ids=()):
    from freqinout.core.traffic_summary_narrative_v1 import render_narrative_detailed
    from freqinout.core.traffic_summary_brief_v4 import _source_lines, _safe
    from freqinout.core.traffic_summary_selection_v2 import fact_ledger_from_dict
    from freqinout.core.traffic_report_privacy import public_report_value
    ctx=validate_incident_context(snapshot)
    if excluded_ids:
        raise ValueError('Correct incident links and regenerate instead of excluding frozen evidence')
    lines = render_narrative_detailed(snapshot,notes=notes,excluded_ids=excluded_ids).splitlines()
    marker=lines.index('FINDING REFERENCES')+1
    end=marker
    while end<len(lines) and lines[end].startswith('- F'): end+=1
    refs=dict(fact_ledger_from_dict(snapshot.fact_ledger).evidence_refs)
    views={v['incident_id']:v for v in ctx['views']}
    lines[marker:end]=[f'- {frame["finding_id"]} '+_safe(', '.join(views[frame['incident_id']]['topics']) or 'Unclassified')+': '+
        (', '.join(refs[e] for e in frame['support_entry_ids']) or 'No currently available source references; judgment state only.') for frame in ctx['frames']]
    text='\n'.join(lines)+'\n'
    footer = text.rsplit('end report de ',1)[-1]
    text = text.rsplit('end report de ',1)[0]+'FROZEN INCIDENT JUDGMENTS AND COMPARISON\n'+'\n'.join(_source_lines(json.dumps(public_report_value(snapshot.incident_context),ensure_ascii=False,sort_keys=True)))+'\nend report de '+footer
    if len(text.encode())>4194304:
        raise ValueError('Incident evidence exceeds4MiB; narrow scope')
    return text


def accept_incident_brief(conn, *, snapshot_dict, text, actor, reason, editorial_review_hash='', operator_notes=''):
    """Explicit reviewed baseline acceptance, atomically guarded against live changes."""
    from freqinout.core.traffic_summary import snapshot_from_dict, reviewed_text_hash
    from freqinout.core.traffic_summary_store import validate_review, require_editorial_review
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    snapshot = snapshot_from_dict(snapshot_dict)
    if snapshot.schema_version != 6:
        raise ValueError('Only a frozen incident brief can be an incident baseline')
    _verify_baseline_origin(conn,snapshot)
    validate_review(snapshot,text,report_kind='rf',target_minutes=1.5,operator_notes=operator_notes)
    require_editorial_review(snapshot,text,report_kind='rf',target_minutes=1.5,editorial_review_hash=editorial_review_hash,operator_notes=operator_notes)
    if not str(actor).strip() or not str(reason).strip() or len(str(actor))>160 or len(str(reason))>2000:
        raise ValueError('Baseline acceptance requires a reviewer and bounded reason')
    for view in snapshot.incident_context['views']:
        current = current_state(conn,view['incident_id'])
        if current['revision'] != view['revision']:
            raise ValueError('Incident changed since generation; regenerate before accepting')
        if not {m['key'] for m in view['members']} <= available_evidence_keys(conn,current):
            raise ValueError('Source evidence changed or was hidden; regenerate before accepting')
    views,unknown = _inventory(conn,snapshot.scope,now=snapshot.incident_context['as_of'])
    if digest(views)!=digest(snapshot.incident_context['views']) or unknown!=snapshot.incident_context['unknown_receipt_keys']:
        raise ValueError('Eligible incident inventory changed; regenerate before accepting baseline')
    accepted_id = snapshot.report_id
    existing = conn.execute('SELECT reviewed_hash FROM intelligence_accepted_briefs WHERE accepted_id=?',(accepted_id,)).fetchone()
    review_hash = reviewed_text_hash(snapshot,text)
    if existing:
        if existing[0] != review_hash:
            raise ValueError('This report already has different accepted wording; generate a new revision')
        return {'accepted_id':accepted_id,'already_accepted':True}
    accepted_ts=time.time()
    conn.execute('''INSERT INTO intelligence_accepted_briefs
        (accepted_id,scope_key,snapshot_json,reviewed_text,reviewed_hash,actor,reason,accepted_ts)
        VALUES (?,?,?,?,?,?,?,?)''',(accepted_id,scope_key(snapshot.scope),json.dumps(snapshot_dict,ensure_ascii=False,sort_keys=True),
            text,review_hash,str(actor).strip(),str(reason).strip(),accepted_ts))
    from freqinout.core.intelligence_acceptance import certify_acceptance
    certificate=certify_acceptance(conn,snapshot,reviewed_hash=review_hash,actor=actor,accepted_ts=accepted_ts)
    conn.execute('INSERT INTO intelligence_acceptance_certificates VALUES (?,?)',(accepted_id,json.dumps(certificate,sort_keys=True)))
    return {'accepted_id':accepted_id,'already_accepted':False}


def _verify_baseline_origin(conn, snapshot):
    ctx=snapshot.incident_context
    if not ctx.get('prior_accepted_id'):
        return True
    certificate=ctx['baseline_certificate']
    row=conn.execute('''SELECT c.certificate_json,i.public_key FROM intelligence_acceptance_certificates c
        JOIN intelligence_acceptance_identity i ON i.singleton=1 WHERE c.accepted_id=?''',(ctx['prior_accepted_id'],)).fetchone()
    if not row or row[1]!=certificate['public_key'] or digest(json.loads(row[0]))!=digest(certificate):
        raise ValueError('Accepted baseline does not belong to this station ledger; regenerate locally')
    return True


def verify_incident_baseline_origin(db_path, snapshot):
    """Worker-side origin pinning; pure file verification checks integrity only."""
    if snapshot.schema_version!=6 or not snapshot.incident_context.get('prior_accepted_id'):
        return True
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    conn=connect_sqlite_readonly(db_path,timeout=.5)
    try:
        return _verify_baseline_origin(conn,snapshot)
    finally:
        conn.close()
