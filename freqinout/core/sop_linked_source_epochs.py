"""Derived source generations installed only by explicit linked SOP registration.

Standard SQLite observers keep meaningful edits visible across old writers and
content reversion. They never rewrite source configuration or grant commands.
"""
_TABLES={
    'sop_linked_source_meta':{'singleton','version'},
    'sop_linked_source_epochs':{'kind','source_key','generation'},
    'sop_linked_source_events':{'sequence','kind','source_key','generation','operation','recorded_utc'},
}
_WATCH={
    'schedule':('local_net_schedules','local_net_schedule_key',{'next_occurrence_utc','created_utc','updated_utc'}),
    'occurrence':('local_net_occurrence_state','occurrence_key',{'updated_utc'}),
    'frequency':('frequency_resources','frequency_resource_key',{'created_utc','updated_utc'}),
    'session':('net_directory_sessions','net_session_key',{'created_utc','updated_utc'}),
}


def _error():
    from freqinout.core.sop_content_catalog import CatalogError
    return CatalogError('Linked source generation storage needs compatibility review; existing data was preserved.')


def _q(name):return '"'+name.replace('"','""')+'"'


def _triggers(conn):
    result={}
    for kind,(table,key,ignored) in _WATCH.items():
        fields={r[1] for r in conn.execute('PRAGMA table_info('+_q(table)+')')}
        if key not in fields:raise _error()
        meaningful=sorted(fields-ignored)
        for operation in ('INSERT','UPDATE','DELETE'):
            name='sop_linked_epoch_'+kind+'_'+operation.lower()
            refs=['NEW'] if operation=='INSERT' else ['OLD','NEW'] if operation=='UPDATE' else ['OLD']
            body=[]
            for ref in refs:
                where=f"kind='{kind}' AND source_key={ref}.{_q(key)}"
                if operation=='UPDATE' and ref=='NEW':where+=f' AND OLD.{_q(key)} IS NOT NEW.{_q(key)}'
                body.append('UPDATE sop_linked_source_epochs SET generation=generation+1 WHERE '+where+';')
                body.append("INSERT INTO sop_linked_source_events(kind,source_key,generation,operation,recorded_utc) SELECT kind,source_key,generation,'"+operation.lower()+"',STRFTIME('%Y-%m-%dT%H:%M:%fZ','now') FROM sop_linked_source_epochs WHERE "+where+';')
            when=' WHEN '+' OR '.join(f'OLD.{_q(f)} IS NOT NEW.{_q(f)}' for f in meaningful) if operation=='UPDATE' else ''
            result[name]=f'CREATE TRIGGER {name} AFTER {operation} ON {_q(table)}'+when+' BEGIN '+' '.join(body)+' END'
    for operation in ('UPDATE','DELETE'):
        name='sop_linked_source_events_immutable_'+operation.lower()
        result[name]=f"CREATE TRIGGER {name} BEFORE {operation} ON sop_linked_source_events BEGIN SELECT RAISE(ABORT,'Linked source mutation history is immutable.'); END"
    return result


def schema(conn, *, create=False):
    present={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES.keys()
    if not present and not create:return False
    if present:
        if present!=_TABLES.keys():raise _error()
        for table,fields in _TABLES.items():
            if not fields<={r[1] for r in conn.execute('PRAGMA table_info('+table+')')}:raise _error()
        if conn.execute('SELECT version FROM sop_linked_source_meta WHERE singleton=1').fetchone()!=(1,):raise _error()
        stored=dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        if any(stored.get(name)!=sql for name,sql in _triggers(conn).items()):raise _error()
        return True
    triggers=_triggers(conn)
    conn.execute('CREATE TABLE sop_linked_source_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
    conn.execute('INSERT INTO sop_linked_source_meta VALUES(1,1)')
    conn.execute("CREATE TABLE sop_linked_source_epochs(kind TEXT NOT NULL,source_key TEXT NOT NULL,generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),PRIMARY KEY(kind,source_key))")
    conn.execute('CREATE TABLE sop_linked_source_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,source_key TEXT NOT NULL,generation INTEGER NOT NULL,operation TEXT NOT NULL,recorded_utc TEXT NOT NULL)')
    conn.execute('CREATE INDEX sop_linked_source_event_key ON sop_linked_source_events(kind,source_key,sequence)')
    for sql in triggers.values():conn.execute(sql)
    return True


def values(conn, keys, *, cache=None):
    cache={} if cache is None else cache
    if ('linked_epoch_schema',) not in cache:cache[('linked_epoch_schema',)]=schema(conn)
    if not cache[('linked_epoch_schema',)]:return {kind:0 for kind,key in keys}
    result={}
    for kind,key in keys:
        if kind not in _WATCH or not isinstance(key,str) or not key:raise _error()
        identity=('linked_epoch',kind,key)
        if identity not in cache:
            cache[identity]=conn.execute('SELECT generation FROM sop_linked_source_epochs WHERE kind=? AND source_key=?',(kind,key)).fetchone()
        row=cache[identity]
        if row and (type(row[0]) is not int or row[0]<0):raise _error()
        result[kind]=row[0] if row else 0
    return result


def watch(conn,keys):
    schema(conn,create=True)
    for kind,key in keys:
        if kind not in _WATCH or not isinstance(key,str) or not key:raise _error()
        conn.execute('INSERT INTO sop_linked_source_epochs VALUES(?,?,0) ON CONFLICT(kind,source_key) DO NOTHING',(kind,key))
