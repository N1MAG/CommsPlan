"""Optional derived revision fence for worker-side Local Net outlook caching.

Only existing schema write owners initialize it. Missing/incompatible fences
turn caching off; current source reads remain usable and never repair storage.
"""
import uuid

_TABLE='local_net_projection_revision'
_SOURCES=('local_net_schedules','local_net_occurrence_state','frequency_resources','net_directory_sessions')
_IGNORED={'created_utc','updated_utc'}


def _q(name):return '"'+name.replace('"','""')+'"'


def _specs(conn):
    result={}
    for table in _SOURCES:
        fields={r[1] for r in conn.execute('PRAGMA table_info('+_q(table)+')')}
        if not fields:continue
        for operation in ('INSERT','UPDATE','DELETE'):
            name='local_net_projection_dirty_'+table+'_'+operation.lower()
            when=' WHEN '+' OR '.join('OLD.'+_q(f)+' IS NOT NEW.'+_q(f) for f in sorted(fields-_IGNORED)) if operation=='UPDATE' else ''
            result[name]='CREATE TRIGGER '+name+' AFTER '+operation+' ON '+_q(table)+when+' BEGIN UPDATE '+_TABLE+' SET revision=revision+1 WHERE singleton=1; END'
    return result


def _exists(conn):return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(_TABLE,)).fetchone())


def ensure_schema(conn):
    """Add/refresh only derived cache fences, never source or Settings values."""
    if not all(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(t,)).fetchone() for t in _SOURCES[:2]):return
    specs=_specs(conn)
    fields={r[1] for r in conn.execute('PRAGMA table_info('+_TABLE+')')}
    created=not fields
    if created:
        conn.execute('CREATE TABLE '+_TABLE+'(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL,instance_id TEXT NOT NULL,revision INTEGER NOT NULL)')
        conn.execute('INSERT INTO '+_TABLE+' VALUES(1,1,?,0)',(str(uuid.uuid4()),))
    elif not {'singleton','version','instance_id','revision'}<=fields:
        return  # Future/unknown optimization metadata never blocks source setup.
    else:
        existing=conn.execute('SELECT version FROM '+_TABLE+' WHERE singleton=1').fetchone()
        if existing is None or existing[0]!=1:return
    stored=dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'local_net_projection_dirty_%'"))
    changed=False
    for name,sql in specs.items():
        if stored.get(name)==sql:continue
        if name in stored:conn.execute('DROP TRIGGER '+_q(name))
        conn.execute(sql);changed=True
    if changed and not created:
        # Repair/extension rotates identity so in-memory entries can never
        # reuse a counter that missed an earlier unobserved source mutation.
        conn.execute('UPDATE '+_TABLE+' SET instance_id=?,revision=revision+1 WHERE singleton=1',(str(uuid.uuid4()),))


def token(conn):
    if not _exists(conn):return None
    fields={r[1] for r in conn.execute('PRAGMA table_info('+_TABLE+')')}
    if not {'singleton','version','instance_id','revision'}<=fields:return None
    row=conn.execute('SELECT version,instance_id,revision FROM '+_TABLE+' WHERE singleton=1').fetchone()
    if row is None or row[0]!=1 or not isinstance(row[1],str) or type(row[2]) is not int or row[2]<0:return None
    expected=_specs(conn)
    stored=dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'local_net_projection_dirty_%'"))
    if set(stored)!=set(expected) or any(stored.get(name)!=sql for name,sql in expected.items()):return None
    # Backup API restores rotate SQLite's destination schema cookie, even
    # when the restored source has an earlier/reused derived counter/UUID.
    return (row[1],row[2],conn.execute('PRAGMA schema_version').fetchone()[0])
