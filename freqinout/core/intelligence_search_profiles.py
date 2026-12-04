"""Worker-only named criteria; additive storage in the local traffic database."""
from __future__ import annotations
import hashlib,json,sqlite3,time,uuid
from pathlib import Path
from freqinout.core.intelligence_traffic_filters import normalize_filters
from freqinout.core.report_keywords import parse_keywords


def _profile(value):
    if not isinstance(value,dict):raise ValueError('Invalid search profile.')
    filters=normalize_filters(value.get('filters'))
    if not filters.get('report_mode'):raise ValueError('Choose Intelligence report criteria.')
    period=value.get('period')
    if period not in ('24h','7d','30d','custom','restored'):
        raise ValueError('Choose a time frame before saving a search profile.')
    search=str(value.get('search') or '').strip()
    parse_keywords(search,filters.get('keyword_match','literal'),legacy_literal='keyword_match' not in filters)
    if period in ('24h','7d','30d'):
        filters.pop('start_ts',None);filters.pop('end_ts',None)
    elif 'start_ts' not in filters or 'end_ts' not in filters:
        raise ValueError('Save a complete custom time frame.')
    return {'filters':filters,'search':search,'period':period}


def _records(conn):
    rows=conn.execute('SELECT id,name,profile_json,updated FROM intelligence_search_profiles ORDER BY name_key,id LIMIT 51').fetchall()
    if len(rows)>50:raise ValueError('Search profiles exceed the supported limit of 50.')
    result=[]
    for identity,name,raw,updated in rows:
        if len(raw)>65536:raise ValueError('A saved search profile exceeds the size limit.')
        data=json.loads(raw)
        if data.get('version')!=1:raise ValueError('Unsupported saved search profile version.')
        revision=hashlib.sha256((name+'\0'+raw+'\0'+str(updated)).encode()).hexdigest()
        result.append({'id':identity,'name':name,'profile':_profile(data['profile']),'revision':revision})
    return tuple(result)


def manage_search_profiles(db_path,action='list',*,profile_id='',name='',profile=None,expected_revision=None):
    if action not in ('list','load','save','rename','delete'):raise ValueError('Unsupported search profile action.')
    selected=str(profile_id or '')
    if len(selected)>64:raise ValueError('Invalid search profile identity.')
    if action in ('save','rename'):
        name=str(name).strip()
        if not name or len(name)>80 or any(ord(c)<32 for c in name):raise ValueError('Use a profile name of 1–80 characters.')
    payload=_profile(profile) if action=='save' else None
    if action in ('list','load'):
        from freqinout.core.sqlite_utils import connect_sqlite_readonly
        if not Path(db_path).exists():
            if action=='load':raise ValueError('This search profile no longer exists.')
            return {'profiles':(),'selected_id':''}
        conn=connect_sqlite_readonly(db_path,timeout=.5)
    else:conn=sqlite3.connect(db_path,timeout=.5)
    try:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intelligence_search_profiles'").fetchone()
        if action in ('list','load'):
            records=_records(conn) if exists else ()
            if action=='load' and (not selected or selected not in {r['id'] for r in records}):raise ValueError('This search profile no longer exists.')
            return {'profiles':records,'selected_id':selected if action=='load' else ''}
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS intelligence_search_profiles(id TEXT PRIMARY KEY,name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,profile_json TEXT NOT NULL,updated REAL NOT NULL)')
        records=_records(conn)
        if selected and selected not in {r['id'] for r in records}:raise ValueError('This search profile no longer exists. Reload profiles.')
        if selected and next(r['revision'] for r in records if r['id']==selected)!=expected_revision:
            raise ValueError('This search profile changed in another window. Reload it before saving or deleting.')
        if action in ('save','rename') and any(r['name'].casefold()==name.casefold() and r['id']!=selected for r in records):
            raise ValueError('That profile name already exists. Choose it and Save, or use a different name.')
        if action=='save':
            if not selected and len(records)>=50:raise ValueError('Save at most 50 search profiles.')
            selected=selected or str(uuid.uuid4())
            raw=json.dumps({'version':1,'profile':payload},ensure_ascii=False)
            if len(raw)>65536:raise ValueError('Search profile is too large.')
            conn.execute('INSERT INTO intelligence_search_profiles VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,name_key=excluded.name_key,profile_json=excluded.profile_json,updated=excluded.updated',(selected,name,name.casefold(),raw,time.time()))
        elif action=='rename':
            if not selected:raise ValueError('Select a search profile to rename.')
            conn.execute('UPDATE intelligence_search_profiles SET name=?,name_key=?,updated=? WHERE id=?',(name,name.casefold(),time.time(),selected))
        else:
            if not selected:raise ValueError('Select a search profile to delete.')
            conn.execute('DELETE FROM intelligence_search_profiles WHERE id=?',(selected,));selected=''
        result={'profiles':_records(conn),'selected_id':selected};conn.commit();return result
    except (sqlite3.Error,ValueError,TypeError,KeyError) as exc:
        conn.rollback()
        if isinstance(exc,sqlite3.IntegrityError):raise ValueError('That search profile name already exists.') from exc
        raise
    finally:conn.close()
