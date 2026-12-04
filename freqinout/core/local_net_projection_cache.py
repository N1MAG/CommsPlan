"""Bounded immutable outlook reuse; all database work stays on the caller worker.

No connections survive a call. A committed source revision, file identity and
SQLite schema cookie fence each hit; time labels are recomputed for actual now.
"""
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, time as wall_time, timezone
from pathlib import Path
import sys
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

from freqinout.core import local_net_projection_revision as revisions
from freqinout.core.local_net_store import LocalNetStore, MAX_LOCAL_NET_SCHEDULES, _merge_occurrences
from freqinout.core.local_net_recurrence import project_occurrences
from freqinout.core.local_net_service import _resource_status_from_values
from freqinout.core.resource_catalog_store import ResourceCatalogStore
from freqinout.core.sqlite_utils import connect_sqlite_readonly

_MAX_CONTEXTS=4
_MAX_BYTES=8*1024*1024
_MAX_ENTRY_BYTES=4*1024*1024
_MAX_AGE=30.0
_CACHE=OrderedDict()
_LOCK=threading.RLock()


@dataclass(frozen=True)
class _Entry:
    rows: tuple
    attention: int
    anchor: datetime
    until: datetime
    monotonic: float
    bytes: int


def clear_local_net_projection_cache():
    with _LOCK:_CACHE.clear()


def cache_info():
    with _LOCK:return dict(contexts=len(_CACHE),bytes=sum(e.bytes for e in _CACHE.values()))


def _identity(path):
    info=path.stat()
    return info.st_dev,info.st_ino


def _rows(conn, table, key, keys, decoder):
    keys = sorted({key for key in keys if key})
    if not keys:
        return {}
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            return {}
        result = {}
        for begin in range(0, len(keys), 400):
            batch = keys[begin:begin + 400]
            marks = ",".join("?" for _ in batch)
            for row in conn.execute(
                f"SELECT * FROM {table} WHERE {key} IN ({marks})", batch
            ):
                result[row[key]] = decoder(row)
        return result
    except sqlite3.Error:
        # Match the canonical catalog reader: incomplete older catalog tables
        # produce missing-resource guidance rather than breaking the outlook.
        return {}


def _assemble(rows,now,attention,later_limit,review_minutes):
    from freqinout.core.local_net_projection import LocalNetOutlookSnapshot,_urgency
    current=[];window_start=now-timedelta(minutes=review_minutes)
    for item in rows:
        urgency,caption,seconds,why=_urgency(item,now)
        if item.source_health!='current':why+=''.join(('. Resource review: ',item.source_health_text))
        state='active' if item.start_utc<=window_start<item.end_utc else 'pending'
        current.append(replace(item,state='dismissed' if item.dismissed else state,
            urgency=urgency,countdown_seconds=seconds,why_text=why,urgency_text=caption))
    recent=tuple(r for r in current if r.end_utc<=now and r.end_utc>=window_start)[-5:]
    active=tuple(r for r in current if r.start_utc<=now<r.end_utc)
    future=tuple(r for r in current if r.start_utc>now)
    return LocalNetOutlookSnapshot(now,active[0] if active else None,future[0] if future else None,
        future[1:1+later_limit],recent,len(future),attention)


def _bound(schedules,raw,now,*,days,review_minutes):
    window=now-timedelta(minutes=review_minutes);end=window+timedelta(days=days)
    bound=now+timedelta(seconds=_MAX_AGE)
    for item in raw:
        for point in (item.start_utc,item.end_utc,item.start_utc-timedelta(minutes=30),item.start_utc-timedelta(minutes=15),
                      item.start_utc+timedelta(minutes=review_minutes),item.end_utc+timedelta(minutes=review_minutes)):
            if now<point<bound:bound=point
    zones={s.timezone_name for s in schedules}
    for name in zones:
        zone=ZoneInfo(name)
        for base in (window,end):
            local=base.astimezone(zone)
            following=local.date()+timedelta(days=1)
            # The earlier mapping is conservative around skipped/repeated
            # midnights/date-line changes. An already-past mapping disables
            # reuse instead of inventing a later safe boundary.
            midnight=min(datetime.combine(following,wall_time.min,zone).replace(fold=fold).astimezone(timezone.utc) for fold in (0,1))
            point=midnight+(now-base)
            if point<=now:return now
            bound=min(bound,point)
    for schedule in schedules:
        # Max validity is30s, so a canonical one-day lookahead beyond the right
        # edge covers every newly entering occurrence, including empty windows.
        for item in project_occurrences(schedule,end,horizon_days=1,limit=5):
            if item.start_utc>=end:
                point=item.start_utc-timedelta(days=days)+timedelta(minutes=review_minutes)
                if point<=now:return now
                bound=min(bound,point)
                break
    return bound


def _size(rows):
    total=1024
    for row in rows:
        total+=sys.getsizeof(row)+1024
        for field in fields(row):
            value=getattr(row,field.name)
            total+=sys.getsizeof(value)
            if isinstance(value,str):total+=len(value.encode('utf8'))
            elif isinstance(value,tuple):total+=sum(sys.getsizeof(v)+(len(v.encode('utf8')) if isinstance(v,str) else 0) for v in value)
    return total


def cached_outlook(store,catalog,now,*,horizon_days,later_limit,missed_review_minutes):
    from freqinout.core.local_net_projection import _item
    if type(store) is not LocalNetStore or type(catalog) is not ResourceCatalogStore:return None
    if any(name in store.__dict__ for name in ('list_schedules','outlook_occurrences','_occurrence_state','_read')):return None
    if any(name in catalog.__dict__ for name in ('frequencies_by_keys','sessions_by_keys')):return None
    path=Path(store.db_path).resolve()
    if path!=Path(catalog.db_path).resolve() or not path.is_file():return None
    identity=_identity(path);monotonic=time.monotonic()
    days=max(1,min(90,int(horizon_days)));later=max(0,min(50,int(later_limit)));review=max(0,min(120,int(missed_review_minutes)))
    row_limit=min(55,max(5,int(later_limit)+5))
    with closing(connect_sqlite_readonly(path)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('BEGIN')
        token=revisions.token(conn)
        if token is None:return None
        key=(str(path),identity,token,days,later,row_limit,review)
        with _LOCK:
            entry=_CACHE.get(key)
            if entry is not None:_CACHE.move_to_end(key)
        if (entry is not None and entry.anchor<=now<entry.until
                and 0<=monotonic-entry.monotonic<_MAX_AGE):
            if _identity(path)!=identity:raise RuntimeError('Local Net database changed during refresh; retry.')
            return _assemble(entry.rows,now,entry.attention,later,review)
        schedules=tuple(LocalNetStore._decode_schedule(r) for r in conn.execute('SELECT * FROM local_net_schedules WHERE enabled=1 ORDER BY CASE WHEN next_occurrence_utc IS NULL THEN 1 ELSE 0 END,next_occurrence_utc,name,local_net_schedule_key LIMIT ?',(MAX_LOCAL_NET_SCHEDULES,)))
        frequencies=_rows(conn,'frequency_resources','frequency_resource_key',(s.frequency_resource_key for s in schedules),ResourceCatalogStore._frequency_from_row)
        sessions=_rows(conn,'net_directory_sessions','net_session_key',(s.net_session_key for s in schedules),ResourceCatalogStore._session_from_row)
        statuses={s.local_net_schedule_key:_resource_status_from_values(s,frequencies.get(s.frequency_resource_key),sessions.get(s.net_session_key)) for s in schedules}
        start=now-timedelta(minutes=review)
        raw=_merge_occurrences(schedules,start,days=days,scan_limit=min(500,max(row_limit,row_limit*4)))
        keys=[r.occurrence_key for r in raw]
        states={}
        if keys:
            states={r[0]:(r[1],r[2]) for r in conn.execute('SELECT occurrence_key,state,operator_note FROM local_net_occurrence_state WHERE occurrence_key IN ('+','.join('?' for _ in keys)+')',keys)}
        selected=[r for r in raw if states.get(r.occurrence_key,('',))[0]!='dismissed'][:row_limit]
        by_key={s.local_net_schedule_key:s for s in schedules}
        rows=tuple(_item(r,by_key[r.local_net_schedule_key],frequencies.get(by_key[r.local_net_schedule_key].frequency_resource_key),statuses[r.local_net_schedule_key],now) for r in selected)
        attention=sum(s.state!='current' for s in statuses.values())
        try:until=_bound(schedules,raw,now,days=days,review_minutes=review)
        except (ValueError,OverflowError):until=now
        if _identity(path)!=identity:raise RuntimeError('Local Net database changed during refresh; retry.')
    result=_assemble(rows,now,attention,later,review)
    retained=_size(rows)
    if until>now and retained<=_MAX_ENTRY_BYTES:
        with _LOCK:
            _CACHE[key]=_Entry(rows,attention,now,until,monotonic,retained);_CACHE.move_to_end(key)
            while len(_CACHE)>_MAX_CONTEXTS or sum(e.bytes for e in _CACHE.values())>_MAX_BYTES:_CACHE.popitem(last=False)
    return result
