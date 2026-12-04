"""Group-scoped evidence lineage and explainable review; no truth percentage.

Original-report independence, carrier identity, protocol authentication, source
reliability and usefulness are different dimensions. Similar text is a suggestion,
never an extra observer or a canonical merge.
"""
from __future__ import annotations

from collections import Counter
import json
import math
import re
import sqlite3
import time

from freqinout.core.intelligence_incidents import digest, incident_view

KINDS = {'lineage','source_reliability','identity_trust','claim_support','usefulness','official_context'}


def _group(value):
    return str(value or '').strip().lstrip('@').strip().upper()


def _affirmative_attribution(text, reporter, quote):
    name=r'(?<!\w)'+re.escape(reporter)+r'(?!\w)'
    attribution=name+r'\s+(?:(?:directly|personally|also)\s+)?(?:reported|reports|observed|saw|said|stated|wrote|confirmed|described)\b'
    if not re.search(attribution,quote,re.I):
        return False
    clauses=[part.strip() for part in re.split(r'[\n;]|(?<=[.!?])\s+',text) if quote in part]
    if not clauses: return False
    for clause in clauses:
        match=re.search(attribution,clause,re.I)
        if not match or '?' in clause: return False
        prefix=clause[:match.start()]
        if re.search(r'\b(?:not|no|never|denied|unconfirmed|unverified|maybe|perhaps|possibly|rumou?r|uncertain|whether|if)\b',prefix,re.I):
            return False
    # Explicit correction/denial elsewhere in this source cannot be hidden by
    # selecting a short earlier affirmative phrase.
    if re.search(name+r'\s+(?:(?:did|has|had|have)\s+not|never|may|might|reportedly|allegedly|denied)\b',text,re.I):
        return False
    return True


def ensure_evidence_quality_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_evidence_judgments (
        revision INTEGER PRIMARY KEY AUTOINCREMENT,incident_id TEXT NOT NULL,
        evidence_key TEXT NOT NULL,group_name TEXT NOT NULL,kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,recorded_ts REAL NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_evidence_judgment
        ON intelligence_evidence_judgments(incident_id,evidence_key,group_name,kind,revision)''')


def quality_revision(conn, incident_id):
    return conn.execute('SELECT COALESCE(MAX(revision),0) FROM intelligence_evidence_judgments WHERE incident_id=?',(incident_id,)).fetchone()[0]


def _judgments(conn, incident_id):
    rows=conn.execute('''SELECT j.* FROM intelligence_evidence_judgments j WHERE j.incident_id=?
        AND j.revision=(SELECT MAX(n.revision) FROM intelligence_evidence_judgments n
            WHERE n.incident_id=j.incident_id AND n.evidence_key=j.evidence_key
            AND n.group_name=j.group_name AND n.kind=j.kind) ORDER BY j.revision''',(incident_id,))
    names=[c[0] for c in rows.description]
    return [dict(zip(names,row)) for row in rows]


def apply_evidence_review(conn, *, incident_id, expected_incident_revision, expected_quality_revision,
                          evidence_key, kind, payload, actor, reason):
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    state=current_state(conn,incident_id)
    if state.get('superseded_by'):
        raise ValueError('Incident was merged; open its current incident before reviewing evidence')
    if state['revision']!=expected_incident_revision or quality_revision(conn,incident_id)!=expected_quality_revision:
        raise ValueError('Incident or evidence review changed; reload before saving')
    available=available_evidence_keys(conn,state)
    if evidence_key not in available:
        raise ValueError('Evidence is unavailable or changed; reload before reviewing')
    member=next(m for m in state['members'] if m['key']==evidence_key)
    group=_group(member['evidence'].get('group_name',''))
    actor,reason=str(actor).strip(),str(reason).strip()
    if kind not in KINDS or not actor or not reason or len(actor)>160 or len(reason)>2000:
        raise ValueError('Evidence review requires a supported dimension, reviewer and reason')
    if len(json.dumps(payload).encode())>16384:
        raise ValueError('Evidence judgment is too large')
    if kind=='lineage':
        allowed={'status','origin_id','original_reporter','copied_from_key','basis_quote'}
        if set(payload)-allowed or payload.get('status') not in {'unknown','known_copy','established_distinct'}:
            raise ValueError('Choose unknown, known copy or reviewed distinct origin')
        payload={key:str(payload.get(key,'')).strip() for key in allowed}
        if payload['status']=='established_distinct':
            item_id=member['evidence']['item_id']
            if item_id.startswith('analyst:'):
                from freqinout.core.intelligence_analyst import current_entry
                if current_entry(conn,item_id.removeprefix('analyst:')).get('source_link'):
                    raise ValueError('A copied received entry cannot count as an independent origin')
            if not payload['origin_id'] or not payload['original_reporter'] or not payload['basis_quote'] or payload['basis_quote'] not in member['evidence']['text']:
                raise ValueError('Distinct origin needs reviewed reporter/origin identity and an exact attribution quote')
            if not re.search(r'(?<!\w)'+re.escape(payload['original_reporter'])+r'(?!\w)',payload['basis_quote'],re.I):
                raise ValueError('Original reporter must be named in the reviewed attribution quote')
            if not _affirmative_attribution(member['evidence']['text'],payload['original_reporter'],payload['basis_quote']):
                raise ValueError('Distinct reporter needs affirmative source attribution, without negation or uncertainty')
            if payload['copied_from_key']:
                raise ValueError('A known copy cannot be counted as a distinct original')
        elif payload['status']=='known_copy':
            target=payload['copied_from_key']
            if target==evidence_key or target not in available:
                raise ValueError('Choose a different current source as the copied origin')
            other=next(m for m in state['members'] if m['key']==target)
            if _group(other['evidence'].get('group_name',''))!=group:
                raise ValueError('Copy lineage review must stay in the selected group')
            edges={j['evidence_key']:json.loads(j['payload_json']).get('copied_from_key','') for j in _judgments(conn,incident_id) if j['kind']=='lineage' and j['evidence_key'] in available}
            edges[evidence_key]=target; seen={evidence_key}
            while target:
                if target in seen: raise ValueError('Copy lineage cannot contain a cycle')
                seen.add(target); target=edges.get(target,'')
        elif any(payload[k] for k in allowed-{'status'}):
            raise ValueError('Unknown lineage cannot claim an original or copy relationship')
    elif kind=='official_context':
        from freqinout.core.official_context_matches import validate_official_association
        payload=validate_official_association(conn,state,member,payload)
    else:
        choices={'source_reliability':{'unknown','low','mixed','high'},
                 'identity_trust':{'unknown','untrusted','reviewed'},
                 'claim_support':{'unknown','unsupported','mixed','supported'},
                 'usefulness':{'unrated','irrelevant','duplicate','uncertain','false','useful'}}
        if set(payload)!={'value'} or payload['value'] not in choices[kind]:
            raise ValueError('Choose a supported value for this separate review dimension')
    cursor=conn.execute('''INSERT INTO intelligence_evidence_judgments
        (incident_id,evidence_key,group_name,kind,payload_json,actor,reason,recorded_ts)
        VALUES (?,?,?,?,?,?,?,?)''',(incident_id,evidence_key,group,kind,json.dumps(payload,sort_keys=True),actor,reason,time.time()))
    return {'saved':True,'quality_revision':cursor.lastrowid}


def evidence_quality(view, judgments, *, now, group='', concern_after_seconds=1800):
    if not math.isfinite(concern_after_seconds) or not 0<=concern_after_seconds<=604800:
        raise ValueError('Concern interval must be between zero and seven days')
    group=_group(group)
    members=[m for m in view['members'] if _group(m['evidence'].get('group_name',''))==group]
    keys={m['key'] for m in members}
    accepted={}
    for j in judgments:
        if j['evidence_key'] in keys and j['group_name']==group:
            accepted[(j['evidence_key'],j['kind'])]=json.loads(j['payload_json'])
    origins,rows=set(),[]
    origins_by_scope={}
    lineage_nodes=[]
    copies=unknown=0
    for member in members:
        key=member['key']; source=member['evidence']
        lineage=accepted.get((key,'lineage'),{'status':'unknown'})
        # A removed/revised copy origin cannot remain usable in the current view.
        if lineage['status']=='known_copy' and lineage.get('copied_from_key') not in keys:
            lineage={'status':'unknown'}
        if lineage['status']=='established_distinct':
            origins.add(lineage['origin_id'])
            lineage_nodes.append((member['scope'],lineage['origin_id'].casefold(),
                                  ' '.join(lineage['original_reporter'].casefold().split()),
                                  accepted.get((key,'claim_support'),{'value':'unknown'})['value']=='supported'))
        elif lineage['status']=='known_copy': copies+=1
        else: unknown+=1
        rows.append({'evidence_key':key,'item_id':source['item_id'],'carrier':source.get('from_call','') or 'unknown',
            'transport':source.get('source_family','') or 'unknown','lineage':lineage,
            'protocol_authentication':'unknown','identity_trust':accepted.get((key,'identity_trust'),{'value':'unknown'})['value'],
            'source_reliability':accepted.get((key,'source_reliability'),{'value':'unknown'})['value'],
            'claim_support':accepted.get((key,'claim_support'),{'value':'unknown'})['value'],
            'official_context':None,
            'usefulness':accepted.get((key,'usefulness'),{'value':'unrated'})['value']})
    # Several reports by one reviewed reporter, or several reporters attributed
    # to the same original report, do not create independent observers.
    parent={}
    def root(node):
        parent.setdefault(node,node)
        while parent[node]!=node:
            parent[node]=parent[parent[node]]; node=parent[node]
        return node
    for scope,origin,reporter,supported in lineage_nodes:
        a,b=('origin',origin),('reporter',reporter)
        parent[root(a)]=root(b)
    for scope,origin,reporter,supported in lineage_nodes:
        if supported:
            origins_by_scope.setdefault(scope,set()).add(root(('origin',origin)))
    independent_origins=len({root(('origin',origin)) for _,origin,_,_ in lineage_nodes})
    # Suggestions are bounded comparison work, never semantic source clipping.
    possible=[]; sample=members[:80]
    tokens={m['key']:set(re.findall(r'\w+',m['evidence']['text'][:4096].casefold())[:128]) for m in sample}
    hashes={m['key']:digest(m['evidence']['text']) for m in sample}
    for n,left in enumerate(sample):
        for right in sample[n+1:]:
            a,b=left['key'],right['key']; ta,tb=tokens[a],tokens[b]
            if len(ta)<8 or len(tb)<8: continue
            if hashes[a]==hashes[b] or len(ta&tb)/max(1,len(ta|tb))>=.85:
                possible.append({'left':a,'right':b,'reason':'Similar retained wording; copy/origin relationship needs review'})
                if len(possible)>=50: break
        if len(possible)>=50: break
    resolved={r['scope'] for r in view['resolutions'] if r['evidence_key'] in keys and r['scope'] not in view.get('resolution_review_scopes',[])}
    critical=[m for m in members if m['scope'] not in resolved and m['evidence'].get('severity','').lower() in {'critical','red','emergency'}]
    reasons=[]
    unsupported=[m for m in critical if len(origins_by_scope.get(m['scope'],set()))<2
                 or accepted.get((m['key'],'claim_support'),{'value':'unknown'})['value']!='supported']
    dated=[m['evidence']['event_ts'] for m in unsupported if 0<m['evidence']['event_ts']<=now]
    age=now-min(dated) if dated else None
    timed=bool(unsupported and age is not None and age>=concern_after_seconds)
    if unsupported:
        reasons.append('Reported critical impact lacks reviewed claim support or two reviewed distinct origins in its affected scope; copies and unknown origins do not add independence.')
        reasons.append('Source event age is unknown; timed corroboration threshold is not established.' if age is None else
                       f'{age:.0f} seconds since earliest unsupported critical source-reported event; this is not a first-receipt or radio-lead measurement.')
    if view['stale']: reasons.append('Evidence is stale or its event time is unknown; current conditions are not established.')
    if view.get('resolution_review_scopes'): reasons.append('Later or undated evidence needs scoped resolution review.')
    return {'group':group or 'Unassigned group','incident_id':view['incident_id'],'rows':rows,
        'metrics':{'linked_items_in_group':len(members),'parent_messages_in_group':len({m['evidence']['parent_id'] for m in members}),
                   'reviewed_distinct_origins':independent_origins,'reviewed_originated_reports':len(origins),
                   'known_copy_items':copies,'unknown_origin_items':unknown},
        'possible_copies':possible,'comparison_limited':len(members)>80 or len(possible)>=50,
        'comparison_basis':'First80 current group items, up to4096 characters and128 tokens each; suggestions only.',
        'review_needed':timed or bool(unsupported and age is None) or bool(view.get('resolution_review_scopes')),
        'concern_after_seconds':concern_after_seconds,'concern_basis':'earliest unsupported critical source-reported event age',
        'local_relevance':'unknown','trend':'not_assessed',
        'reasons':reasons,'radio_lead_seconds':None,'radio_lead_reason':'Comparable proven first-acquisition history is unavailable.'}


def read_evidence_quality(db_path, *, incident_id, group='', now=None, concern_after_seconds=1800):
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.intelligence_incident_store import current_state, available_evidence_keys
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN')
        state=current_state(conn,incident_id)
        if state.get('superseded_by'):
            raise ValueError('Incident was merged; open its current incident before reviewing evidence')
        group=_group(group)
        selected=[m for m in state['members'] if _group(m['evidence'].get('group_name',''))==group]
        partial=len(selected)!=len(state['members'])
        scoped=dict(state,members=selected)
        available=available_evidence_keys(conn,scoped)
        view=incident_view(scoped,available_keys=available,now=time.time() if now is None else now)
        view['partial_source_scope']=partial
        result=evidence_quality(view,_judgments(conn,incident_id),now=time.time() if now is None else now,group=group,concern_after_seconds=concern_after_seconds)
        # Official support stays separate from manual claim-support and origin
        # counters. A stale/changed public product cannot silently retain support.
        from freqinout.core.official_context_matches import match_official_context
        from freqinout.core.official_context import cache_view
        caches={}
        by_key={m['key']:m for m in view['members']}
        for judgment in _judgments(conn,incident_id):
            key=judgment['evidence_key']
            if judgment['kind']!='official_context' or key not in by_key: continue
            payload=json.loads(judgment['payload_json']);feed=payload['feed_id']
            if feed not in caches:
                row=conn.execute('SELECT * FROM intelligence_official_feeds WHERE feed_id=?',(feed,)).fetchone()
                try: caches[feed]=cache_view(dict(row),now=now) if row else None
                except (ValueError,TypeError,KeyError): caches[feed]=None
            cache=caches[feed]
            candidate={'eligible':False,'reason':'Official cache is unavailable'}
            if cache:
                candidate=match_official_context(state['identity'],cache,payload['record_id'],
                    reviewed_point=payload.get('reviewed_point'),claim_type=payload['claim_type'],
                    source_text=by_key[key]['evidence']['text'],traffic_partition=state['partition'],now=now)
            interpretation_current=(payload.get('incident_identity_hash')==digest(state['identity'])
                and payload.get('affected_scope')==by_key[key]['scope'])
            usable=bool(candidate['eligible'] and candidate.get('record_revision')==payload['record_revision'] and interpretation_current)
            reason=candidate['reason']
            if not interpretation_current: reason='Incident interpretation or affected scope changed; re-review official association.'
            elif candidate['eligible'] and not usable: reason='Official product changed; re-review its current version.'
            row=next(r for r in result['rows'] if r['evidence_key']==key)
            row['official_context']={'usable':usable,'feed_id':feed,'record_id':payload['record_id'],
                'relation':payload['relation'],'supports':payload['supports'],
                'reason':reason if not usable else 'Current reviewed official context; consequence claims remain separate.'}
        result.update(incident_revision=state['revision'],quality_revision=quality_revision(conn,incident_id),view=view)
        history=[]
        for row in conn.execute('''SELECT revision,evidence_key,kind,actor,reason,recorded_ts
            FROM intelligence_evidence_judgments WHERE incident_id=? AND group_name=?
            ORDER BY revision DESC LIMIT 200''',(incident_id,group)):
            entry=dict(row)
            entry['evidence_available']=entry.pop('evidence_key') in available
            if not entry['evidence_available']:
                entry['reason']='Evidence unavailable or revised; rationale retained in private audit.'
            history.append(entry)
        result['history']=tuple(history)
        return result
    finally:
        conn.close()
