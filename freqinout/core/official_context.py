"""Bounded public context cache; offline local traffic remains fully usable.

Only explicit refresh calls perform network I/O. Workers fetch/parse; the existing
serialized writer owns reservations and commits. Imported JSON never gains the
provenance of a direct HTTPS acquisition by naming an official issuer.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import time
import threading
import uuid
from urllib.parse import urlsplit, quote

from freqinout.core.intelligence_incidents import digest

MAX_BYTES = 4*1024*1024
MAX_RECORDS = 2000
_fetch_lock=threading.Lock()
_fetch_lanes={}
_active_fetches={}
CONTRACTS = {
    'nws_alerts':{'url':'https://api.weather.gov/alerts/active?status=actual',
        'attribution':'National Weather Service','minimum_interval':60,'fresh_seconds':900,
        'coverage':'Active actual US weather alerts; pagination may be partial; absence is not all-clear.'},
    'usgs_quakes':{'url':'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_day.geojson',
        'attribution':'U.S. Geological Survey','minimum_interval':60,'fresh_seconds':600,
        'coverage':'Global reported M2.5+ past-day earthquakes; preliminary records may change; not a damage survey.'},
}


@dataclass(frozen=True)
class OfficialRecord:
    feed_id: str
    record_id: str
    kind: str  # warning/watch/advisory/observed_event
    hazard: str
    event_start: float
    event_end: float
    published_ts: float
    updated_ts: float
    expires_ts: float
    geometry: dict
    areas: tuple[str,...]
    statement: str
    source_url: str
    attribution: str
    traffic_context: str = 'unknown'
    cancelled: bool = False
    review_status: str = 'unknown'
    reference_ids: tuple[str,...] = ()
    message_type: str = 'unknown'

    @property
    def revision(self):
        return digest(asdict(self))


def official_record(data):
    data=dict(data)
    data['areas']=tuple(data.get('areas',()))
    data['reference_ids']=tuple(data.get('reference_ids',()))
    record=OfficialRecord(**data)
    if record.feed_id not in CONTRACTS or not record.record_id or len(record.record_id)>512:
        raise ValueError('Invalid official source identity')
    if record.kind not in {'warning','watch','advisory','notice','observed_event'} or record.traffic_context not in {'real','test','exercise','unknown'}:
        raise ValueError('Invalid official record type/context')
    if not isinstance(record.message_type,str) or not isinstance(record.cancelled,bool):
        raise ValueError('Invalid official message lifecycle')
    if record.feed_id=='nws_alerts' and record.cancelled!=(record.message_type.casefold()=='cancel'):
        raise ValueError('Alert cancellation flag contradicts its source message type')
    if not all(math.isfinite(x) and x>=0 for x in (record.event_start,record.event_end,record.published_ts,record.updated_ts,record.expires_ts)):
        raise ValueError('Invalid official source time')
    if record.event_end and record.event_end<record.event_start:
        raise ValueError('Official event window is reversed')
    if len(record.statement.encode())>65536 or len(json.dumps(asdict(record)).encode())>262144:
        raise ValueError('Official record exceeds its size bound')
    if len(record.areas)>128 or any(not isinstance(a,str) or len(a)>2048 for a in record.areas):
        raise ValueError('Official area list exceeds its bound')
    if len(record.reference_ids)>64 or any(not isinstance(a,str) or len(a)>512 for a in record.reference_ids):
        raise ValueError('Official alert references exceed their bound')
    url=urlsplit(record.source_url)
    expected='api.weather.gov' if record.feed_id=='nws_alerts' else 'earthquake.usgs.gov'
    if url.scheme!='https' or url.hostname!=expected or url.username or url.password:
        raise ValueError('Official record URL leaves its contracted source')
    prefix='https://api.weather.gov/alerts/' if record.feed_id=='nws_alerts' else 'https://earthquake.usgs.gov/earthquakes/eventpage/'
    if record.source_url!=prefix+quote(record.record_id,safe='') or record.attribution!=CONTRACTS[record.feed_id]['attribution']:
        raise ValueError('Official record attribution/URL differs from source identity')
    if not isinstance(record.geometry,dict): raise ValueError('Invalid normalized source geometry')
    if record.geometry:
        from freqinout.core.official_context_parsers import _geometry
        _geometry(record.geometry,point_only=record.feed_id=='usgs_quakes')
    elif record.feed_id=='usgs_quakes':
        raise ValueError('Earthquake event location is missing')
    return record


def ensure_official_context_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS intelligence_official_feeds (
        feed_id TEXT PRIMARY KEY,generation INTEGER NOT NULL DEFAULT 0,request_token TEXT NOT NULL DEFAULT '',
        started_ts REAL NOT NULL DEFAULT 0,next_allowed_ts REAL NOT NULL DEFAULT 0,
        checked_ts REAL NOT NULL DEFAULT 0,fetched_ts REAL NOT NULL DEFAULT 0,
        health TEXT NOT NULL DEFAULT 'empty',etag TEXT NOT NULL DEFAULT '',
        snapshot_json TEXT NOT NULL DEFAULT '{}',error TEXT NOT NULL DEFAULT '')''')
    for feed in CONTRACTS:
        conn.execute('INSERT OR IGNORE INTO intelligence_official_feeds(feed_id) VALUES (?)',(feed,))


def reserve_official_refresh(conn, feed_id, *, now=None):
    if feed_id not in CONTRACTS: raise ValueError('Choose a contracted public feed')
    now=time.time() if now is None else float(now)
    if not math.isfinite(now) or now<=0: raise ValueError('Invalid refresh time')
    row=conn.execute('''SELECT generation,next_allowed_ts,etag FROM intelligence_official_feeds
        WHERE feed_id=?''',(feed_id,)).fetchone()
    if not row: raise ValueError('Official cache is not initialized')
    if now<row[1]: raise ValueError(f'Public source cooldown; retry in {math.ceil(row[1]-now)} seconds')
    token=str(uuid.uuid4())
    conn.execute('''UPDATE intelligence_official_feeds SET generation=generation+1,request_token=?,
        started_ts=?,next_allowed_ts=? WHERE feed_id=?''',(token,now,now+CONTRACTS[feed_id]['minimum_interval'],feed_id))
    return {'feed_id':feed_id,'generation':row[0]+1,'token':token,'started_ts':now,'etag':row[2]}


def commit_official_refresh(conn, *, reservation, result):
    feed=reservation['feed_id']
    if feed not in CONTRACTS: raise ValueError('Unknown public feed')
    row=conn.execute('''SELECT generation,request_token,snapshot_json FROM intelligence_official_feeds
        WHERE feed_id=?''',(feed,)).fetchone()
    if not row or (row[0],row[1])!=(reservation['generation'],reservation['token']):
        raise ValueError('Public feed response was superseded')
    checked=float(result['checked_ts'])
    if not math.isfinite(checked) or checked<reservation['started_ts']:
        raise ValueError('Invalid public source acquisition clock')
    health=result['health']
    if health not in {'healthy','failed','cancelled'}: raise ValueError('Invalid public feed health')
    if health=='healthy':
        snapshot=result['snapshot']
        encoded=json.dumps(snapshot,ensure_ascii=False,sort_keys=True,allow_nan=False)
        if len(encoded.encode())>MAX_BYTES or snapshot.get('feed_id')!=feed or snapshot.get('acquisition')!='https_direct':
            raise ValueError('Invalid prepared direct public-source snapshot')
        if len(snapshot.get('records',[]))>MAX_RECORDS: raise ValueError('Public feed record bound exceeded')
        records=[official_record(value) for value in snapshot.get('records',[])]
        if any(r.feed_id!=feed for r in records) or len({r.record_id for r in records})!=len(records):
            raise ValueError('Prepared official source identities differ or are duplicated')
        conn.execute('''UPDATE intelligence_official_feeds SET health='healthy',checked_ts=?,fetched_ts=?,
            etag=?,snapshot_json=?,request_token='',error='' WHERE feed_id=?''',
            (checked,float(snapshot['fetched_ts']),str(result.get('etag',''))[:512],encoded,feed))
    else:
        backoff=float(result.get('retry_after',60))
        backoff=max(60,min(604800,backoff)) if math.isfinite(backoff) else 60
        conn.execute('''UPDATE intelligence_official_feeds SET health=?,checked_ts=?,request_token='',
            next_allowed_ts=MAX(next_allowed_ts,?),error=? WHERE feed_id=?''',
            (health,checked,checked+backoff,str(result.get('error','Public context unavailable'))[:240],feed))
    return {'saved':True,'feed_id':feed,'health':health,'generation':reservation['generation']}


def read_official_context(db_path, *, now=None):
    from freqinout.core.sqlite_utils import connect_sqlite_readonly
    import sqlite3
    conn=connect_sqlite_readonly(db_path,row_factory=sqlite3.Row,timeout=.5)
    try:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE name='intelligence_official_feeds'").fetchone()
        result={}
        if exists:
            for row in conn.execute('SELECT * FROM intelligence_official_feeds'):
                if row['feed_id'] not in CONTRACTS: continue
                try:
                    result[row['feed_id']]=cache_view(dict(row),now=now)
                except (ValueError,TypeError,KeyError):
                    result[row['feed_id']]={'feed_id':row['feed_id'],'health':'failed','usable':False,
                        'records':[],'error':'Cached public context cannot be validated; refresh explicitly.',
                        'coverage_complete':False,'coverage':CONTRACTS[row['feed_id']]['coverage'],
                        'attribution':CONTRACTS[row['feed_id']]['attribution'],'generation':row['generation']}
        return result
    finally:
        conn.close()


def cache_view(row, *, now=None):
    now=time.time() if now is None else float(now)
    feed=row['feed_id']; contract=CONTRACTS[feed]
    data=json.loads(row['snapshot_json'] or '{}')
    if not isinstance(data,dict): raise ValueError('Invalid cached source object')
    age=max(0,now-float(row['checked_ts'])) if row['checked_ts'] else None
    usable=bool(row['health']=='healthy' and age is not None and age<=contract['fresh_seconds']
                and data.get('acquisition')=='https_direct' and row['checked_ts']<=now)
    generated=float(data.get('source_generated_ts',0))
    if feed=='usgs_quakes' and not 0<=now-generated<=contract['fresh_seconds']:
        usable=False
    records=[]
    parsed=[official_record(value) for value in data.get('records',[])]
    if any(r.feed_id!=feed for r in parsed): raise ValueError('Cached record belongs to a different contracted source')
    by_id={r.record_id:r for r in parsed}
    if len(by_id)!=len(parsed): raise ValueError('Cached official identity is duplicated')
    def references(r):
        return [ref for ref in r.reference_ids if ref not in by_id or by_id[ref].published_ts<=r.published_ts]
    current=lambda r:r.traffic_context=='real' and 0<r.published_ts<=now and r.updated_ts<=now
    cancelled_ids={ref for r in parsed if r.cancelled and current(r) for ref in references(r)}
    superseded_ids={ref for r in parsed if r.message_type.casefold()=='update' and current(r) for ref in references(r)}
    for record in parsed:
        active=usable and record.traffic_context=='real' and not record.cancelled and bool(record.event_start) and bool(record.statement.strip())
        if record.published_ts>now or record.updated_ts>now: active=False
        if record.kind=='observed_event' and record.event_start>now: active=False
        if record.feed_id=='usgs_quakes' and record.review_status not in {'automatic','reviewed'}: active=False
        if record.feed_id=='nws_alerts' and (not record.expires_ts or not record.event_end or record.event_end<=now): active=False
        if record.feed_id=='nws_alerts' and record.message_type.casefold() not in {'alert','update'}: active=False
        cancelled=record.record_id in cancelled_ids
        superseded=record.record_id in superseded_ids
        if cancelled or superseded: active=False
        if record.expires_ts and record.expires_ts<=now: active=False
        records.append({'record':asdict(record),'revision':record.revision,'usable':active,
                        'cancelled_by_reference':cancelled,'superseded_by_reference':superseded})
    return {'feed_id':feed,'health':row['health'],'refreshing':bool(row['request_token']),
        'checked_ts':row['checked_ts'],'fetched_ts':row['fetched_ts'],'check_age_seconds':age,
        'age_seconds':max(0,now-row['fetched_ts']) if row['fetched_ts'] else None,'usable':usable,
        'records':records,'coverage_complete':bool(data.get('coverage_complete',False)),
        'coverage':contract['coverage'],'attribution':contract['attribution'],'error':row['error'],
        'generation':row['generation'],'next_allowed_ts':row['next_allowed_ts']}


def refresh_official_context(db_path, feed_id, *, cancelled=None, session=None):
    """Explicit worker operation. No SQL/network work on a GUI/paint path."""
    from freqinout.core.message_projection_writer import get_projection_writer
    writer=get_projection_writer(db_path)
    reservation=writer.submit_official_refresh_start(feed_id=feed_id).result()
    result=fetch_official_context(reservation,cancelled=cancelled,session=session)
    if cancelled and cancelled():
        result={'health':'cancelled','checked_ts':time.time(),'error':'Refresh cancelled; no source data replaced.'}
    return writer.submit_official_refresh_result(reservation=reservation,result=result).result()


def fetch_official_context(reservation, *, cancelled=None, session=None, timeout_seconds=10):
    """Bound the caller even if an HTTP library read does not return promptly.

    At most one quarantined request per feed can survive a deadline/cancel. It
    cannot commit a late result or start another request, and never touches Qt,
    SQLite or local traffic. Other public feeds keep independent bounded lanes.
    """
    from concurrent.futures import TimeoutError as FutureTimeout
    from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
    feed=reservation['feed_id']
    if feed not in CONTRACTS: raise ValueError('Unknown contracted public feed')
    if not math.isfinite(timeout_seconds) or not 0<timeout_seconds<=10:
        raise ValueError('Public request deadline must be positive and at most ten seconds')
    abandoned=threading.Event()
    check=lambda:abandoned.is_set() or bool(cancelled and cancelled())
    with _fetch_lock:
        prior=_active_fetches.get(feed)
        if prior is not None and not prior.done():
            return {'health':'failed','checked_ts':time.time(),'error':'Previous public request is still ending; local traffic remains available.'}
        lane=_fetch_lanes.get(feed)
        if lane is None:
            lane=DaemonSerialExecutor(thread_name_prefix='public-context-'+feed)
            _fetch_lanes[feed]=lane
        future=lane.submit(_fetch_official_body,reservation,cancelled=check,session=session)
        _active_fetches[feed]=future
    deadline=time.monotonic()+timeout_seconds
    while True:
        if cancelled and cancelled():
            abandoned.set()
            return {'health':'cancelled','checked_ts':time.time(),'error':'Refresh cancelled; no source data replaced.'}
        remaining=deadline-time.monotonic()
        if remaining<=0:
            abandoned.set()
            return {'health':'failed','checked_ts':time.time(),'error':'Public request deadline exceeded; cached context is not confirmation.'}
        try:
            return future.result(timeout=min(.05,remaining))
        except FutureTimeout:
            pass
        except Exception as exc:
            return {'health':'failed','checked_ts':time.time(),'error':'Public source preparation failed ('+type(exc).__name__+').'}


def _fetch_official_body(reservation, *, cancelled=None, session=None):
    import requests
    from freqinout.core.official_context_parsers import parse_official_feed
    feed=reservation['feed_id']; contract=CONTRACTS[feed]
    check=lambda:bool(cancelled and cancelled())
    if check(): return {'health':'cancelled','checked_ts':time.time(),'error':'Refresh cancelled'}
    owned=session is None
    session=session or requests.Session()
    try:
        headers={'User-Agent':'CommsPlan-MessageIntelligence/public-context','Accept':'application/geo+json',
                 'Accept-Encoding':'identity'}
        # A full response is bounded and source-specific. Conditional refresh is
        # deferred until cache lifecycle proves an exact retained-body binding.
        deadline=time.monotonic()+10
        with session.get(contract['url'],headers=headers,timeout=(2,2),stream=True,allow_redirects=False,verify=True) as response:
            if response.status_code!=200:
                retry=response.headers.get('Retry-After','60')
                try: retry=float(retry)
                except (TypeError,ValueError): retry=60
                return {'health':'failed','checked_ts':time.time(),'retry_after':retry,
                        'error':f'Public feed returned HTTP {response.status_code}; cached context is not confirmation.'}
            if str(response.headers.get('Content-Encoding','')).lower() not in {'','identity'}:
                raise ValueError('Unsupported public-source compression; bounded identity response required')
            body=bytearray()
            for chunk in response.iter_content(chunk_size=32768):
                if check(): return {'health':'cancelled','checked_ts':time.time(),'error':'Refresh cancelled'}
                if time.monotonic()>deadline: raise TimeoutError('Public source deadline')
                body.extend(chunk)
                if len(body)>MAX_BYTES: raise ValueError('Public source size bound')
            if check(): return {'health':'cancelled','checked_ts':time.time(),'error':'Refresh cancelled'}
            fetched=time.time()
            def unique_object(pairs):
                result={}
                for key,value in pairs:
                    if key in result: raise ValueError('Ambiguous duplicate JSON field')
                    result[key]=value
                return result
            payload=json.loads(bytes(body),object_pairs_hook=unique_object)
            generated=0
            if feed=='usgs_quakes':
                generated=float(payload.get('metadata',{}).get('generated',0))/1000
                if not math.isfinite(generated) or not 0<=fetched-generated<=CONTRACTS[feed]['fresh_seconds']:
                    raise ValueError('USGS feed generation time is stale or unknown')
            records,complete=parse_official_feed(feed,payload)
            return {'health':'healthy','checked_ts':fetched,'etag':response.headers.get('ETag',''),
                'snapshot':{'feed_id':feed,'fetched_ts':fetched,'acquisition':'https_direct',
                            'source_generated_ts':generated,
                            'records':[asdict(r) for r in records],'coverage_complete':complete}}
    except Exception as exc:
        return {'health':'failed','checked_ts':time.time(),'error':'Public context refresh failed ('+type(exc).__name__+'); last good data retained.'}
    finally:
        if owned: session.close()
