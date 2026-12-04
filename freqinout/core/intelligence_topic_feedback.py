"""Audited, offline topic-match previews. Canonical topics are never rewritten.

Topic relevance is distinct from usefulness or truth. Human held-out labels are
required to qualify suggestion rules; no model, network or condition action is
enabled by this module. Source text is read live, not retained as a search index.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time

from freqinout.core.intelligence_incidents import digest
from freqinout.core.message_intelligence import TOPIC_TAXONOMY, _TOPIC_PATTERNS, _term_matches

JUDGMENTS={'irrelevant','duplicate','uncertain','false','useful'}
MAX_PREVIEW_ITEMS=200
MAX_PREVIEW_BYTES=1024*1024
MAX_EVALUATION_BYTES=2*1024*1024


def ensure_topic_feedback_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_topic_evaluations (
        evaluation_hash TEXT PRIMARY KEY,candidate_hash TEXT NOT NULL,record_json TEXT NOT NULL,
        actor TEXT NOT NULL,reason TEXT NOT NULL,recorded_ts REAL NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_topic_holdouts (
        item_id TEXT NOT NULL,parent_id TEXT NOT NULL,payload_hash TEXT NOT NULL,
        candidate_hash TEXT NOT NULL,evidence_key TEXT NOT NULL,evaluation_hash TEXT NOT NULL,
        PRIMARY KEY(item_id,evidence_key))''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_topic_holdout_parent ON intelligence_topic_holdouts(parent_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_topic_holdout_payload ON intelligence_topic_holdouts(payload_hash)')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_topic_rule_revisions (
        revision INTEGER PRIMARY KEY AUTOINCREMENT,topic TEXT NOT NULL,group_name TEXT NOT NULL,
        traffic_mode TEXT NOT NULL,state_json TEXT NOT NULL,action TEXT NOT NULL,actor TEXT NOT NULL,
        reason TEXT NOT NULL,recorded_ts REAL NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_intelligence_topic_rules
        ON intelligence_topic_rule_revisions(topic,group_name,traffic_mode,revision)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_topic_feedback (
        revision INTEGER PRIMARY KEY AUTOINCREMENT,topic TEXT NOT NULL,group_name TEXT NOT NULL,
        traffic_mode TEXT NOT NULL,item_id TEXT NOT NULL,evidence_key TEXT NOT NULL,
        parent_id TEXT NOT NULL,payload_hash TEXT NOT NULL,kind TEXT NOT NULL,judgment TEXT NOT NULL,
        relevant INTEGER,term TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,recorded_ts REAL NOT NULL)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_intelligence_topic_feedback
        ON intelligence_topic_feedback(topic,group_name,traffic_mode,revision)''')


def _scope(topic,group,traffic_mode):
    if topic not in TOPIC_TAXONOMY or traffic_mode not in {'normal','exercise'}:
        raise ValueError('Choose an existing topic and one traffic context')
    if not isinstance(group,str) or len(group)>64:
        raise ValueError('Enter a group of at most64 characters; blank means unassigned')
    return topic,group.strip().lstrip('@').upper(),traffic_mode


def _terms(values):
    if not isinstance(values,(list,tuple)) or len(values)>50:
        raise ValueError('Use at most50 literal terms per list')
    normalized=[]
    for term in values:
        if not isinstance(term,str) or len(term)>80 or not term.strip() or any(ord(c)<32 for c in term):
            raise ValueError('Terms must be nonempty literal text, at most80 characters')
        term=' '.join(term.casefold().split())
        if term not in normalized:normalized.append(term)
    return sorted(normalized)


def _current_rule(conn,topic,group,traffic_mode):
    row=conn.execute('''SELECT revision,state_json FROM intelligence_topic_rule_revisions
        WHERE topic=? AND group_name=? AND traffic_mode=? ORDER BY revision DESC LIMIT 1''',
        (topic,group,traffic_mode)).fetchone()
    return dict(json.loads(row[1]),revision=row[0]) if row else {'additions':[],'suppressions':[],'revision':0}


def _eligible(conn,item_id,scope):
    from freqinout.core.intelligence_incident_store import current_evidence
    from freqinout.core.message_intelligence_items import TrafficContext, intelligence_eligible
    ev=current_evidence(conn,item_id)
    if (ev.group_name.strip().lstrip('@').upper()!=scope[1] or
            not intelligence_eligible(TrafficContext(ev.context,ev.conflicted,exercise_id=ev.exercise_id),
                                     exercise_mode=scope[2]=='exercise')):
        raise ValueError('Source is outside selected group or traffic context')
    return ev


def _payload_hash(ev):
    return digest(' '.join(ev.text.casefold().split()))


def _holdout_candidates(conn,ev):
    return {r[0] for r in conn.execute('''SELECT candidate_hash FROM intelligence_topic_holdouts
        WHERE item_id=? OR parent_id=? OR payload_hash=?''',(ev.item_id,ev.parent_id,_payload_hash(ev)))}


def _matches(text,topic,additions,suppressions):
    haystack=' '+' '.join(text.casefold().split())+' '
    terms=[term for term in _TOPIC_PATTERNS.get(topic,()) if term.casefold() not in suppressions]
    base=any(_term_matches(haystack,term) for term in terms)
    # New terms are literal whole words/phrases; they cannot install regex/code.
    return base or any(re.search(r'(?<!\w)'+re.escape(term)+r'(?!\w)',haystack) is not None
                       for term in additions if term not in suppressions)


def _row(ev,topic,additions,suppressions):
    return {'item_id':ev.item_id,'key':ev.key,'parent_id':ev.parent_id,'text':ev.text,
        'source_topics':list(ev.topics),'protected_topics':list(ev.topics),
        'body_complete':ev.body_complete,'payload_hash':_payload_hash(ev),
        'before':_matches(ev.text,topic,(),()),'after':_matches(ev.text,topic,additions,suppressions)}


def _preview_hash(preview):
    return digest({k:v for k,v in preview.items() if k!='preview_hash'})


def _preview(conn,topic,group,traffic_mode,additions,suppressions):
    scope=_scope(topic,group,traffic_mode);additions=_terms(additions);suppressions=_terms(suppressions)
    if set(additions)&set(suppressions):
        raise ValueError('A literal term cannot be both added and suppressed')
    rule=_current_rule(conn,*scope)
    ids=conn.execute('''SELECT i.item_id FROM message_intelligence_items i
        JOIN message_projection p ON p.message_id=i.parent_id
        WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1
        AND UPPER(LTRIM(TRIM(COALESCE(p.group_name,'')),'@'))=?
        ORDER BY p.received_ts DESC,i.item_id LIMIT 401''',(scope[1],)).fetchall()
    # Manual public entries use the same source adapter. Restricted entries do
    # not enter this unrestricted topic review or its feedback history.
    local=conn.execute('''SELECT r.entry_id FROM intelligence_entry_revisions r
        WHERE revision=(SELECT MAX(n.revision) FROM intelligence_entry_revisions n WHERE n.entry_id=r.entry_id)
        AND json_extract(state_json,'$.handling')='public' AND json_extract(state_json,'$.withdrawn')=0
        AND json_extract(state_json,'$.group')=? ORDER BY revision DESC LIMIT 201''',(scope[1],)).fetchall()
    handles=[r[0] for r in ids]+['analyst:'+r[0] for r in local]
    rows=[];text_bytes=0;byte_limited=False
    for item_id in handles:
        try:ev=_eligible(conn,item_id,scope)
        except ValueError:continue
        if _holdout_candidates(conn,ev):continue
        size=len(ev.text.encode('utf-8'))
        if text_bytes+size>MAX_PREVIEW_BYTES:
            byte_limited=True;break
        text_bytes+=size
        rows.append(_row(ev,topic,additions,suppressions))
        if len(rows)>MAX_PREVIEW_ITEMS:break
    limited=byte_limited or len(rows)>MAX_PREVIEW_ITEMS or len(ids)==401 or len(local)==201
    rows=rows[:MAX_PREVIEW_ITEMS]
    preview={'topic':scope[0],'group':scope[1],'traffic_mode':scope[2],
        'rule_revision':rule['revision'],'additions':additions,'suppressions':suppressions,'rows':rows,
        'limited':limited,'before_matches':sum(r['before'] for r in rows),
        'after_matches':sum(r['after'] for r in rows),'preview_only':True,
        'protected_topic_policy':'All stored/source-assigned topics remain unchanged; only lexical suggestions are previewed.'}
    preview['preview_hash']=_preview_hash(preview)
    return preview


def coverage_readiness(db_path=None):
    # Neither a configured receiver nor a message timestamp establishes the
    # intervals when this station could have heard absent traffic. No adapter
    # in the qualified dataset supplies that complete durable history yet.
    return {'status':'unavailable','anomaly':None,'condition_change':None,
        'missing':['receiver availability history','actual radio/frequency/mode history',
                   'schedule and operating opportunity','adapter health history','comparable baseline and time window'],
        'reason':'Retained traffic and current settings do not prove receive opportunity; silence is not an outage.'}


def read_topic_feedback(db_path,*,topic='Weather',group='',traffic_mode='normal',additions=(),suppressions=()):
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    scope=_scope(topic,group,traffic_mode);conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_topic_rule_revisions'").fetchone():
            return {'schema_available':False,'preview':None,'history':[],
                    'coverage_readiness':coverage_readiness(),'assistance':{'enabled':False}}
        preview=_preview(conn,*scope,additions,suppressions)
        history=[dict(r) for r in conn.execute('''SELECT revision,action,actor,reason,recorded_ts,state_json
            FROM intelligence_topic_rule_revisions WHERE topic=? AND group_name=? AND traffic_mode=?
            ORDER BY revision DESC LIMIT 200''',scope)]
        feedback=[dict(r) for r in conn.execute('''SELECT revision,item_id,kind,judgment,relevant,term,actor,recorded_ts
            FROM intelligence_topic_feedback WHERE topic=? AND group_name=? AND traffic_mode=?
            ORDER BY revision DESC LIMIT 200''',scope)]
        return {'schema_available':True,'preview':preview,'history':history,'feedback':feedback,
            'rule':_current_rule(conn,*scope),'coverage_readiness':coverage_readiness(),
            'assistance':{'enabled':False,'cloud_egress':False,'reason':'Optional model assistance is not installed or qualified.'}}
    finally:conn.close()


def apply_topic_rule_review(conn,*,action,topic,group,traffic_mode,expected_revision,payload,actor,reason):
    from freqinout.core.intelligence_analyst import _reviewer
    actor,reason=_reviewer(actor,reason);scope=_scope(topic,group,traffic_mode)
    rule=_current_rule(conn,*scope)
    if rule['revision']!=expected_revision:
        raise ValueError('Rule changed; reload its preview before saving')
    if action=='save_preview':
        preview=payload['preview']
        current=_preview(conn,*scope,preview['additions'],preview['suppressions'])
        if current!=preview or preview.get('preview_hash')!=_preview_hash(preview):
            raise ValueError('Source scope or preview changed; preview again before saving')
        state={'additions':current['additions'],'suppressions':current['suppressions'],
            'preview_hash':current['preview_hash'],'source_keys':[r['key'] for r in current['rows']],
            'training_sources':[{k:r[k] for k in ('item_id','key','parent_id','payload_hash')} for r in current['rows']],
            'preview_only':True}
    elif action=='rollback':
        row=conn.execute('''SELECT state_json FROM intelligence_topic_rule_revisions
            WHERE topic=? AND group_name=? AND traffic_mode=? AND revision=?''',(*scope,payload['revision'])).fetchone()
        if not row:raise ValueError('Select an earlier revision in this topic/group/context')
        old=json.loads(row[0]);state={'additions':old['additions'],'suppressions':old['suppressions'],
            'rollback_revision':payload['revision'],'preview_only':True}
    else:raise ValueError('Only reviewed preview save or rollback is available before qualification')
    revision=conn.execute('''INSERT INTO intelligence_topic_rule_revisions
        (topic,group_name,traffic_mode,state_json,action,actor,reason,recorded_ts) VALUES (?,?,?,?,?,?,?,?)''',
        (*scope,json.dumps(state,sort_keys=True),action,actor,reason,time.time())).lastrowid
    return dict(state,revision=revision)


def apply_topic_feedback(conn,*,topic,group,traffic_mode,item_id,expected_key,kind,judgment,relevant,
                         term,actor,reason):
    from freqinout.core.intelligence_analyst import _reviewer
    actor,reason=_reviewer(actor,reason);scope=_scope(topic,group,traffic_mode)
    if kind not in {'noisy_term','missed_item'} or judgment not in JUDGMENTS or (relevant is not None and type(relevant) is not bool):
        raise ValueError('Keep topic relevance and the separate usefulness judgment explicit')
    term=_terms([term])[0] if term else ''
    if kind=='noisy_term' and not term:raise ValueError('A noisy-term report needs its literal term')
    ev=_eligible(conn,item_id,scope)
    if ev.key!=expected_key:raise ValueError('Source changed or was withdrawn; reload before feedback')
    if _holdout_candidates(conn,ev):
        raise ValueError('This source is reserved held-out traffic; it cannot become training feedback')
    revision=conn.execute('''INSERT INTO intelligence_topic_feedback
        (topic,group_name,traffic_mode,item_id,evidence_key,parent_id,payload_hash,kind,judgment,relevant,term,actor,reason,recorded_ts)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(*scope,item_id,ev.key,ev.parent_id,_payload_hash(ev),kind,judgment,
            None if relevant is None else int(relevant),term,actor,reason,time.time())).lastrowid
    return {'revision':revision,'saved':True,'canonical_topics_changed':False}


def _metrics(truth,prediction):
    tp=sum(t and p for t,p in zip(truth,prediction));fp=sum(not t and p for t,p in zip(truth,prediction))
    fn=sum(t and not p for t,p in zip(truth,prediction));tn=len(truth)-tp-fp-fn
    return {'n':len(truth),'tp':tp,'fp':fp,'fn':fn,'tn':tn,
        'precision':tp/(tp+fp) if tp+fp else None,'recall':tp/(tp+fn) if tp+fn else None}


def _evaluate_conn(conn,*,topic,group='',traffic_mode='normal',additions=(),suppressions=(),labels,actor,reason):
    """Evaluate held-out human labels, never the examples used to tune a rule."""
    from freqinout.core.intelligence_analyst import _reviewer
    actor,reason=_reviewer(actor,reason);scope=_scope(topic,group,traffic_mode)
    additions=_terms(additions);suppressions=_terms(suppressions)
    if set(additions)&set(suppressions):
        raise ValueError('A term cannot be both added and suppressed')
    candidate_hash=digest({'policy_version':1,'topic':topic,'group':scope[1],'traffic_mode':traffic_mode,
        'additions':additions,'suppressions':suppressions,'baseline_terms':_TOPIC_PATTERNS[topic]})
    if not isinstance(labels,(list,tuple)) or not 2<=len(labels)<=200:
        raise ValueError('Use2–200 human-labeled held-out items with positive and negative examples')
    feedback=conn.execute('SELECT parent_id,payload_hash,item_id FROM intelligence_topic_feedback LIMIT 10001').fetchall()
    if len(feedback)>10000:
        raise ValueError('Training feedback exceeds bounded qualification inventory; partition its review first')
    parents={r[0] for r in feedback};payloads={r[1] for r in feedback};training_ids={r[2] for r in feedback}
    rule_rows=conn.execute('SELECT state_json FROM intelligence_topic_rule_revisions LIMIT 1001').fetchall()
    if len(rule_rows)>1000:
        raise ValueError('Rule history exceeds bounded qualification inventory')
    for row in rule_rows:
        state=json.loads(row[0])
        for source in state.get('training_sources',[]):
            parents.add(source['parent_id']);payloads.add(source['payload_hash']);training_ids.add(source['item_id'])
    rows=[];seen=set();text_bytes=0
    for label in labels:
        if type(label.get('relevant')) is not bool or label['item_id'] in seen:
            raise ValueError('Every distinct held-out item needs explicit human topic relevance')
        seen.add(label['item_id']);ev=_eligible(conn,label['item_id'],scope)
        if ev.key!=label['key'] or not ev.body_complete:
            raise ValueError('Held-out source changed or is incomplete; obtain current source review')
        text_bytes+=len(ev.text.encode('utf-8'))
        if text_bytes>MAX_EVALUATION_BYTES:
            raise ValueError('Held-out source text exceeds2MiB; use a smaller reviewed set')
        if ev.parent_id in parents or _payload_hash(ev) in payloads:
            raise ValueError('Held-out traffic overlaps a training parent or copied payload')
        if _holdout_candidates(conn,ev)-{candidate_hash}:
            raise ValueError('Held-out source was already exposed to a different candidate; use a fresh evaluation set')
        rows.append((_row(ev,topic,additions,suppressions),label['relevant']))
    # Reviewed incident membership is another known leakage boundary, even
    # when different source parents have different retained wording.
    history=conn.execute('SELECT incident_id,state_json FROM intelligence_incident_revisions LIMIT 1001')
    incidents={};deadline=time.monotonic()+2
    for index,row in enumerate(history):
        if index>=1000 or time.monotonic()>deadline:
            raise ValueError('Incident history exceeds bounded held-out leakage audit')
        state=json.loads(row[1]);members=incidents.setdefault(row[0],set())
        members.update(m['evidence']['item_id'] for m in state['members'])
    for members in incidents.values():
        if members&training_ids and members&seen:
            raise ValueError('Held-out traffic shares a known incident with training examples')
    truth=[truth for row,truth in rows]
    if not any(truth) or all(truth):raise ValueError('Held-out evaluation needs positive and negative labels')
    baseline=_metrics(truth,[row['before'] for row,t in rows]);candidate=_metrics(truth,[row['after'] for row,t in rows])
    improved=(candidate['fp']<=baseline['fp'] and candidate['fn']<=baseline['fn'] and
              (candidate['fp']<baseline['fp'] or candidate['fn']<baseline['fn']))
    record={'policy_version':1,'topic':topic,'group':scope[1],'traffic_mode':traffic_mode,
        'candidate_hash':candidate_hash,'baseline_terms':list(_TOPIC_PATTERNS[topic]),
        'additions':additions,'suppressions':suppressions,'reviewer':actor,'reason':reason,'evaluated_ts':time.time(),
        'labels':[{'item_id':row['item_id'],'key':row['key'],'parent_id':row['parent_id'],'payload_hash':row['payload_hash'],
                   'relevant':truth,'before':row['before'],'after':row['after']} for row,truth in rows],
        'baseline':baseline,'candidate':candidate,'measurable_benefit':improved,
        'qualification':'candidate_for_review' if improved else 'not_qualified',
        'metric_scope':'Human topic relevance of lexical match suggestions; not truth, independence, traffic counts or canonical tag accuracy.',
        'limitations':['No automatic rule activation. Unsupported-claim and existing behavior regression gates remain required.',
                      'Only known parent/payload/incident overlaps can be excluded; unknown lineage remains a limitation.']}
    record['evaluation_hash']=digest(record)
    return record


def apply_topic_evaluation(conn,*,record):
    if record.get('evaluation_hash')!=digest({k:v for k,v in record.items() if k!='evaluation_hash'}):
        raise ValueError('Evaluation record changed')
    current=_evaluate_conn(conn,topic=record['topic'],group=record['group'],traffic_mode=record['traffic_mode'],
        additions=record['additions'],suppressions=record['suppressions'],labels=record['labels'],
        actor=record['reviewer'],reason=record['reason'])
    stable=lambda r:{k:v for k,v in r.items() if k not in {'evaluation_hash','evaluated_ts'}}
    if stable(record)!=stable(current):
        raise ValueError('Training inventory or evaluated sources changed; repeat qualification')
    conn.execute('''INSERT OR IGNORE INTO intelligence_topic_evaluations
        (evaluation_hash,candidate_hash,record_json,actor,reason,recorded_ts) VALUES (?,?,?,?,?,?)''',
        (record['evaluation_hash'],record['candidate_hash'],json.dumps(record,sort_keys=True),
         record['reviewer'],record['reason'],record['evaluated_ts']))
    for label in record['labels']:
        conn.execute('''INSERT OR IGNORE INTO intelligence_topic_holdouts
            (item_id,parent_id,payload_hash,candidate_hash,evidence_key,evaluation_hash) VALUES (?,?,?,?,?,?)''',
            (label['item_id'],label['parent_id'],label['payload_hash'],record['candidate_hash'],label['key'],record['evaluation_hash']))
    return record


def evaluate_topic_rules(db_path,**arguments):
    """Worker evaluation plus serial audit; evaluated sources stay held out."""
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    from freqinout.core.message_projection_writer import get_projection_writer
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        conn.execute('BEGIN')
        record=_evaluate_conn(conn,**arguments)
    finally:
        conn.close()
    return get_projection_writer(db_path).submit_topic_evaluation(record=record).result(timeout=10)
