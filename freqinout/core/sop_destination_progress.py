"""Explicit per-destination progress; neither transport nor whole-task authority."""
from copy import deepcopy
from datetime import datetime
import json
import re

from freqinout.core import sop_route_review as contacts
from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_calendar as calendar
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core import sop_condition_admission as profiles
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc

MAX_BYTES = 262144
MAX_DESTINATIONS = 200
_TABLES = {
    'sop_destination_meta': {'singleton','version'},
    'sop_destination_events': {'destination_id','revision','adoption_id','occurrence_id','epoch_key','payload_json','payload_sha256'},
    'sop_destination_commands': {'request_id','intent_json','intent_sha256','result_json','result_sha256'},
}


def _schema(conn, *, create=False):
    present={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sop_destination_%'")}
    if present:
        if present != set(_TABLES):
            raise CatalogError('Destination progress storage needs compatibility review.')
        for name, columns in _TABLES.items():
            if {r[1] for r in conn.execute('PRAGMA table_info('+name+')')} != columns:
                raise CatalogError('Destination progress storage needs compatibility review.')
        if conn.execute('SELECT singleton,version FROM sop_destination_meta').fetchall() != [(1,1)]:
            raise CatalogError('This destination progress version needs a compatible reader.')
        return True
    if create:
        conn.execute('CREATE TABLE sop_destination_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        conn.execute('INSERT INTO sop_destination_meta VALUES(1,1)')
        conn.execute('CREATE TABLE sop_destination_events(destination_id TEXT NOT NULL,revision INTEGER NOT NULL CHECK(revision IN (1,2)),adoption_id TEXT NOT NULL,occurrence_id TEXT NOT NULL,epoch_key TEXT NOT NULL,payload_json TEXT NOT NULL,payload_sha256 TEXT NOT NULL,PRIMARY KEY(destination_id,revision))')
        conn.execute('CREATE INDEX sop_destination_task ON sop_destination_events(adoption_id,occurrence_id,epoch_key,destination_id)')
        conn.execute('CREATE INDEX sop_destination_history ON sop_destination_events(adoption_id,occurrence_id,destination_id)')
        conn.execute('CREATE TABLE sop_destination_commands(request_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,result_json TEXT NOT NULL,result_sha256 TEXT NOT NULL)')
    return False


def _plain(value):
    raw=owners.packages._json(value)
    if len(raw.encode('utf-8'))>MAX_BYTES:
        raise CatalogError('Destination progress evidence exceeds its bounded size.')
    return json.loads(raw)


def _decode(raw, digest):
    if not isinstance(raw,str) or len(raw.encode('utf-8'))>MAX_BYTES:
        raise CatalogError('Destination progress evidence exceeds its bounded size.')
    value=owners.packages.decode_json(raw)
    if not isinstance(value,dict) or owners._hash(value)!=digest:
        raise CatalogError('Destination progress failed its integrity check.')
    return value


def _receipt(raw, digest):
    value=_decode(raw,digest)
    if (set(value)!={'destination_id','revision','payload_sha256'}
            or type(value['revision']) is not int or value['revision'] not in (1,2)
            or any(not isinstance(value[key],str) or not re.fullmatch('[0-9a-f]{64}',value[key]) for key in ('destination_id','payload_sha256'))):
        raise CatalogError('Destination receipt has unsupported or incomplete fields.')
    return value


def _check_intent(intent):
    base={'version','kind','actor','reason','expected_revision','destination_id','operation'}
    extra={'review_sha256'} if intent.get('operation')=='reviewed' else {'adoption_id','occurrence_id','profile_identity'} if intent.get('operation')=='saved' else None
    if (extra is None or set(intent)!=base|extra or type(intent['version']) is not int or intent['version']!=1
            or type(intent['expected_revision']) is not int or intent['expected_revision'] not in (0,1)
            or intent['kind'] not in ('prepared','performed')
            or not isinstance(intent['destination_id'],str) or not re.fullmatch('[0-9a-f]{64}',intent['destination_id'])):
        raise CatalogError('Destination command has unsupported or incomplete fields.')
    if intent['operation']=='reviewed':
        if not isinstance(intent['review_sha256'],str) or not re.fullmatch('[0-9a-f]{64}',intent['review_sha256']):
            raise CatalogError('Destination command has no original review identity.')
    else:
        owners.packages._uuid(intent['adoption_id']);_text(intent['occurrence_id'],512,'task')
        pair=intent['profile_identity']
        if (intent['kind']!='performed' or intent['expected_revision']!=1 or not isinstance(pair,list) or len(pair)!=2
                or any(not isinstance(row,list) or len(row)!=2 or any(type(n) is not int or n<0 for n in row) for row in pair)):
            raise CatalogError('Saved preparation closure needs its exact profile and revision.')
    return intent


def _text(value, maximum, label):
    if not isinstance(value,str) or not value.strip() or len(value)>maximum or '\0' in value:
        raise CatalogError('Enter a valid '+label+' before recording destination progress.')
    return value.strip()


def _task(conn, adoption_id, occurrence_id, now):
    owners.packages._uuid(adoption_id)
    occurrence_id=_text(occurrence_id,512,'registered task')
    adopted=owners._load(conn,adoption_id)
    item,_=calendar._indexed(conn,occurrence_id,now)
    if not conn.execute('SELECT 1 FROM sop_adoption_calendar_bindings WHERE adoption_id=? AND occurrence_id=?',(adoption_id,occurrence_id)).fetchone():
        raise CatalogError('This destination belongs to another adopted task.')
    reopened=conn.execute("SELECT sequence,event_id,occurrence_id,kind,content_json,content_sha256 FROM sop_occurrence_events WHERE occurrence_id=? AND kind='reopened' ORDER BY sequence DESC LIMIT 1",(occurrence_id,)).fetchone()
    epoch=ledger._indexed_event(reopened,occurrence_id) if reopened else None
    digest=owners._hash(dict(definition={key:item[key] for key in ('identity','metadata','due_utc','window_end_utc','kind')},reopened_event=epoch['event_id'] if epoch else None))
    return adopted,item,digest


def destination_identity(reviewed, route):
    """Pure identity for the same frozen task epoch; a group is one destination."""
    if (not isinstance(route,dict) or route.get('scope') not in ('hf','local','group')
            or not isinstance(route.get('binding'),str) or not route['binding'] or len(route['binding'])>512
            or not isinstance(route.get('target'),str) or not route['target'].strip() or len(route['target'])>512
            or not route['target'].isprintable()):
        raise CatalogError('Use an exact readable destination from its original contact review.')
    identity=dict(adoption_id=reviewed['adoption_id'],occurrence_id=reviewed['occurrence_id'],
        epoch_key=reviewed['source_digest'],binding=route['binding'],scope=route['scope'],
        group_namespace=route.get('group_namespace',''),target=route['target'].strip().upper())
    return owners._hash(identity)


def _snapshot(reviewed, route):
    return dict(version=1,destination_id=destination_identity(reviewed,route),
        adoption_id=reviewed['adoption_id'],occurrence_id=reviewed['occurrence_id'],
        epoch_key=reviewed['source_digest'],definition_revision=reviewed['definition_revision'],
        route=_plain(route),review_sha256=reviewed['review_sha256'],reviewed_utc=reviewed['reviewed_utc'])


def _load(conn, destination_id):
    rows=conn.execute('SELECT revision,adoption_id,occurrence_id,epoch_key,CASE WHEN LENGTH(CAST(payload_json AS BLOB))<=? THEN payload_json END,payload_sha256 FROM sop_destination_events WHERE destination_id=? ORDER BY revision LIMIT 3',(MAX_BYTES,destination_id)).fetchall()
    if not rows:
        return None
    previous=None
    for n,row in enumerate(rows,1):
        payload=_decode(row[4],row[5])
        required={'version','destination','revision','previous_sha256','kind','actor','reason','recorded_utc','attempt_id','request_id','command_intent_sha256'}
        if (set(payload)!=required or payload['version']!=1 or type(payload['version']) is not int
                or row[0]!=n or payload['revision']!=n or type(payload['revision']) is not int or n>2
                or payload['kind'] not in ('prepared','performed')
                or payload['previous_sha256']!=(previous[1] if previous else None)):
            raise CatalogError('Destination progress history failed its integrity check.')
        snap=payload['destination']
        if (not isinstance(snap,dict) or set(snap)!={'version','destination_id','adoption_id','occurrence_id','epoch_key','definition_revision','route','review_sha256','reviewed_utc'}
                or snap['version']!=1 or type(snap['version']) is not int or snap['destination_id']!=destination_id
                or (snap['adoption_id'],snap['occurrence_id'],snap['epoch_key'])!=row[1:4]
                or destination_identity(dict(adoption_id=snap['adoption_id'],occurrence_id=snap['occurrence_id'],source_digest=snap['epoch_key']),snap['route'])!=destination_id
                or (previous and (snap!=previous[0]['destination'] or previous[0]['kind']!='prepared' or payload['kind']!='performed'))):
            raise CatalogError('Destination progress identity failed its integrity check.')
        adopted=owners._load(conn,snap['adoption_id'])
        if snap['definition_revision']!=calendar._snapshot_digest(adopted,{}):
            raise CatalogError('Destination progress does not match its frozen adopted definition.')
        owners.packages._uuid(snap['adoption_id']);owners.packages._uuid(payload['attempt_id']);owners.packages._uuid(payload['request_id'])
        command=conn.execute('SELECT CASE WHEN LENGTH(CAST(intent_json AS BLOB))<=? THEN intent_json END,intent_sha256,CASE WHEN LENGTH(CAST(result_json AS BLOB))<=? THEN result_json END,result_sha256 FROM sop_destination_commands WHERE request_id=?',(MAX_BYTES,MAX_BYTES,payload['request_id'])).fetchone()
        intent=_decode(command[0],command[1]) if command else None
        receipt=_receipt(command[2],command[3]) if command else None
        if intent is not None:_check_intent(intent)
        if (not intent or owners._hash(intent)!=payload['command_intent_sha256']
                or intent.get('destination_id')!=destination_id or intent.get('expected_revision')!=n-1
                or any(intent.get(key)!=payload[key] for key in ('kind','actor','reason'))
                or (intent.get('operation')=='saved' and any(intent.get(key)!=snap[key] for key in ('adoption_id','occurrence_id')))
                or (n==1 and intent.get('operation')=='reviewed' and intent.get('review_sha256')!=snap['review_sha256'])
                or receipt!=dict(destination_id=destination_id,revision=n,payload_sha256=row[5])):
            raise CatalogError('Destination progress does not match its original command evidence.')
        _text(payload['actor'],512,'operator');_text(payload['reason'],4000,'reason')
        stamp=utc(datetime.fromisoformat(payload['recorded_utc']));reviewed_at=utc(datetime.fromisoformat(snap['reviewed_utc']))
        if stamp<reviewed_at or (previous and stamp<utc(datetime.fromisoformat(previous[0]['recorded_utc']))):
            raise CatalogError('Destination history has an impossible time order.')
        previous=payload,row[5]
    value=deepcopy(previous[0]);value.update(payload_sha256=previous[1],mode='operator_recorded',commandable=False,delivered=False)
    return value


def _replay(conn, request_id, intent):
    row=conn.execute('SELECT CASE WHEN LENGTH(CAST(intent_json AS BLOB))<=? THEN intent_json END,intent_sha256,CASE WHEN LENGTH(CAST(result_json AS BLOB))<=? THEN result_json END,result_sha256 FROM sop_destination_commands WHERE request_id=?',(MAX_BYTES,MAX_BYTES,request_id)).fetchone()
    if row is None:return None
    prior=_check_intent(_decode(row[0],row[1]));result=_receipt(row[2],row[3])
    if prior!=intent or set(result)!={'destination_id','revision','payload_sha256'}:
        raise CatalogError('This destination request already has different evidence.')
    # Verify the exact recorded revision, even after later destination progress.
    exact=conn.execute('SELECT CASE WHEN LENGTH(CAST(payload_json AS BLOB))<=? THEN payload_json END,payload_sha256 FROM sop_destination_events WHERE destination_id=? AND revision=?',(MAX_BYTES,result['destination_id'],result['revision'])).fetchone()
    current=_load(conn,result['destination_id'])
    if current is None or exact is None or exact[1]!=result['payload_sha256']:
        raise CatalogError('Destination progress receipt no longer matches its evidence.')
    saved=_decode(*exact)
    if (saved['kind']!=intent['kind'] or saved['actor']!=intent['actor'] or saved['reason']!=intent['reason']
            or saved['revision']!=intent['expected_revision']+1
            or saved['destination']['destination_id']!=intent['destination_id']
            or saved['request_id']!=request_id or saved['command_intent_sha256']!=owners._hash(intent)):
        raise CatalogError('Destination progress receipt has different recorded evidence.')
    return dict(saved,payload_sha256=exact[1],mode='operator_recorded',commandable=False,delivered=False)


def _command(kind, request_id, actor, reason, expected_revision):
    owners.packages._uuid(request_id)
    if kind not in ('prepared','performed') or type(expected_revision) is not int or expected_revision not in (0,1,2):
        raise CatalogError('Choose Prepared or Performed and refresh its current revision.')
    actor=_text(actor,512,'operator');reason=_text(reason,4000,'reason')
    if not actor.isprintable():raise CatalogError('Enter a readable operator identity.')
    return dict(version=1,kind=kind,actor=actor,reason=reason,expected_revision=expected_revision)


def _append(conn, snapshot, intent, request_id, attempt_id, now):
    current=_load(conn,snapshot['destination_id']) if _schema(conn) else None
    revision=current['revision'] if current else 0
    if revision!=intent['expected_revision']:
        raise CatalogError('Destination progress changed. Refresh it before recording another outcome.')
    if current and (current['kind']=='performed' or intent['kind']!='performed'):
        raise CatalogError('This destination is already '+current['kind']+'. Overall task completion remains separate.')
    if current and now<utc(datetime.fromisoformat(current['recorded_utc'])):
        raise CatalogError('Destination performance cannot precede its recorded preparation.')
    if current and current['destination']!=snapshot:
        raise CatalogError('This destination has different frozen preparation evidence.')
    if not current and _schema(conn):
        count=conn.execute('SELECT COUNT(*) FROM sop_destination_events WHERE adoption_id=? AND occurrence_id=? AND epoch_key=? AND revision=1',(snapshot['adoption_id'],snapshot['occurrence_id'],snapshot['epoch_key'])).fetchone()[0]
        if count>=MAX_DESTINATIONS:raise CatalogError('This task has reached its destination progress bound.')
    payload=dict(version=1,destination=deepcopy(snapshot),revision=revision+1,previous_sha256=current['payload_sha256'] if current else None,
        kind=intent['kind'],actor=intent['actor'],reason=intent['reason'],recorded_utc=now.isoformat(),attempt_id=attempt_id,
        request_id=request_id,command_intent_sha256=owners._hash(intent))
    payload=_plain(payload);digest=owners._hash(payload)
    result=dict(destination_id=snapshot['destination_id'],revision=revision+1,payload_sha256=digest)
    _schema(conn,create=True)
    conn.execute('INSERT INTO sop_destination_events VALUES(?,?,?,?,?,?,?)',(snapshot['destination_id'],revision+1,snapshot['adoption_id'],snapshot['occurrence_id'],snapshot['epoch_key'],owners.packages._json(payload),digest))
    conn.execute('INSERT INTO sop_destination_commands VALUES(?,?,?,?,?)',(request_id,owners.packages._json(intent),owners._hash(intent),owners.packages._json(result),owners._hash(result)))
    return dict(payload,payload_sha256=digest,mode='operator_recorded',commandable=False,delivered=False)


@contacts._checked
def record_progress(db, settings, reviewed, destination_index, kind, *, request_id,actor,reason,expected_revision=0,now_utc=None):
    intent=_command(kind,request_id,actor,reason,expected_revision);now=contacts._now(now_utc)
    reviewed=_plain(reviewed)
    contacts._review_value(reviewed)  # Replay still requires the exact original self-consistent proof.
    owners.packages._uuid(reviewed['attempt_id'])
    if type(destination_index) is not int or not 0<=destination_index<len(reviewed.get('routes',[])):
        raise CatalogError('Select one exact reviewed destination.')
    snap=_snapshot(reviewed,reviewed['routes'][destination_index])
    intent.update(destination_id=snap['destination_id'],review_sha256=reviewed['review_sha256'],operation='reviewed')
    with profiles._connection(db,settings,write=True) as (conn,identity):
        if identity!=reviewed['profile_identity']:raise CatalogError('The reviewed profile changed; refresh destination progress.')
        if _schema(conn):
            replay=_replay(conn,request_id,intent)
            if replay is not None:return replay
        route=contacts._validate_review_conn(conn,identity,reviewed,destination_index,now)
        snap=_snapshot(reviewed,route)
        current=_load(conn,snap['destination_id']) if _schema(conn) else None
        # A newer contact review does not rewrite the accepted original snapshot.
        if current:snap=current['destination']
        return _append(conn,snap,intent,request_id,reviewed['attempt_id'],now)


@contacts._checked
def complete_saved(db, settings, adoption_id, occurrence_id, destination_id, *, request_id,actor,reason,expected_revision,expected_profile_identity,now_utc=None):
    intent=_command('performed',request_id,actor,reason,expected_revision);now=contacts._now(now_utc)
    if not isinstance(destination_id,str) or not re.fullmatch('[0-9a-f]{64}',destination_id):
        raise CatalogError('Select a saved destination identity.')
    intent.update(destination_id=destination_id,adoption_id=adoption_id,occurrence_id=occurrence_id,operation='saved',profile_identity=_plain(expected_profile_identity))
    with profiles._connection(db,settings,write=True) as (conn,identity):
        if identity!=expected_profile_identity:raise CatalogError('The selected profile changed; refresh saved destination progress.')
        if not _schema(conn):raise CatalogError('No saved destination preparation exists.')
        replay=_replay(conn,request_id,intent)
        if replay is not None:return replay
        current=_load(conn,destination_id)
        if current is None or current['kind']!='prepared':raise CatalogError('Select an already-prepared destination to record its performance.')
        _,_,epoch=_task(conn,adoption_id,occurrence_id,now)
        snap=current['destination']
        if (snap['adoption_id'],snap['occurrence_id'],snap['epoch_key'])!=(adoption_id,occurrence_id,epoch):
            raise CatalogError('This preparation belongs to another task or an earlier reopened attempt.')
        return _append(conn,snap,intent,request_id,current['attempt_id'],now)


@contacts._checked
def read_progress(db, settings, adoption_id, occurrence_id, *, limit=25,after=None,include_previous=False,expected_profile_identity=None,now_utc=None):
    if type(limit) is not int or not 1<=limit<=MAX_DESTINATIONS or type(include_previous) is not bool or (after is not None and (not isinstance(after,str) or len(after)!=64)):
        raise CatalogError('Choose a bounded destination page and a valid cursor.')
    now=contacts._now(now_utc)
    with profiles._connection(db,settings) as (conn,identity):
        if expected_profile_identity is not None and identity!=expected_profile_identity:raise CatalogError('The selected profile changed; refresh destination progress.')
        _,_,epoch=_task(conn,adoption_id,occurrence_id,now)
        result=dict(items=[],next_cursor=None,profile_identity=deepcopy(identity),adoption_id=adoption_id,occurrence_id=occurrence_id,epoch_key=epoch)
        if not _schema(conn):return result
        sql='SELECT DISTINCT destination_id FROM sop_destination_events WHERE adoption_id=? AND occurrence_id=?'
        args=[adoption_id,occurrence_id]
        if not include_previous:sql+=' AND epoch_key=?';args.append(epoch)
        if after is not None:sql+=' AND destination_id>?';args.append(after)
        ids=conn.execute(sql+' ORDER BY destination_id LIMIT ?',(*args,limit+1)).fetchall()
        for row in ids[:limit]:
            value=_load(conn,row[0]);result['items'].append(dict(value,current_epoch=value['destination']['epoch_key']==epoch))
        result['next_cursor']=ids[limit-1][0] if len(ids)>limit else None
        return result


@contacts._checked
def read_history(db, settings, adoption_id, occurrence_id, destination_id, *, expected_profile_identity=None,now_utc=None):
    """At most two explicit transitions; no route or delivery authority."""
    if not isinstance(destination_id,str) or not re.fullmatch('[0-9a-f]{64}',destination_id):
        raise CatalogError('Select a saved destination identity.')
    now=contacts._now(now_utc)
    with profiles._connection(db,settings) as (conn,identity):
        if expected_profile_identity is not None and identity!=expected_profile_identity:
            raise CatalogError('The selected profile changed; refresh destination history.')
        _,_,epoch=_task(conn,adoption_id,occurrence_id,now)
        if not _schema(conn):raise CatalogError('No destination history has been recorded.')
        value=_load(conn,destination_id)
        if value is None or (value['destination']['adoption_id'],value['destination']['occurrence_id'])!=(adoption_id,occurrence_id):
            raise CatalogError('This destination belongs to another adopted task.')
        events=[_decode(*row) for row in conn.execute('SELECT payload_json,payload_sha256 FROM sop_destination_events WHERE destination_id=? ORDER BY revision',(destination_id,))]
        return dict(items=events,profile_identity=deepcopy(identity),destination_id=destination_id,
            adoption_id=adoption_id,occurrence_id=occurrence_id,current_epoch=value['destination']['epoch_key']==epoch,
            mode='history_only',commandable=False,delivered=False)
