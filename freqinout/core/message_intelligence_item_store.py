"""CP-owned intelligence items. Parse in preparation workers, persist in the writer.

Canonical messages remain the inbox authority. All item reads join that authority
so archive/deletion cannot be bypassed through an intelligence index.
"""
from __future__ import annotations

from freqinout.core.message_status import message_status_values

from dataclasses import asdict, replace
import datetime as dt
import hashlib
import json
import sqlite3
import time
from typing import Mapping

ITEM_POLICY_VERSION = 1


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _safe_json_list(value):
    try:
        result = json.loads(value or '[]')
        return tuple(result) if isinstance(result, list) else ()
    except (ValueError, TypeError):
        return ()


def _dict(row, cursor=None):
    if isinstance(row, sqlite3.Row):
        return dict(row)
    if isinstance(row, Mapping):
        return dict(row)
    return dict(zip((c[0] for c in cursor.description), row))


def ensure_intelligence_item_schema(conn):
    schema = '''
        CREATE TABLE IF NOT EXISTS intelligence_segmentation_overrides (
            revision INTEGER PRIMARY KEY AUTOINCREMENT,parent_id TEXT NOT NULL,
            parent_revision TEXT NOT NULL,spans_json TEXT NOT NULL,
            reason TEXT NOT NULL,actor TEXT NOT NULL,created_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_intelligence_segmentation_parent
            ON intelligence_segmentation_overrides(parent_id,revision);
        CREATE TABLE IF NOT EXISTS message_intelligence_parents (
            parent_id TEXT PRIMARY KEY, parent_revision TEXT NOT NULL,
            parser_version INTEGER NOT NULL, policy_version INTEGER NOT NULL,
            is_bulletin INTEGER NOT NULL, body_complete INTEGER NOT NULL,
            review_reason TEXT NOT NULL, context_json TEXT NOT NULL,
            source_text TEXT NOT NULL, prepared_order_ns INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_intelligence_parent_complete ON message_intelligence_parents(body_complete,parent_id);
        CREATE TABLE IF NOT EXISTS message_intelligence_items (
            item_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL,
            parent_revision TEXT NOT NULL, ordinal INTEGER NOT NULL,
            context_kind TEXT NOT NULL, context_conflicted INTEGER NOT NULL,
            data_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_intelligence_items_parent
            ON message_intelligence_items(parent_id,ordinal);
        CREATE INDEX IF NOT EXISTS idx_intelligence_items_context
            ON message_intelligence_items(context_kind,context_conflicted,parent_id);
        CREATE TABLE IF NOT EXISTS message_intelligence_item_topics (
            item_id TEXT NOT NULL,topic TEXT NOT NULL,PRIMARY KEY(item_id,topic)
        );
        CREATE INDEX IF NOT EXISTS idx_intelligence_item_topic
            ON message_intelligence_item_topics(topic,item_id);
        CREATE TABLE IF NOT EXISTS intelligence_item_context_overrides (
            revision INTEGER PRIMARY KEY AUTOINCREMENT,item_id TEXT NOT NULL,
            kind TEXT NOT NULL,reason TEXT NOT NULL,actor TEXT NOT NULL,
            created_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_intelligence_context_override
            ON intelligence_item_context_overrides(item_id,revision);
    '''
    from freqinout.core.intelligence_index_repair import ensure_index_repair_schema
    ensure_index_repair_schema(conn)
    from freqinout.core.intelligence_receipt_context import ensure_receipt_context_schema
    ensure_receipt_context_schema(conn)
    for statement in schema.split(';'):
        if statement.strip():
            conn.execute(statement)
    if 'prepared_order_ns' not in {row[1] for row in conn.execute('PRAGMA table_info(message_intelligence_parents)')}:
        conn.execute('ALTER TABLE message_intelligence_parents ADD COLUMN prepared_order_ns INTEGER NOT NULL DEFAULT 0')


def attach_message_intelligence(message, text=None, *, body_complete=False):
    """Prepare exact spans and context before a projection bundle is submitted."""
    from freqinout.core.message_intelligence_items import prepare_intelligence_items
    raw = str(text if text is not None else message.body_preview or message.summary or message.subject)
    from freqinout.core.message_traffic_policy import source_context_from_metadata
    context = source_context_from_metadata(message.intelligence) or source_context_from_metadata(message.entities)
    prepared = prepare_intelligence_items(message.message_id, raw, subject=message.subject,
                                         source_context=context, body_complete=body_complete)
    payload = asdict(prepared)
    payload['body_complete'] = bool(body_complete)
    payload['prepared_order_ns'] = time.time_ns()
    from freqinout.core.intelligence_receipts import contains_rrsr
    is_receipt = contains_rrsr(raw, message.subject)
    receipt = {'contains_rrsr_receipt': is_receipt} if is_receipt or 'contains_rrsr_receipt' in message.intelligence else {}
    return replace(message, intelligence={**message.intelligence, **receipt, 'items_v1': payload})


def persist_prepared_intelligence(conn, prepared):
    """Schema-free DML, atomic with the canonical parent update. No parsing/I/O."""
    data = asdict(prepared) if not isinstance(prepared, Mapping) else dict(prepared)
    parent_id = data['parent_id']
    items = data['items']
    segmentation=conn.execute('SELECT revision FROM intelligence_segmentation_overrides WHERE parent_id=? ORDER BY revision DESC LIMIT 1',(parent_id,)).fetchone()
    if segmentation and data.get('segmentation_revision') != segmentation[0]:
        raise ValueError('Grouping changed during preparation; reproject the current source')
    # Refuse partial or unrelated prepared sets rather than indexing bad lineage.
    if len(items) > 200 or any(i['parent_id'] != parent_id or i['parent_revision'] != data['parent_revision'] for i in items):
        raise ValueError('Invalid intelligence item set')
    if len({i['item_id'] for i in items}) != len(items):
        raise ValueError('Repeated intelligence item identity')
    old = conn.execute('SELECT body_complete,parent_revision,prepared_order_ns FROM message_intelligence_parents WHERE parent_id=?', (parent_id,)).fetchone()
    order=int(data.get('prepared_order_ns',0))
    if old and old[2] and order < old[2]:
        raise ValueError('Stale prepared source revision; refresh the native source before retrying')
    complete = bool(data.get('body_complete', all(i['body_complete'] for i in items)))
    # A preview receipt of a proven canonical copy cannot replace retained full text.
    if old and old[0] and not complete and old[1] == data['parent_revision']:
        return
    parent_values = (data['parent_revision'],data['parser_version'],ITEM_POLICY_VERSION,
                     int(data['is_bulletin']),int(complete),data['review_reason'],_json(data['context']),data['text'])
    old_parent = conn.execute('''SELECT parent_revision,parser_version,policy_version,is_bulletin,
        body_complete,review_reason,context_json,source_text FROM message_intelligence_parents WHERE parent_id=?''', (parent_id,)).fetchone()
    expected_rows = sorted((item['item_id'],parent_id,data['parent_revision'],item['ordinal'],
                            item['context']['kind'],int(item['context']['conflicted']),_json(item)) for item in items)
    existing_rows = conn.execute('''SELECT item_id,parent_id,parent_revision,ordinal,context_kind,
        context_conflicted,data_json FROM message_intelligence_items WHERE parent_id=? ORDER BY item_id LIMIT 201''', (parent_id,)).fetchall()
    expected_topics = sorted((item['item_id'],topic) for item in items for topic in item['topics'])
    existing_topics = conn.execute('''SELECT t.item_id,t.topic FROM message_intelligence_item_topics t
        JOIN message_intelligence_items i ON i.item_id=t.item_id WHERE i.parent_id=? ORDER BY t.item_id,t.topic LIMIT 10001''', (parent_id,)).fetchall()
    if (old_parent is not None and tuple(old_parent) == parent_values
            and [tuple(row) for row in existing_rows] == expected_rows):
        # Reprojecting the same retained source must not look like deleting and
        # restoring its evidence. Keep the real newer publisher watermark while
        # preserving exact items, context history and dependent source epochs.
        if order != old[2]:
            conn.execute('UPDATE message_intelligence_parents SET prepared_order_ns=? WHERE parent_id=?', (order,parent_id))
        if [tuple(row) for row in existing_topics] != expected_topics:
            conn.execute('DELETE FROM message_intelligence_item_topics WHERE item_id IN (SELECT item_id FROM message_intelligence_items WHERE parent_id=?)', (parent_id,))
            conn.executemany('INSERT INTO message_intelligence_item_topics VALUES(?,?)', expected_topics)
        return
    prior_items=conn.execute('SELECT item_id,data_json FROM message_intelligence_items WHERE parent_id=?',(parent_id,)).fetchall()
    conn.execute('DELETE FROM message_intelligence_item_topics WHERE item_id IN (SELECT item_id FROM message_intelligence_items WHERE parent_id=?)', (parent_id,))
    conn.execute('DELETE FROM message_intelligence_items WHERE parent_id=?', (parent_id,))
    conn.execute('''INSERT INTO message_intelligence_parents VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(parent_id) DO UPDATE SET parent_revision=excluded.parent_revision,
        parser_version=excluded.parser_version,policy_version=excluded.policy_version,
        is_bulletin=excluded.is_bulletin,body_complete=excluded.body_complete,
        review_reason=excluded.review_reason,context_json=excluded.context_json,
        source_text=excluded.source_text,prepared_order_ns=excluded.prepared_order_ns''',
        (parent_id,data['parent_revision'],data['parser_version'],ITEM_POLICY_VERSION,
         int(data['is_bulletin']),int(complete),data['review_reason'],_json(data['context']),data['text'],order))
    for item in items:
        ctx = item['context']
        equivalents=[(old_id,json.loads(raw)) for old_id,raw in prior_items
                     if all(json.loads(raw).get(k)==item.get(k) for k in ('text','heading','context'))]
        new_matches=[i for i in items if all(i.get(k)==item.get(k) for k in ('text','heading','context'))]
        if len(equivalents)==len(new_matches)==1 and equivalents[0][0]!=item['item_id']:
            conn.execute('''INSERT INTO intelligence_item_context_overrides(item_id,kind,reason,actor,created_utc)
                SELECT ?,kind,reason,actor,created_utc FROM intelligence_item_context_overrides
                WHERE item_id=? ORDER BY revision''',(item['item_id'],equivalents[0][0]))
        conn.execute('INSERT INTO message_intelligence_items VALUES(?,?,?,?,?,?,?)',
                     (item['item_id'],parent_id,data['parent_revision'],item['ordinal'],ctx['kind'],int(ctx['conflicted']),_json(item)))
        conn.executemany('INSERT INTO message_intelligence_item_topics VALUES(?,?)',
                         ((item['item_id'],topic) for topic in item['topics']))


def persist_message_intelligence(conn, message):
    prepared = message.intelligence.get('items_v1')
    if isinstance(prepared, Mapping):
        persist_prepared_intelligence(conn, prepared)
        refresh_context_overrides(conn,message.message_id)


def query_intelligence_items(conn, *, parent_id='', exercise_mode=False,
                             include_excluded=False, include_archived=False, limit=200):
    """Bounded indexed item query. Raw parent remains one canonical message."""
    from freqinout.core.message_intelligence_items import TrafficContext, intelligence_eligible
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_intelligence_items'").fetchone():
        return ()
    clauses = ['p.deleted=0', 'p.inbox_visible=1']
    args = []
    if not include_archived:
        clauses.append('p.archived=0')
    if parent_id:
        clauses.append('i.parent_id=?')
        args.append(parent_id)
    # Eligibility must precede LIMIT so excluded exercise rows cannot starve real items.
    if not include_excluded:
        clauses.append("COALESCE(json_extract(i.data_json,'$.body_complete'),0)=1")
        clauses.append("COALESCE(o.kind,i.context_kind) = 'exercise'" if exercise_mode else
                       "COALESCE(o.kind,i.context_kind) IN ('real','unknown')")
        clauses.append("CASE WHEN o.kind IS NOT NULL THEN o.kind != 'unknown' ELSE i.context_conflicted=0 END")
    size = min(200, max(1, int(limit)))
    cursor = conn.execute('''SELECT i.data_json,o.kind AS override_kind,o.reason AS override_reason,
        o.actor AS override_actor,p.source_family,p.from_call,p.to_call,p.group_name,
        p.received_utc,p.received_ts,p.event_utc,p.severity
        FROM message_intelligence_items i JOIN message_projection p ON p.message_id=i.parent_id
        LEFT JOIN intelligence_item_context_overrides o ON o.revision=(
            SELECT MAX(revision) FROM intelligence_item_context_overrides WHERE item_id=i.item_id)
        WHERE '''+' AND '.join(clauses)+' ORDER BY p.received_ts DESC,i.parent_id,i.ordinal LIMIT ?',(*args,size))
    out = []
    for row in cursor.fetchall():
        row = _dict(row,cursor)
        item = json.loads(row.pop('data_json'))
        item['original_context'] = dict(item['context'])
        kind = row.pop('override_kind')
        if kind:
            item['context'] = {**item['context'],'kind':kind,'conflicted':kind == 'unknown',
                               'reason':row['override_reason']}
        item.update(row)
        ctx = TrafficContext(**item['context'])
        if include_excluded or intelligence_eligible(ctx,exercise_mode=exercise_mode):
            out.append(item)
    return tuple(out)


def override_intelligence_item_context(conn, item_id, kind, reason, actor):
    if kind not in {'real','exercise','test','unknown'} or not reason.strip() or not actor.strip():
        raise ValueError('Context correction requires a valid kind, actor and reason')
    if not conn.execute('SELECT 1 FROM message_intelligence_items WHERE item_id=?',(item_id,)).fetchone():
        raise ValueError('Intelligence item is no longer current; review the revised source')
    conn.execute('INSERT INTO intelligence_item_context_overrides(item_id,kind,reason,actor,created_utc) VALUES(?,?,?,?,?)',
                 (item_id,kind,reason.strip(),actor.strip(),dt.datetime.now(dt.timezone.utc).isoformat()))
    parent_id=conn.execute('SELECT parent_id FROM message_intelligence_items WHERE item_id=?',(item_id,)).fetchone()[0]
    refresh_context_overrides(conn,parent_id)


def refresh_context_overrides(conn, parent_id):
    current=conn.execute('SELECT intelligence_json FROM message_projection WHERE message_id=?',(parent_id,)).fetchone()
    if not current:
        return
    metadata=json.loads(current[0] or '{}')
    rows=conn.execute('''SELECT o.item_id,o.kind,o.reason FROM intelligence_item_context_overrides o
        JOIN message_intelligence_items i ON o.item_id=i.item_id WHERE i.parent_id=?
        AND o.revision=(SELECT MAX(revision) FROM intelligence_item_context_overrides WHERE item_id=o.item_id)''',(parent_id,)).fetchall()
    metadata['operator_item_contexts']={item_id:{'kind':kind,'reason':reason} for item_id,kind,reason in rows}
    conn.execute('UPDATE message_projection SET intelligence_json=? WHERE message_id=?',(_json(metadata),parent_id))
    from freqinout.core.ops_focus import index_message_for_ops_focus
    cursor=conn.execute('SELECT * FROM message_projection WHERE message_id=?',(parent_id,))
    row=cursor.fetchone()
    if row:
        index_message_for_ops_focus(conn,_dict(row,cursor))
    conn.execute('UPDATE message_projection_generation SET generation=generation+1 WHERE singleton=1')
    from freqinout.core.intelligence_receipt_context import queue_context_reconciliation
    queue_context_reconciliation(conn,parent_id)


def move_intelligence_items(conn, old_parent_id, new_parent_id):
    """Proven canonical relink; retain overrides only with exact matching item text."""
    if old_parent_id == new_parent_id:
        return
    old = conn.execute('SELECT * FROM message_intelligence_parents WHERE parent_id=?',(old_parent_id,)).fetchone()
    if not old:
        return
    old_group=conn.execute('SELECT parent_revision,spans_json FROM intelligence_segmentation_overrides WHERE parent_id=? ORDER BY revision DESC LIMIT 1',(old_parent_id,)).fetchone()
    new_group=conn.execute('SELECT parent_revision,spans_json FROM intelligence_segmentation_overrides WHERE parent_id=? ORDER BY revision DESC LIMIT 1',(new_parent_id,)).fetchone()
    if old_group and new_group and tuple(old_group)!=tuple(new_group):
        raise ValueError('Competing reviewed grouping decisions require review before canonical merge')
    conn.execute('UPDATE intelligence_segmentation_overrides SET parent_id=? WHERE parent_id=?',(new_parent_id,old_parent_id))
    conn.execute('UPDATE intelligence_receipt_links SET parent_id=? WHERE parent_id=?',(new_parent_id,old_parent_id))
    conn.execute('UPDATE intelligence_observation_links SET parent_id=? WHERE parent_id=?',(new_parent_id,old_parent_id))
    conn.execute('DELETE FROM intelligence_context_reconcile_queue WHERE parent_id=?',(old_parent_id,))
    new = conn.execute('SELECT 1 FROM message_intelligence_parents WHERE parent_id=?',(new_parent_id,)).fetchone()
    if not new:
        conn.execute('UPDATE message_intelligence_parents SET parent_id=? WHERE parent_id=?',(new_parent_id,old_parent_id))
        cursor = conn.execute('SELECT item_id,data_json FROM message_intelligence_items WHERE parent_id=?',(old_parent_id,))
        for item_id,raw in cursor.fetchall():
            item=json.loads(raw)
            item['parent_id']=new_parent_id
            conn.execute('UPDATE message_intelligence_items SET parent_id=?,data_json=? WHERE item_id=?',(new_parent_id,_json(item),item_id))
    else:
        # Ambiguous duplicate wording must never transfer a judgment by ordinal.
        old_items=conn.execute('SELECT item_id,data_json FROM message_intelligence_items WHERE parent_id=?',(old_parent_id,)).fetchall()
        new_items=conn.execute('SELECT item_id,data_json FROM message_intelligence_items WHERE parent_id=?',(new_parent_id,)).fetchall()
        for old_id,old_raw in old_items:
            a=json.loads(old_raw)
            matches=[i for i,raw in new_items if all(json.loads(raw).get(k)==a.get(k) for k in ('text','heading','context'))]
            old_matches=[i for i,raw in old_items if all(json.loads(raw).get(k)==a.get(k) for k in ('text','heading','context'))]
            if len(matches)==len(old_matches)==1:
                old_override=conn.execute('SELECT kind FROM intelligence_item_context_overrides WHERE item_id=? ORDER BY revision DESC LIMIT 1',(old_id,)).fetchone()
                new_override=conn.execute('SELECT kind FROM intelligence_item_context_overrides WHERE item_id=? ORDER BY revision DESC LIMIT 1',(matches[0],)).fetchone()
                conflict=bool(old_override and new_override and old_override[0]!=new_override[0])
                conn.execute('''INSERT INTO intelligence_item_context_overrides(item_id,kind,reason,actor,created_utc)
                    SELECT ?,kind,reason,actor,created_utc FROM intelligence_item_context_overrides
                    WHERE item_id=? ORDER BY revision''',(matches[0],old_id))
                if conflict:
                    conn.execute('INSERT INTO intelligence_item_context_overrides(item_id,kind,reason,actor,created_utc) VALUES(?,?,?,?,?)',
                        (matches[0],'unknown','Conflicting corrections after canonical merge; review required','system merge review',dt.datetime.now(dt.timezone.utc).isoformat()))
        conn.execute('DELETE FROM message_intelligence_item_topics WHERE item_id IN (SELECT item_id FROM message_intelligence_items WHERE parent_id=?)',(old_parent_id,))
        conn.execute('DELETE FROM message_intelligence_items WHERE parent_id=?',(old_parent_id,))
        conn.execute('DELETE FROM message_intelligence_parents WHERE parent_id=?',(old_parent_id,))
    refresh_context_overrides(conn,new_parent_id)


def backfill_intelligence_items(conn, *, batch_size=100, cancelled=None):
    """Resumable migration of retained previews; never reads source files or UI state.

    Call from a worker with no active write transaction. Full source reprojection
    later replaces preview items, which are explicitly incomplete/reviewable.
    """
    if conn.in_transaction:
        raise ValueError('Backfill preparation requires no active write transaction')
    from freqinout.core.message_intelligence_items import prepare_intelligence_items
    cursor=conn.execute('''SELECT p.message_id,p.body_preview,p.subject FROM message_projection p
        LEFT JOIN message_intelligence_parents i ON p.message_id=i.parent_id
        WHERE p.deleted=0 AND (i.parent_id IS NULL OR i.policy_version!=?)
        ORDER BY p.message_id LIMIT ?''',(ITEM_POLICY_VERSION,min(100,max(1,int(batch_size)))))
    rows=cursor.fetchall()
    prepared=[]
    for row in rows:
        if cancelled and cancelled():
            return {'processed':0,'complete':False,'cancelled':True}
        prepared.append(prepare_intelligence_items(row[0],row[1] or '',subject=row[2] or '',body_complete=False))
    with conn:
        for value in prepared:
            # A concurrent source update is detected by the retained preview revision.
            old=next(row for row in rows if row[0]==value.parent_id)
            current=conn.execute('SELECT body_preview,subject FROM message_projection WHERE message_id=? AND deleted=0',(value.parent_id,)).fetchone()
            if current and tuple(current)==tuple(old[1:]):
                persist_prepared_intelligence(conn,value)
    remaining=conn.execute('''SELECT COUNT(*) FROM message_projection p LEFT JOIN message_intelligence_parents i ON p.message_id=i.parent_id
        WHERE p.deleted=0 AND (i.parent_id IS NULL OR i.policy_version!=?)''',(ITEM_POLICY_VERSION,)).fetchone()[0]
    return {'processed':len(prepared),'complete':remaining==0,'cancelled':False}


def _prepared_object(data):
    from freqinout.core.message_intelligence_items import PreparedIntelligence, IntelligenceItem, TrafficContext
    return PreparedIntelligence(parent_id=data['parent_id'],parent_revision=data['parent_revision'],
        text=data['text'],items=tuple(IntelligenceItem(**{**i,'context':TrafficContext(**i['context'])}) for i in data['items']),
        is_bulletin=data['is_bulletin'],review_reason=data['review_reason'],parser_version=data['parser_version'],context=TrafficContext(**data['context']))


def apply_segmentation_override(conn,message):
    """Preparation-only lookup; parsing remains outside BEGIN IMMEDIATE."""
    prepared=message.intelligence.get('items_v1')
    if not isinstance(prepared,Mapping) or 'text' not in prepared:
        return message
    row=conn.execute('SELECT parent_revision,spans_json,actor,reason,revision FROM intelligence_segmentation_overrides WHERE parent_id=? ORDER BY revision DESC LIMIT 1',(message.message_id,)).fetchone()
    if not row:
        return message
    if row[0]==prepared['parent_revision']:
        from freqinout.core.message_intelligence_segmentation import manual_segmentation
        data=asdict(manual_segmentation(_prepared_object(prepared),json.loads(row[1]),actor=row[2],reason=row[3]))
        data['segmentation_revision']=row[4]
        data['body_complete']=True
        data['prepared_order_ns']=prepared.get('prepared_order_ns',0)
    else:
        data=dict(prepared)
        context={'kind':'unknown','conflicted':True,'reason':'source changed; review previous grouping','exercise_id':''}
        data.update(context=context,review_reason=context['reason'],segmentation_revision=row[4])
        data['items']=[{**i,'context':context} for i in prepared['items']]
    return replace(message,intelligence={**message.intelligence,'items_v1':data})


def save_intelligence_segmentation(conn,parent_id,expected_revision,spans,reason,actor):
    """Worker-owned reviewed grouping; callers prepare before a transaction."""
    from freqinout.core.message_intelligence_items import prepare_intelligence_items
    from freqinout.core.message_intelligence_segmentation import manual_segmentation
    row=conn.execute('SELECT source_text,parent_revision,body_complete FROM message_intelligence_parents WHERE parent_id=?',(parent_id,)).fetchone()
    if not row or row[1]!=expected_revision or not row[2]:
        raise ValueError('Source changed or is incomplete; reload before grouping')
    prepared=prepare_intelligence_items(parent_id,row[0],body_complete=True)
    manual=manual_segmentation(prepared,spans,actor=actor,reason=reason)
    return manual


def commit_intelligence_segmentation(conn,manual,spans,reason,actor):
    row=conn.execute('SELECT parent_revision FROM message_intelligence_parents WHERE parent_id=?',(manual.parent_id,)).fetchone()
    if not row or row[0]!=manual.parent_revision:
        raise ValueError('Source changed; reload before saving grouping')
    cursor=conn.execute('INSERT INTO intelligence_segmentation_overrides(parent_id,parent_revision,spans_json,reason,actor,created_utc) VALUES(?,?,?,?,?,?)',
        (manual.parent_id,manual.parent_revision,_json(spans),reason,actor,dt.datetime.now(dt.timezone.utc).isoformat()))
    data=asdict(manual)
    data.update(segmentation_revision=cursor.lastrowid,body_complete=True,prepared_order_ns=conn.execute('SELECT prepared_order_ns FROM message_intelligence_parents WHERE parent_id=?',(manual.parent_id,)).fetchone()[0])
    persist_prepared_intelligence(conn,data)
    metadata=json.loads(conn.execute('SELECT intelligence_json FROM message_projection WHERE message_id=?',(manual.parent_id,)).fetchone()[0] or '{}')
    from freqinout.core.message_traffic_policy import compact_intelligence_metadata
    metadata['items_v1']=data
    conn.execute('UPDATE message_projection SET intelligence_json=? WHERE message_id=?',(_json(compact_intelligence_metadata(metadata)),manual.parent_id))
    refresh_context_overrides(conn,manual.parent_id)


def intelligence_review_version(conn,parent_id):
    group=conn.execute('SELECT COALESCE(MAX(revision),0) FROM intelligence_segmentation_overrides WHERE parent_id=?',(parent_id,)).fetchone()[0]
    context=conn.execute('SELECT COALESCE(MAX(o.revision),0) FROM intelligence_item_context_overrides o JOIN message_intelligence_items i ON i.item_id=o.item_id WHERE i.parent_id=?',(parent_id,)).fetchone()[0]
    return f'{group}:{context}'


def read_intelligence_review(db_path, *, parent_id='', search='', filters=None, priority_policy=5, include_catalog=True, limit=200, cancelled=None):
    """Bounded worker read for live review, never a GUI-thread query."""
    from freqinout.core.intelligence_collection import MAX_REPORT_SOURCES
    from freqinout.core.traffic_summary import _cancel
    if type(limit) is not int or not 1 <= limit <= MAX_REPORT_SOURCES:
        raise ValueError(f'Choose a source limit between 1 and {MAX_REPORT_SOURCES:,}')
    _cancel(cancelled)
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        if cancelled:
            conn.set_progress_handler(lambda: int(bool(cancelled())), 2000)
        if parent_id:
            row=conn.execute("SELECT CAST(substr(CAST(source_text AS BLOB),1,1048576) AS BLOB),parent_revision,body_complete,length(CAST(source_text AS BLOB)) FROM message_intelligence_parents WHERE parent_id=?",(parent_id,)).fetchone()
            if not row:
                raise ValueError('Intelligence items are not indexed yet')
            return {'parent_id':parent_id,'text':bytes(row[0]).decode('utf-8',errors='replace'),'parent_revision':row[1],
                    'review_version':intelligence_review_version(conn,parent_id),
                    'body_complete':bool(row[2]) and row[3]<=1048576,
                    'items':query_intelligence_items(conn,parent_id=parent_id,include_excluded=True) if row[3]<=1048576 else (),
                    'review_reason':'Source exceeds review limit; open original message' if row[3]>1048576 else ''}
        from freqinout.core.intelligence_traffic_filters import normalize_filters, install_scope
        scope_filters = normalize_filters(filters)
        conn.execute('BEGIN')
        scope_clause, scope_args, filter_choices, choices_truncated = install_scope(conn, scope_filters, priority_policy=priority_policy, include_catalog=include_catalog)
        from freqinout.core.intelligence_receipts import receipt_free_scope
        scope_clause += ' AND ' + receipt_free_scope(conn, item_text="json_extract(i.data_json,'$.text')")
        from freqinout.core.intelligence_content_scope import text_source_scope
        scope_clause += ' AND ' + text_source_scope(conn, item_text="json_extract(i.data_json,'$.text')")
        # Search runs only on an explicit worker request, before the result cap.
        # Literal substring matching keeps %, _ and quotes out of SQL syntax.
        from freqinout.core.report_keywords import parse_keywords
        term=str(search or '').strip()
        mode=scope_filters.get('keyword_match','literal')
        terms=parse_keywords(term,mode,legacy_literal='keyword_match' not in scope_filters)
        conn.create_function('mi_casefold', 1, lambda value: str(value or '').casefold(), deterministic=True)
        from freqinout.core.intelligence_report_geography import reported_states
        conn.create_function('mi_reported_states', 1, lambda value: _json(reported_states(value)), deterministic=True)
        if scope_filters.get('report_mode'):
            from freqinout.core.intelligence_report_facets import reporting_facets
            from freqinout.core.message_projection_store import _inbox_content_expressions
            condition_source_expr, condition_native_expr = _inbox_content_expressions(conn)
            condition_source_expr = condition_source_expr.replace('message_projection.', 'p.')
            condition_native_expr = condition_native_expr.replace('message_projection.', 'p.')
            from functools import lru_cache
            @lru_cache(maxsize=16)
            def scoped_facets(text, meta, topics, family, parent, entities, native, message_type, source_text):
                from freqinout.core.message_projection_payload import report_condition_metadata
                metadata = report_condition_metadata(meta, entities, native, message_type, source_text)
                return _json(reporting_facets(text, metadata, _safe_json_list(topics), family, priority_policy=priority_policy,parent_text=parent))
            conn.create_function('mi_report_facets', 9, scoped_facets, deterministic=True)
        search_clause = ''
        search_args = ()
        if terms:
            haystack="""COALESCE(json_extract(i.data_json,'$.text'),'') || char(10) ||
                COALESCE(p.from_call,'') || char(10) || COALESCE(p.subject,'') || char(10) ||
                COALESCE(p.source_family,'') || char(10) ||
                COALESCE(json_extract(i.data_json,'$.state'),'') || char(10) ||
                COALESCE(json_extract(i.data_json,'$.grid'),'') || char(10) ||
                COALESCE(json_extract(i.data_json,'$.topics'),'') || char(10) ||
                COALESCE(o.kind,i.context_kind) || char(10) ||
                COALESCE(o.reason,json_extract(i.data_json,'$.context.reason'),'')"""
            joiner=' OR ' if mode=='any' else ' AND '
            search_clause=' AND ('+joiner.join('instr(mi_casefold('+haystack+'), ?) > 0' for _ in terms)+')'
            search_args=terms
        from freqinout.core.intelligence_report_text import readable_report_text
        conn.create_function('mi_excerpt', 1, lambda value: readable_report_text(str(value or ''))[:240], deterministic=True)
        # Structured facets are database scope, never post-page filtering.
        stamp = 'COALESCE(NULLIF(p.received_ts,0),p.event_ts,0)'
        facets, facet_args = [], []
        for key, comparison in (('start_ts', '>='), ('end_ts', '<')):
            if key in scope_filters:
                facets.append(stamp + comparison + '?'); facet_args.append(scope_filters[key])
        for key, column in (('source', 'source_family'), ('message_type', 'message_type')):
            if scope_filters.get(key):
                facets.append('p.' + column + '=?'); facet_args.append(scope_filters[key])
        if scope_filters.get('status'):
            statuses = message_status_values(scope_filters['status'])
            facets.append("UPPER(TRIM(COALESCE(p.status,''))) IN (" + ','.join('?' for _ in statuses) + ')')
            facet_args.extend(value.upper() for value in statuses)
        if 'message_statuses' in scope_filters:
            statuses = tuple(dict.fromkeys(v for value in scope_filters['message_statuses'] for v in message_status_values(value)))
            if statuses:
                facets.append("UPPER(TRIM(COALESCE(p.status,''))) IN (" + ','.join('?' for _ in statuses) + ')')
                facet_args.extend(value.upper() for value in statuses)
            else:
                facets.append('0')
        for key, column in (('sources', 'p.source_family'), ('topics', 't.topic')):
            if key in scope_filters:
                values = scope_filters[key]
                if key == 'sources' and scope_filters.get('report_mode'):
                    from freqinout.core.message_summary import normalize_message_source_family
                    selected = {normalize_message_source_family(value) for value in values}
                    values = tuple(value for value in filter_choices['sources'] if normalize_message_source_family(value) in selected)
                if not values:
                    facets.append('0')
                elif key == 'sources':
                    facets.append(column + ' IN (' + ','.join('?' for _ in values) + ')')
                    facet_args.extend(values)
                else:
                    facets.append('EXISTS(SELECT 1 FROM message_intelligence_item_topics t WHERE t.item_id=i.item_id AND t.topic IN (' + ','.join('?' for _ in values) + '))')
                    facet_args.extend(values)
        if scope_filters.get('topic'):
            facets.append('EXISTS(SELECT 1 FROM message_intelligence_item_topics t WHERE t.item_id=i.item_id AND t.topic=?)')
            facet_args.append(scope_filters['topic'])
        if scope_filters.get('report_mode'):
            from freqinout.core.impact_report_categories import query_topics
            from freqinout.core.regional_intelligence import FEMA_REGIONS
            facet_expr = "mi_report_facets(json_extract(i.data_json,'$.text'),p.intelligence_json,json_extract(i.data_json,'$.topics'),p.source_family,(SELECT CASE WHEN ip.is_bulletin THEN source_text END FROM message_intelligence_parents ip WHERE ip.parent_id=i.parent_id),p.entities_json,"+condition_native_expr+",p.message_type,"+condition_source_expr+")"
            if priority_policy >= 4:
                facets.append("NOT COALESCE(json_extract("+facet_expr+",'$.source_blocked'),0)")
            if 'report_categories' in scope_filters:
                categories = scope_filters['report_categories']; topics = query_topics(categories)
                if topics:
                    facets.append("((NOT json_extract("+facet_expr+",'$.quoted') AND EXISTS(SELECT 1 FROM message_intelligence_item_topics t WHERE t.item_id=i.item_id AND t.topic IN (" + ','.join('?' for _ in topics) + "))) OR EXISTS(SELECT 1 FROM json_each(json_extract("+facet_expr+",'$.categories')) WHERE value IN (" + ','.join('?' for _ in categories) + ')))')
                    facet_args.extend(topics); facet_args.extend(categories)
                else: facets.append('0')
            selected_states = set(scope_filters.get('reported_states', ())) if 'reported_states' in scope_filters else None
            regions = (scope_filters['reported_regions'] if 'reported_regions' in scope_filters else
                       (scope_filters['reported_region'],) if scope_filters.get('reported_region') else None)
            if regions is not None:
                region_states = set().union(*(FEMA_REGIONS[region] for region in regions))
                selected_states = region_states if selected_states is None else selected_states & region_states
            if selected_states is not None:
                states = tuple(sorted(selected_states))
                if not states: facets.append('0')
                else:
                    slots=','.join('?' for _ in states)
                    facets.append("((NOT json_extract("+facet_expr+",'$.quoted') AND UPPER(COALESCE(json_extract(i.data_json,'$.state'),'')) IN ("+slots+")) OR EXISTS(SELECT 1 FROM json_each(json_extract("+facet_expr+",'$.states')) WHERE value IN ("+slots+")))")
                    facet_args.extend(states); facet_args.extend(states)
            if scope_filters['report_priority'] != 'all':
                facets.append("json_extract("+facet_expr+",'$.priority')=?")
                facet_args.append(scope_filters['report_priority'])
            statuses = (scope_filters['report_statuses'] if 'report_statuses' in scope_filters else
                        (scope_filters['report_status'],) if scope_filters['report_status'] != 'all' else None)
            if statuses is not None:
                if not statuses:
                    facets.append('0')
                else:
                    slots = ','.join('?' for _ in statuses)
                    facets.append("json_extract("+facet_expr+",'$.status') IN ("+slots+")")
                    facet_args.extend(statuses)
        if scope_filters.get('area') == '__UNREPORTED__':
            facets.append("(COALESCE(json_extract(i.data_json,'$.state'),'')='' AND COALESCE(json_extract(i.data_json,'$.grid'),'')='' AND json_array_length(mi_reported_states(json_extract(i.data_json,'$.text')))=0)")
        elif scope_filters.get('area'):
            # Compatibility fallback for retained pre-facet items. Reported
            # prose geography remains separate from roster/operator geography.
            from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
            area = scope_filters['area']
            if area in STATE_TO_FEMA_REGION:
                facets.append("(UPPER(COALESCE(json_extract(i.data_json,'$.state'),''))=? OR EXISTS(SELECT 1 FROM json_each(mi_reported_states(json_extract(i.data_json,'$.text'))) WHERE value=?))")
                facet_args.extend((area, area))
            else:
                # The previous area control used a retained grid only when
                # neither a structured state nor prose state was available.
                facets.append("(COALESCE(json_extract(i.data_json,'$.state'),'')='' AND UPPER(COALESCE(json_extract(i.data_json,'$.grid'),''))=? AND json_array_length(mi_reported_states(json_extract(i.data_json,'$.text')))=0)")
                facet_args.append(area)
        traffic_type = scope_filters.get('traffic_type')
        effective_kind = 'COALESCE(o.kind,i.context_kind)'
        conflict = "CASE WHEN o.kind IS NOT NULL THEN o.kind='unknown' ELSE i.context_conflicted END"
        if scope_filters.get('report_mode'):
            kinds = "'real','unknown','exercise','test'" if scope_filters['include_exercises'] else "'real','unknown'"
            facets.append('(' + effective_kind + ' IN (' + kinds + ') AND NOT (' + conflict + ") AND COALESCE(json_extract(i.data_json,'$.body_complete'),1)=1 AND EXISTS(SELECT 1 FROM message_intelligence_parents parent WHERE parent.parent_id=i.parent_id AND parent.body_complete=1))")
            facets.append("NOT json_extract("+facet_expr+",'$.simulation_conflicted')")
            facets.append('(' + effective_kind + "='unknown' OR json_extract("+facet_expr+",'$.simulation')='' OR " + effective_kind + "=json_extract("+facet_expr+",'$.simulation'))")
            if not scope_filters['include_exercises']:
                facets.append("json_extract("+facet_expr+",'$.simulation')=''")
        elif traffic_type == 'Needs review':
            facets.append('(' + effective_kind + " NOT IN ('real','unknown','exercise','test') OR (" + effective_kind + "='unknown' AND " + conflict + '))')
        elif traffic_type:
            if traffic_type == 'Normal':
                facets.append('(' + effective_kind + "='real' OR (" + effective_kind + "='unknown' AND NOT (" + conflict + ')))')
            else:
                facets.append(effective_kind + '=?')
                facet_args.append({'Exercise': 'exercise', 'Test': 'test'}[traffic_type])
        if facets:
            scope_clause += ' AND ' + ' AND '.join(facets)
            scope_args += tuple(facet_args)
        # Full source/item bodies stay behind selected-parent disclosure.
        report_columns = "," + facet_expr + " AS reporting_facets" if scope_filters.get('report_mode') else ''
        rows=conn.execute('''SELECT i.item_id,i.parent_id,i.parent_revision,p.from_call,p.subject,p.source_family,p.group_name,
            COALESCE(NULLIF(p.received_ts,0),p.event_ts,0) received_ts,
            json_extract(i.data_json,'$.ordinal') ordinal,mi_excerpt(json_extract(i.data_json,'$.text')) text,
            json_extract(i.data_json,'$.topics') topics,
            COALESCE(json_extract(i.data_json,'$.state'),'') state,
            mi_reported_states(json_extract(i.data_json,'$.text')) reported_states,
            COALESCE(json_extract(i.data_json,'$.grid'),'') grid,
            COALESCE(o.kind,i.context_kind) context_kind,
            COALESCE(o.reason,json_extract(i.data_json,'$.context.reason'),'') context_reason,
            CASE WHEN o.kind IS NOT NULL THEN o.kind='unknown' ELSE i.context_conflicted END conflicted''' + report_columns + '''
            FROM message_intelligence_items i JOIN message_projection p ON p.message_id=i.parent_id
            LEFT JOIN intelligence_item_context_overrides o ON o.revision=(SELECT MAX(revision) FROM intelligence_item_context_overrides WHERE item_id=i.item_id)
            WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1
            ''' + search_clause + scope_clause + ' ORDER BY COALESCE(NULLIF(p.received_ts,0),p.event_ts,0) DESC,p.message_id DESC,i.ordinal LIMIT ?', search_args + scope_args + (limit + 1,)).fetchall()
        full=conn.execute('SELECT COUNT(*) FROM message_intelligence_parents WHERE body_complete=1').fetchone()[0]
        partial=conn.execute('SELECT COUNT(*) FROM message_intelligence_parents WHERE body_complete=0').fetchone()[0]
        visible, indexed_visible, report_visible, report_indexed = conn.execute('''SELECT COUNT(*),COUNT(i.parent_id),
            COALESCE(SUM(CASE WHEN COALESCE(json_type(CASE WHEN json_valid(p.entities_json) THEN p.entities_json ELSE '{}' END,'$.report_text_eligible'),'')!='false' THEN 1 ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN COALESCE(json_type(CASE WHEN json_valid(p.entities_json) THEN p.entities_json ELSE '{}' END,'$.report_text_eligible'),'')!='false' AND i.parent_id IS NOT NULL THEN 1 ELSE 0 END),0)
            FROM message_projection p LEFT JOIN message_intelligence_parents i ON i.parent_id=p.message_id
            WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1''').fetchone()
        has_observations=conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_projection'").fetchone()
        state=conn.execute('SELECT complete FROM intelligence_observation_source_cursor WHERE singleton=1').fetchone() if has_observations else None
        unavailable = 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_index_repair_results'").fetchone():
            unavailable = conn.execute('''SELECT count(*) FROM intelligence_index_repair_results r
                JOIN message_projection p ON p.message_id=r.parent_id
                LEFT JOIN message_intelligence_parents i ON i.parent_id=p.message_id
                WHERE r.state='unavailable' AND r.source_hash=p.content_hash
                AND p.deleted=0 AND p.archived=0 AND p.inbox_visible=1
                AND COALESCE(json_type(CASE WHEN json_valid(p.entities_json) THEN p.entities_json ELSE '{}' END,'$.report_text_eligible'),'')!='false'
                AND (i.parent_id IS NULL OR i.body_complete=0)''').fetchone()[0]
        review_rows = []
        for row in rows[:limit]:
            item = dict(row)
            if 'reporting_facets' in item:
                item['reporting_facets'] = json.loads(item['reporting_facets'])
            areas = list(json.loads(item['reported_states']))
            if item['state'] and item['state'] not in areas:
                areas.append(item['state'])
            item['reported_states'] = tuple(areas)
            review_rows.append(item)
        return {'rows':tuple(review_rows),'search':term,'filters':scope_filters,'filter_choices':filter_choices,'filter_choices_truncated':choices_truncated,'has_more':len(rows)>limit,'coverage':{'visible_parents':visible,'indexed_visible_parents':indexed_visible,'visible_report_parents':report_visible,'indexed_visible_report_parents':report_indexed,'full_parents':full,'partial_parents':partial,'unavailable_originals':unavailable,'observation_history_pending':bool(state and not state[0])}}
    except sqlite3.OperationalError:
        _cancel(cancelled)
        raise
    finally:
        conn.close()
