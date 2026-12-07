"""Bounded derived-index recovery. Preparation is read-only and off the UI thread."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib,json,sqlite3,time,stat,math
from pathlib import Path
from freqinout.core.sqlite_utils import connect_sqlite_readonly

MAX_BYTES=1024*1024
REPAIR_VERSION=1


def ensure_index_repair_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_index_repair_results(
        parent_id TEXT PRIMARY KEY,source_hash TEXT NOT NULL,version INTEGER NOT NULL,
        state TEXT NOT NULL,reason TEXT NOT NULL,retry_after REAL NOT NULL)''')


def _json(value):
    try:result=json.loads(value or '{}')
    except (TypeError,ValueError):return {}
    return result if isinstance(result,dict) else {}


def _token(row):
    return hashlib.sha256(json.dumps([row[k] for k in ('content_hash','intelligence_json','entities_json','subject','deleted','archived','inbox_visible')],ensure_ascii=True).encode()).hexdigest()


def _parent_token(conn,identity):
    row=conn.execute('SELECT parent_revision,body_complete,prepared_order_ns FROM message_intelligence_parents WHERE parent_id=?',(identity,)).fetchone()
    return tuple(row) if row else None


@dataclass(frozen=True)
class IndexRepair:
    parent_id:str
    source_hash:str
    source_token:str
    parent_token:tuple|None
    refs_token:tuple
    prepared:dict|None
    state:str
    reason:str


def _refs(conn,identity):
    return tuple(tuple(r) for r in conn.execute('''SELECT source_id,external_kind,external_key,external_path,external_mtime,external_size,external_hash
        FROM message_external_refs WHERE message_id=? AND external_kind IN ('flmsg_file','flamp_file','bbs_file','varac_file')
        ORDER BY source_id,external_kind,external_key LIMIT 50''',(identity,)))


def _file_text(refs):
    from freqinout.core.intelligence_content import classify_bytes
    from freqinout.core.flamp_relay_decode import decode_flamp_relay,looks_like_flamp_relay
    reason='The original full message is not retained; its recorded file is unavailable.'
    for ref in refs:
        try:
            path=Path(ref[3]);stamp=float(ref[4]);size=int(ref[5]);digest=str(ref[6] or '')
            if not math.isfinite(stamp) or size<0:raise ValueError('Invalid recorded file identity')
        except (TypeError,ValueError,OverflowError):
            reason='Recorded file reference is incomplete; the original must be located.';continue
        if path.suffix.lower() not in ('.b2s','.k2s','.txt','.xml','.html','.htm','.sig','.asc','.rtf','.ff','.json','.gpg'):
            reason='Attachment or unsupported file; inspect the original.';continue
        try:
            before=path.stat()
            if not stat.S_ISREG(before.st_mode):
                reason='Recorded source is not a regular file.';continue
            if size!=before.st_size or abs(stamp-before.st_mtime)>.000001:
                reason='The recorded file version has changed; the current file must be ingested separately.';continue
            if size>MAX_BYTES:
                reason='Original file exceeds the bounded text review limit.';continue
            with path.open('rb') as stream:raw=stream.read(MAX_BYTES+1)
            after=path.stat()
            if (before.st_size,before.st_mtime_ns,before.st_ino)!=(after.st_size,after.st_mtime_ns,after.st_ino) or len(raw)!=size:
                reason='Original file changed during recovery.';continue
            if digest:
                if len(digest)!=64 or hashlib.sha256(raw).hexdigest()!=digest:
                    reason='Original file digest does not match its retained receipt.';continue
            if looks_like_flamp_relay(raw):
                relay=decode_flamp_relay(raw)
                if relay.payload is None:
                    reason='Incomplete relay payload requires the original transfer.';continue
                raw=relay.payload
                filename=path.name
            else:filename=path.name
            content=classify_bytes(raw,filename=filename,complete=True)
            if content['text_eligible']:return content['text'],'file',''
            reason=content['reason']
        except OSError:continue
    return '', 'unavailable',reason


def prepare_index_repairs(db_path,limit=25,cancelled=None):
    """Prefer trusted retained full text, then exact-version recorded file bytes."""
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_index_repair_results'").fetchone():return ()
        rows=conn.execute('''SELECT p.* FROM message_projection p
            LEFT JOIN message_intelligence_parents i ON i.parent_id=p.message_id
            LEFT JOIN intelligence_index_repair_results r ON r.parent_id=p.message_id
            WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1
              AND p.source_family IN ('flmsg','flamp','bbs','varac')
              AND (i.parent_id IS NULL OR i.body_complete=0 OR NOT EXISTS(SELECT 1 FROM message_intelligence_items x WHERE x.parent_id=p.message_id) OR (i.is_bulletin=1 AND json_array_length(json_extract(CASE WHEN json_valid(p.intelligence_json) THEN p.intelligence_json ELSE '{}' END,'$.items_v1.items')) IS NOT NULL AND (SELECT count(*) FROM message_intelligence_items x WHERE x.parent_id=p.message_id)!=json_array_length(json_extract(CASE WHEN json_valid(p.intelligence_json) THEN p.intelligence_json ELSE '{}' END,'$.items_v1.items'))))
              AND (r.parent_id IS NULL OR r.source_hash!=p.content_hash OR r.version!=? OR r.retry_after<=?)
            ORDER BY p.source_family,COALESCE(NULLIF(p.received_ts,0),p.event_ts,0) DESC,p.event_ts DESC,p.message_id DESC LIMIT ?''',(REPAIR_VERSION,time.time(),min(25,max(1,int(limit))))).fetchall()
        result=[]
        for row in rows:
            if cancelled and cancelled():return ()
            identity=row['message_id'];parent_token=_parent_token(conn,identity);refs=_refs(conn,identity)
            meta=_json(row['intelligence_json']);retained=meta.get('items_v1') or {}
            raw='';source='';reason=''
            # These proofs explicitly retain the complete raw source. Previews
            # and summaries are deliberately never a recovery source.
            if parent_token and parent_token[1]:
                candidate=conn.execute('SELECT source_text FROM message_intelligence_parents WHERE parent_id=?',(identity,)).fetchone()[0]
                if hashlib.sha256(candidate.encode('utf-8')).hexdigest()==parent_token[0]:raw=candidate;source='retained'
            elif isinstance(retained,dict) and retained.get('body_complete') is True and retained.get('parent_id')==identity and isinstance(retained.get('text'),str):
                from freqinout.core.message_intelligence_items import prepare_intelligence_items
                candidate=retained['text']
                check=prepare_intelligence_items(identity,candidate,subject=row['subject'] or '',body_complete=True)
                if check.parent_revision==retained.get('parent_revision'):raw=candidate;source='retained'
            if raw:
                from freqinout.core.intelligence_content import classify_retained_text
                content=classify_retained_text(raw,filename=_json(row['entities_json']).get('path',''),declared_kind=_json(row['entities_json']).get('content_kind',''))
                if not content['text_eligible']:raw='';reason=content['reason']
            entities=_json(row['entities_json'])
            if entities.get('report_text_eligible') is False:
                raw='';reason='Source is explicitly classified as unsupported report text.'
            elif not raw:raw,source,reason=_file_text(refs)
            prepared=None
            if raw:
                from freqinout.core.message_projection_store import MessageProjectionRecord
                from freqinout.core.message_intelligence_item_store import attach_message_intelligence,apply_segmentation_override
                message=MessageProjectionRecord(identity,row['canonical_key'],row['content_hash'],row['primary_source_id'],row['source_family'],subject=row['subject'] or '',intelligence=meta,entities=entities)
                message=apply_segmentation_override(conn,attach_message_intelligence(message,raw,body_complete=True))
                prepared=message.intelligence['items_v1']
            result.append(IndexRepair(identity,row['content_hash'],_token(row),parent_token,refs,prepared,'recovered' if prepared else 'unavailable',reason))
        return tuple(result)
    finally:conn.close()


def commit_index_repairs(conn,repairs,*,cancelled=None):
    """Schema-free writer DML; caller owns the atomic transaction."""
    from freqinout.core.message_intelligence_item_store import persist_prepared_intelligence,refresh_context_overrides
    repaired=examined=0
    for repair in tuple(repairs)[:25]:
        if cancelled and cancelled():break
        row=conn.execute('SELECT * FROM message_projection WHERE message_id=?',(repair.parent_id,)).fetchone()
        if not row or _token(row)!=repair.source_token or _parent_token(conn,repair.parent_id)!=repair.parent_token or _refs(conn,repair.parent_id)!=repair.refs_token:continue
        if repair.prepared:
            persist_prepared_intelligence(conn,repair.prepared)
            from freqinout.core.message_traffic_policy import compact_intelligence_metadata
            metadata=_json(row['intelligence_json']);metadata['items_v1']=repair.prepared
            metadata=compact_intelligence_metadata(metadata)
            conn.execute('UPDATE message_projection SET intelligence_json=? WHERE message_id=?',(json.dumps(metadata,ensure_ascii=True),repair.parent_id))
            refresh_context_overrides(conn,repair.parent_id);repaired+=1
        conn.execute('''INSERT INTO intelligence_index_repair_results VALUES(?,?,?,?,?,?)
            ON CONFLICT(parent_id) DO UPDATE SET source_hash=excluded.source_hash,version=excluded.version,state=excluded.state,reason=excluded.reason,retry_after=excluded.retry_after''',
            (repair.parent_id,repair.source_hash,REPAIR_VERSION,repair.state,repair.reason,0 if repair.prepared else time.time()+3600))
        examined+=1
    return {'processed':examined,'repaired':repaired}
