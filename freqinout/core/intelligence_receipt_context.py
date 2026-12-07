"""Verified receipt aliases and bounded observation context convergence.

This module does not parse traffic or infer message identity from similar text.
Callers own transactions, schema initialization, and cursor continuation.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping


def ensure_receipt_context_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_context_reconcile_queue(parent_id TEXT PRIMARY KEY,after_id TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_native_link_repair (repair_key TEXT PRIMARY KEY,last_id TEXT NOT NULL DEFAULT '',complete INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT OR IGNORE INTO intelligence_native_link_repair(repair_key) VALUES('whole-native-v1')")
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_receipt_links (source_ref TEXT PRIMARY KEY, parent_id TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_receipt_parent ON intelligence_receipt_links(parent_id,source_ref)")
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_observation_links (observation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, item_id TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_observation_parent ON intelligence_observation_links(parent_id,observation_id)")
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_observation_source_cursor(singleton INTEGER PRIMARY KEY CHECK(singleton=1),last_id TEXT NOT NULL DEFAULT '',complete INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT OR IGNORE INTO intelligence_observation_source_cursor(singleton) VALUES(1)")
    conn.execute("CREATE TABLE IF NOT EXISTS intelligence_observation_sources (observation_id TEXT PRIMARY KEY, source_ref TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_observation_source ON intelligence_observation_sources(source_ref,observation_id)")


def _field(value, name, default=''):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def register_receipt_context(conn, ref):
    """Register aliases justified by this exact retained external reference.

    Conflicting aliases are marked ambiguous (empty parent); a proven relink
    must update/clear existing aliases before registering the new owner.
    """
    parent = str(_field(ref, 'message_id') or '')
    kind = str(_field(ref, 'external_kind') or '')
    metadata = _field(ref, 'metadata', {})
    metadata = metadata if isinstance(metadata, Mapping) else {}
    table = str(metadata.get('source_table') or '')
    row_id = str(metadata.get('row_id') or '')
    aliases = []
    if (kind, table) in {('spotter_message', 'spotter_traffic'), ('commstat_artifact', 'commstat_artifacts'), ('sitrep_event', 'sitrep_events')} and row_id:
        aliases.append(table + ':' + row_id)
    if kind=='varac_message' and table=='varac_messages' and row_id and metadata.get('source_key') and metadata.get('source'):
        aliases.append(f"varac_messages:{metadata['source_key']}:{str(metadata['source']).lower()}:{row_id}")
    path = str(_field(ref, 'external_path') or '')
    if kind.endswith('_file') and path:
        aliases.append('file:' + path)
    if not parent:
        raise ValueError('A receipt requires a canonical parent')
    for alias in aliases:
        conn.execute("""INSERT INTO intelligence_receipt_links(source_ref,parent_id) VALUES(?,?)
            ON CONFLICT(source_ref) DO UPDATE SET parent_id=CASE
            WHEN intelligence_receipt_links.parent_id=excluded.parent_id THEN excluded.parent_id ELSE '' END""", (alias, parent))
    queue_context_reconciliation(conn,parent)
    return tuple(aliases)


def _value(item, name, default=''):
    return item.get(name, default) if isinstance(item, Mapping) else getattr(item, name, default)


def _whole_native_receipt_matches(conn, base, index, data, observation):
    """Prove a whole native row and current canonical representation, never similarity.

    Old ordinary observations retained a revision/span but only a display summary.
    Those hashes still prove their input. Raw and decoded Spotter text are two
    explicit representations of the exact same retained row, not inferred aliases.
    """
    if observation is None or index[1] or not data.get('body_complete'):
        return False
    provenance = _field(observation, 'provenance', {})
    if not isinstance(provenance, Mapping) or provenance.get('body_complete') is False:
        return False
    if str(_field(observation, 'source_ref')) != base:
        return False  # A native bulletin child cannot stand for a whole receipt.
    family = str(_field(observation, 'source_family')).lower()
    table, sep, row_id = base.partition(':')
    if not sep or not row_id.isdecimal() or str(int(row_id)) != row_id:
        return False
    try:
        if family == 'commstat' and table == 'commstat_artifacts':
            row = conn.execute('SELECT body_text,remarks_text,title FROM commstat_artifacts WHERE id=?', (int(row_id),)).fetchone()
            canonical = next((str(value).strip() for value in row if value and str(value).strip()), '') if row else ''
            # analyze_commstat_fields._first_nonempty renders whitespace this way.
            native = re.sub(r'\s+', ' ', canonical)
        elif family == 'spotter' and table == 'spotter_traffic':
            row = conn.execute('SELECT raw_text,decoded_text FROM spotter_traffic WHERE id=?', (int(row_id),)).fetchone()
            native = str(row[0] or '').strip() if row else ''
            canonical = str(row[1] or '').strip() or native if row else ''
        else:
            return False
    except sqlite3.OperationalError:
        return False  # Older/partial native schemas cannot prove this bridge.
    if (not native or len(native.encode('utf-8')) > 1048576 or canonical != index[2]
            or hashlib.sha256(canonical.encode('utf-8')).hexdigest() != index[3]):
        return False
    return (provenance.get('item_start') == 0
            and provenance.get('item_end') == len(native)
            and provenance.get('parent_revision') == hashlib.sha256(native.encode('utf-8')).hexdigest()
            and data.get('parent_revision') == index[3]
            and data.get('start') == 0 and data.get('end') == len(canonical))


def queue_native_link_repair_batch(conn, *, batch_size=200):
    """One durable indexed ID window; enqueue failed native links, not raw reindexing."""
    state = conn.execute("SELECT last_id,complete FROM intelligence_native_link_repair WHERE repair_key='whole-native-v1'").fetchone()
    if not state or state[1]:
        return {'scanned': 0, 'remaining': 0}
    size = min(200, max(1, int(batch_size)))
    rows = conn.execute("""SELECT l.observation_id,l.parent_id,l.item_id,o.source_family
        FROM intelligence_observation_links l LEFT JOIN observation_projection o USING(observation_id)
        WHERE l.observation_id>? ORDER BY l.observation_id LIMIT ?""", (state[0], size)).fetchall()
    for _, parent, item, family in rows:
        if parent and not item and str(family).lower() in ('commstat', 'spotter'):
            # Existing queue progress must not be reset by another failed child.
            conn.execute("INSERT OR IGNORE INTO intelligence_context_reconcile_queue(parent_id,after_id) VALUES(?,'')", (parent,))
    complete = len(rows) < size
    conn.execute("UPDATE intelligence_native_link_repair SET last_id=?,complete=? WHERE repair_key='whole-native-v1'", (rows[-1][0] if rows else state[0], int(complete)))
    return {'scanned': len(rows), 'remaining': int(not complete)}


def resolve_item_context(conn, source_ref, item, *, native_observation=None):
    """Return effective canonical context, None for an unlinked native receipt."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_receipt_links'").fetchone():
        return None
    base = str(source_ref or '').split('#item:', 1)[0]
    row = conn.execute('SELECT parent_id FROM intelligence_receipt_links WHERE source_ref=?', (base,)).fetchone()
    if row is not None:
        parent = str(row[0] or '')
        if not parent:
            return {'parent_id': '', 'item_id': '', 'context': {'kind': 'unknown', 'conflicted': True, 'reason': 'ambiguous receipt link', 'exercise_id': ''}}
    else:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_projection'").fetchone() or not conn.execute('SELECT 1 FROM message_projection WHERE message_id=?', (base,)).fetchone():
            return None
        parent = base
    hidden=conn.execute('SELECT deleted,archived,inbox_visible FROM message_projection WHERE message_id=?',(parent,)).fetchone()
    if not hidden or hidden[0] or hidden[1] or not hidden[2]:
        return {'parent_id':parent,'item_id':'','context':{'kind':'unknown','conflicted':True,'reason':'canonical parent hidden','exercise_id':''}}
    unknown = {'parent_id': parent, 'item_id': '', 'context': {'kind': 'unknown', 'conflicted': True, 'reason': 'canonical item unavailable or ambiguous', 'exercise_id': ''}}
    # Avoid a partially indexed parent or incomplete body becoming an authority.
    index = conn.execute('SELECT body_complete,is_bulletin,source_text,parent_revision FROM message_intelligence_parents WHERE parent_id=?', (parent,)).fetchone()
    if not index or not index[0]:
        return unknown
    text = str(_value(item, 'text') or '')
    if not text:
        return unknown
    rows = conn.execute('SELECT item_id,data_json FROM message_intelligence_items WHERE parent_id=?', (parent,)).fetchall()
    parsed = []
    for item_id, raw in rows:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return unknown
        if not isinstance(data, dict) or not data.get('body_complete') or data.get('parent_revision') != index[3]:
            return unknown
        parsed.append((item_id, data))
    provenance = _field(native_observation, 'provenance', {})
    if isinstance(provenance, Mapping) and provenance.get('body_complete') is False:
        return unknown
    matches = [(item_id, data) for item_id, data in parsed if data.get('text') == text]
    if not matches and row is not None and len(parsed) == 1 and _whole_native_receipt_matches(conn, base, index, parsed[0][1], native_observation):
        matches = parsed
    if len(matches) > 1:
        heading = str(_value(item, 'heading') or '')
        matches = [(item_id, data) for item_id, data in matches if heading and data.get('heading') == heading]
    if len(matches) != 1:
        return unknown
    item_id, data = matches[0]
    context = dict(data.get('context') or {})
    override = conn.execute('SELECT kind,reason FROM intelligence_item_context_overrides WHERE item_id=? ORDER BY revision DESC LIMIT 1', (item_id,)).fetchone()
    if override:
        context.update(kind=override[0], reason=override[1], conflicted=override[0] == 'unknown')
    return {'parent_id': parent, 'item_id': item_id, 'context': context}


def reconcile_linked_observations(conn, parent_id, *, after_id='', batch_size=200):
    """Reconcile one indexed source per batch; pass the opaque cursor to resume."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_projection'").fetchone():
        return {'processed':0,'remaining':0,'next_cursor':''}
    size = min(200, max(1, int(batch_size)))
    if after_id:
        try:
            cursor_data = json.loads(after_id)
            source, last_id, phase = cursor_data['source'], cursor_data['id'], cursor_data['phase']
            if not all(isinstance(value, str) for value in (source,last_id,phase)) or phase not in ('parent','alias'):
                raise ValueError
            if phase == 'parent' and source != parent_id:
                raise ValueError
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError('Invalid reconciliation cursor') from exc
    else:
        source, last_id, phase = parent_id, '', 'parent'
    # A relink or ambiguity can invalidate an in-flight alias cursor. Do not
    # process the new owner's observations under the old parent's queue item.
    owned = phase == 'parent' or bool(conn.execute('SELECT 1 FROM intelligence_receipt_links WHERE parent_id=? AND source_ref=?',(parent_id,source)).fetchone())
    rows = conn.execute("""SELECT o.observation_id,o.source_ref,o.provenance_json,o.summary,o.source_family
        FROM intelligence_observation_sources s JOIN observation_projection o ON o.observation_id=s.observation_id
        WHERE s.source_ref=? AND s.observation_id>? ORDER BY s.observation_id LIMIT ?""", (source,last_id,size+1)).fetchall() if owned else []
    selected = rows[:size]
    from freqinout.core.ops_focus import index_observation_for_ops_focus, remove_observation_from_ops_focus
    from freqinout.core.message_intelligence_items import TrafficContext, intelligence_eligible
    ops_ready = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('ops_focus_entities','ops_focus_message_entities','ops_focus_backfill_state')").fetchone()[0] == 3
    for observation_id, ref, raw, summary, family in selected:
        try:
            provenance = json.loads(raw or '{}')
            if not isinstance(provenance, dict):
                provenance = {}
        except (TypeError, ValueError):
            provenance = {}
        receipt_source = provenance.get('parent_source_ref') or ref
        if receipt_source != source:
            continue  # Cursor ownership comes from the indexed source, not untrusted JSON.
        resolved = resolve_item_context(conn, receipt_source, {'text': provenance.get('item_text') or summary, 'heading': provenance.get('item_heading', '')},
            native_observation={'source_ref': ref, 'source_family': family, 'provenance': provenance})
        if resolved is None:
            continue
        provenance.setdefault('source_context_before_canonical', provenance.get('traffic_context', {'kind': 'unknown'}))
        provenance['traffic_context'] = resolved['context']
        provenance['canonical_parent_id'] = resolved['parent_id']
        provenance['canonical_item_id'] = resolved['item_id']
        context = TrafficContext(**resolved['context'])
        conn.execute('UPDATE observation_projection SET provenance_json=?,exercise_flag=? WHERE observation_id=?', (json.dumps(provenance, ensure_ascii=False, sort_keys=True), int(context.kind == 'exercise' and not context.conflicted), observation_id))
        conn.execute('INSERT OR REPLACE INTO intelligence_observation_links VALUES(?,?,?)', (observation_id, resolved['parent_id'], resolved['item_id']))
        if ops_ready:
            remove_observation_from_ops_focus(conn, observation_id)
        if ops_ready and intelligence_eligible(context):
            cursor = conn.execute('SELECT * FROM observation_projection WHERE observation_id=?', (observation_id,))
            row = cursor.fetchone()
            if row:
                record = dict(row) if isinstance(row, Mapping) or hasattr(row, 'keys') else dict(zip((col[0] for col in cursor.description), row))
                index_observation_for_ops_focus(conn, record)
    if len(rows) > size:
        next_cursor = json.dumps({'phase':phase,'source':source,'id':selected[-1][0]}, separators=(',',':'))
    else:
        after_source = source if phase == 'alias' else ''
        next_alias = conn.execute('SELECT source_ref FROM intelligence_receipt_links WHERE parent_id=? AND source_ref>? AND source_ref!=? ORDER BY source_ref LIMIT 1', (parent_id,after_source,parent_id)).fetchone()
        next_cursor = json.dumps({'phase':'alias','source':next_alias[0],'id':''}, separators=(',',':')) if next_alias else ''
    return {'processed':len(selected),'remaining':int(bool(next_cursor)),'next_cursor':next_cursor}


def queue_context_reconciliation(conn,parent_id):
    if parent_id:
        conn.execute("INSERT INTO intelligence_context_reconcile_queue(parent_id,after_id) VALUES(?,'') ON CONFLICT(parent_id) DO UPDATE SET after_id=''",(parent_id,))


def observation_visibility_predicate(conn, alias='o', *, traffic_mode='normal'):
    """Pre-LIMIT canonical visibility and effective override checks, no parsing."""
    tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'message_projection','intelligence_receipt_links','intelligence_observation_links'} <= tables:
        return '1'
    safe=f"CASE WHEN json_valid({alias}.provenance_json) THEN {alias}.provenance_json ELSE '{{}}' END"
    raw=f"CASE WHEN instr({alias}.source_ref,'#item:')>0 THEN substr({alias}.source_ref,1,instr({alias}.source_ref,'#item:')-1) ELSE {alias}.source_ref END"
    base=f"COALESCE(json_extract({safe},'$.parent_source_ref'),{raw})"
    parent=f"COALESCE((SELECT parent_id FROM intelligence_receipt_links WHERE source_ref={base}),(SELECT message_id FROM message_projection WHERE message_id={base}))"
    visibility=f"({parent} IS NULL OR EXISTS(SELECT 1 FROM message_projection cp WHERE cp.message_id={parent} AND cp.deleted=0 AND cp.archived=0 AND cp.inbox_visible=1))"
    if traffic_mode == 'all':
        return visibility
    kind="COALESCE((SELECT kind FROM intelligence_item_context_overrides WHERE item_id=cl.item_id ORDER BY revision DESC LIMIT 1),json_extract(ci.data_json,'$.context.kind'))"
    conflict="CASE WHEN EXISTS(SELECT 1 FROM intelligence_item_context_overrides WHERE item_id=cl.item_id) THEN COALESCE((SELECT kind='unknown' FROM intelligence_item_context_overrides WHERE item_id=cl.item_id ORDER BY revision DESC LIMIT 1),0) ELSE COALESCE(json_extract(ci.data_json,'$.context.conflicted'),0) END"
    eligible=f"{kind}='exercise'" if traffic_mode=='exercise' else f"{kind} IN ('real','unknown')"
    eligible += " AND COALESCE(json_extract(ci.data_json,'$.body_complete'),0)=1"
    supported=f"EXISTS(SELECT 1 FROM intelligence_observation_links cl JOIN message_intelligence_items ci ON ci.item_id=cl.item_id AND ci.parent_id={parent} WHERE cl.observation_id={alias}.observation_id AND {eligible} AND {conflict}=0)"
    return f"({visibility} AND ({parent} IS NULL OR {supported}))"
