"""Worker-owned review barriers, not condition or execution authority.

Only an explicit review preparation installs watches. Standard SQLite writers,
including older application versions, invalidate meaningful edits and reversions.
Source content, Settings values and unrelated operator work are never rewritten.
"""
import hashlib
import json
import uuid

from freqinout.core.sop_content_catalog import CatalogError


# kind: (table, identity column, meaningful columns). No arbitrary SQL inputs.
SOURCES = {
    'rule': ('kv', 'key', ('value',)),
    'candidate': ('observation_projection', 'observation_id', ('source_family', 'source_ref', 'received_utc', 'from_call', 'provenance_json', 'groups_json')),
    'import': ('js8spotter_import_log', 'imported_id', ('imported_kind',)),
    'source_index': ('intelligence_observation_sources', 'source_ref', ('observation_id',)),
    'bridge': ('observation_projection', 'observation_id', ('source_family', 'source_ref', 'provenance_json')),
    'observation': ('observation_projection', 'observation_id', ('source_family', 'source_ref', 'received_utc', 'from_call', 'provenance_json', 'groups_json')),
    'operator': ('operator_checkins', 'callsign', ('operator_id', 'groups_json',
        'group1', 'group2', 'group3', 'roster_parent_group', 'roster_region', 'group_role', 'trusted')),
    'native': ('spotter_traffic', 'id', ('raw_text', 'decoded_text', 'from_call',
        'to_call', 'utc_str', 'utc_ts', 'relay_via', 'source_radio_id',
        'js8_instance_id', 'source_key', 'ingested_ts', 'form_id', 'spotter_token')),
    'canonical_source': ('message_projection', 'message_id', ('deleted', 'archived', 'inbox_visible', 'intelligence_json')),
    'canonical_manifest': ('message_projection', 'message_id', ('deleted', 'archived', 'inbox_visible', 'intelligence_json')),
    'canonical': ('message_projection', 'message_id', ('deleted', 'archived', 'inbox_visible', 'intelligence_json')),
    'parent': ('message_intelligence_parents', 'parent_id', ('body_complete',
        'is_bulletin', 'source_text', 'parent_revision', 'parser_version', 'policy_version')),
    'item': ('message_intelligence_items', 'parent_id', ('item_id', 'parent_revision',
        'ordinal', 'context_kind', 'context_conflicted', 'data_json')),
    'receipt_ref': ('message_external_refs', 'source_id', ('external_kind', 'external_key', 'message_id', 'metadata_json')),
    'receipt': ('message_external_refs', 'message_id', ('source_id', 'external_kind', 'external_key', 'metadata_json')),
    'link': ('intelligence_receipt_links', 'source_ref', ('parent_id',)),
    'context': ('intelligence_item_context_overrides', 'item_id', ('revision', 'kind', 'reason')),
    'grouping': ('intelligence_segmentation_overrides', 'parent_id', ('revision', 'parent_revision', 'spans_json')),
    'receive': ('spotter_receive_evidence', 'native_id', ('evidence_json', 'evidence_sha256')),
}
_DDL = {
    'sop_authority_epoch_meta': 'CREATE TABLE sop_authority_epoch_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL,instance_id TEXT NOT NULL)',
    'sop_authority_epochs': "CREATE TABLE sop_authority_epochs(kind TEXT NOT NULL,source_key TEXT NOT NULL,generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),PRIMARY KEY(kind,source_key))",
    'sop_authority_epoch_pending': 'CREATE TABLE sop_authority_epoch_pending(kind TEXT NOT NULL,source_key TEXT NOT NULL,source_rowid INTEGER NOT NULL,PRIMARY KEY(kind,source_key,source_rowid))',
    'sop_authority_epoch_guards': 'CREATE TABLE sop_authority_epoch_guards(kind TEXT PRIMARY KEY,signature TEXT NOT NULL)',
}


def _error():
    return CatalogError('Condition source tracking needs review; existing source data was preserved.')


def _database(db):
    if db not in ('main', 'authority_settings'):
        raise _error()
    return db


def _q(value):
    return '"' + value.replace('"', '""') + '"'


def _key(kind, value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or not value.isprintable() or len(value.encode('utf8')) > 512):
        raise _error()
    return value.upper() if kind == 'operator' else value


def _bindings(bindings, db):
    _database(db)
    result = set()
    for index, row in enumerate(bindings):
        if index >= 32:
            raise _error()
        if (not isinstance(row, (tuple, list)) or len(row) != 2
                or not isinstance(row[0], str) or row[0] not in SOURCES
                or (row[0] == 'rule') != (db == 'authority_settings')):
            raise _error()
        kind, key = row
        if kind == 'rule' and key != 'condition_alert_rules':
            raise _error()
        result.add((kind, _key(kind, key)))
        if len(result) > 32:
            raise _error()
    if not result:
        raise _error()
    return sorted(result)


def _identity(kind, ref):
    if kind == 'receipt_ref':
        return 'json_array(' + ','.join(ref + '.' + _q(k) for k in ('source_id', 'external_kind', 'external_key')) + ')'
    column = SOURCES[kind][1]
    value = 'CAST(' + ref + '.' + _q(column) + ' AS TEXT)'
    return 'UPPER(TRIM(' + value + '))' if kind == 'operator' else value


def _semantic_json(ref, field, paths, *, limit=65536, ignored_paths=()):
    value = ref + '.' + _q(field)
    extracted = ('json_remove(' + value + ',' + ','.join("'" + path + "'" for path in ignored_paths) + ')'
                 if ignored_paths else value)
    values = []
    for path in paths:
        values += ["json_type(" + extracted + ", '" + path + "')", "json_extract(" + extracted + ", '" + path + "')"]
    expected = 'array' if field == 'groups_json' else 'object'
    valid = "json_type(" + value + ")='" + expected + "'"
    if field == 'groups_json':
        valid += ' AND json_array_length(' + value + ') BETWEEN 1 AND 200'
    # Python's strict decoder rejects duplicate keys at every depth. SQLite's
    # json_extract silently accepts them, so ambiguous JSON must use raw identity.
    valid += (' AND NOT EXISTS(SELECT 1 FROM json_tree(' + value
              + ') WHERE parent IS NOT NULL GROUP BY parent,key HAVING COUNT(*)>1)')
    valid += (' AND NOT EXISTS(SELECT 1 FROM json_tree(' + value
              + ") WHERE type='real' AND (atom>1.7976931348623157e308 OR atom< -1.7976931348623157e308))")
    # The source decoder has a finite Python nesting limit. Conservatively use
    # raw identity for deeply nested metadata rather than revive a failed read.
    valid += (' AND NOT EXISTS(SELECT 1 FROM json_tree(' + value
              + ") WHERE LENGTH(fullkey)-LENGTH(REPLACE(fullkey,'.',''))+LENGTH(fullkey)-LENGTH(REPLACE(fullkey,'[',''))>64)")
    return ('CASE WHEN TYPEOF(' + value + ")='text' AND LENGTH(CAST(" + value
            + ' AS BLOB))<=' + str(limit) + ' THEN CASE WHEN json_valid(' + value
            + ') THEN CASE WHEN ' + valid + ' THEN json_array(' + ','.join(values)
            + ') ELSE ' + value + ' END ELSE ' + value + ' END ELSE ' + value + ' END')


def _changed(kind, field):
    if kind == 'canonical_manifest' and field == 'intelligence_json':
        # Preparation order fences stale publishers, not source authority.
        # Validate original JSON before ignoring just this bookkeeping leaf.
        return (_semantic_json('OLD', field, ['$.items_v1'], limit=8388608, ignored_paths=('$.items_v1.prepared_order_ns',)) + ' IS NOT '
                + _semantic_json('NEW', field, ['$.items_v1'], limit=8388608, ignored_paths=('$.items_v1.prepared_order_ns',)))
    if kind == 'canonical_source' and field == 'intelligence_json':
        return (_semantic_json('OLD', field, ['$.items_v1'], limit=8388608) + ' IS NOT '
                + _semantic_json('NEW', field, ['$.items_v1'], limit=8388608))
    if kind == 'bridge' and field == 'provenance_json':
        paths = ['$.body_complete', '$.item_start', '$.item_end', '$.parent_revision']
        return (_semantic_json('OLD', field, paths, limit=2097152) + ' IS NOT '
                + _semantic_json('NEW', field, paths, limit=2097152))
    if kind == 'candidate' and field in ('provenance_json', 'groups_json'):
        paths = (['$[0]'] if field == 'groups_json' else
                 ['$.source_type', '$.source_ref', '$.rule_id', '$.condition_level', '$.matched_text', '$.scope'])
        return _semantic_json('OLD', field, paths) + ' IS NOT ' + _semantic_json('NEW', field, paths)
    return 'OLD.' + _q(field) + ' IS NOT NEW.' + _q(field)


def _triggers(kind, unique_keys):
    table, key, fields = SOURCES[kind]
    # Preserve displaced keys before REPLACE's implicit deletion. SQLite does
    # not fire DELETE triggers with the normal recursive_triggers=OFF setting.
    # Scratch candidates are applied only AFTER a successful INSERT; IGNORE and
    # no-op UPSERT must not invalidate a source. A later INSERT replaces scratch.
    conflicts = []
    for columns in unique_keys:
        conflicts.append('(' + ' AND '.join('prior.' + _q(column) + ' COLLATE ' + _q(collation)
            + '=NEW.' + _q(column) for column, collation in columns) + ')')
    old_identity = _identity(kind, 'prior')
    before = 'sop_authority_epoch_' + kind + '_before_insert'
    result = {before: 'CREATE TRIGGER ' + before + ' BEFORE INSERT ON ' + _q(table)
        + ' BEGIN DELETE FROM sop_authority_epoch_pending WHERE kind=\'' + kind + "'; "
        + 'INSERT OR IGNORE INTO sop_authority_epoch_pending SELECT e.kind,e.source_key,prior.rowid FROM '
        + _q(table) + ' prior JOIN sop_authority_epochs e ON e.kind=\'' + kind
        + "' AND e.source_key=" + old_identity + ' WHERE ' + old_identity + ' IS NOT '
        + _identity(kind, 'NEW') + ' AND (' + ' OR '.join(conflicts) + '); END'}
    for operation in ('INSERT', 'UPDATE', 'DELETE'):
        name = 'sop_authority_epoch_' + kind + '_' + operation.lower()
        refs = ['NEW'] if operation == 'INSERT' else ['OLD'] if operation == 'DELETE' else ['OLD', 'NEW']
        body = []
        if operation == 'INSERT':
            body.append("UPDATE sop_authority_epochs SET generation=CASE WHEN generation<9223372036854775806 THEN generation+1 ELSE 9223372036854775807 END WHERE kind='" + kind
                + "' AND source_key IN (SELECT p.source_key FROM sop_authority_epoch_pending p WHERE p.kind='" + kind
                + "' AND NOT EXISTS(SELECT 1 FROM " + _q(table) + ' prior WHERE prior.rowid=p.source_rowid AND '
                + old_identity + '=p.source_key));')
            body.append("DELETE FROM sop_authority_epoch_pending WHERE kind='" + kind + "';")
        for ref in refs:
            where = "kind='" + kind + "' AND source_key=" + _identity(kind, ref)
            if operation == 'UPDATE' and ref == 'NEW':
                where += ' AND ' + _identity(kind, 'OLD') + ' IS NOT ' + _identity(kind, 'NEW')
            body.append('UPDATE sop_authority_epochs SET generation=CASE WHEN generation<9223372036854775806 THEN generation+1 ELSE 9223372036854775807 END WHERE ' + where + ';')
        when = ''
        if operation == 'UPDATE':
            watched = "EXISTS(SELECT 1 FROM sop_authority_epochs WHERE kind='" + kind + "' AND source_key IN (" + _identity(kind, 'OLD') + ',' + _identity(kind, 'NEW') + '))'
            when = ' WHEN CASE WHEN ' + watched + ' THEN (' + ' OR '.join(_changed(kind, f) for f in (key, *fields)) + ') ELSE 0 END'
        result[name] = 'CREATE TRIGGER ' + name + ' AFTER ' + operation + ' ON ' + _q(table) + when + ' BEGIN ' + ' '.join(body) + ' END'
    return result


def _unique_keys(conn, kind, db):
    table = SOURCES[kind][0]
    info = conn.execute('PRAGMA ' + _q(db) + '.table_info(' + _q(table) + ')').fetchall()
    columns = {row[1] for row in info}
    if {'rowid', '_rowid_', 'oid'} & {name.lower() for name in columns}:
        raise _error()
    conn.execute('SELECT rowid FROM ' + _q(db) + '.' + _q(table) + ' LIMIT 0')
    keys = set()
    primary = tuple((row[1], 'BINARY') for row in sorted(info, key=lambda r: r[5]) if row[5])
    # A non-integer primary key also has an autoindex with its real collations.
    if len(primary) == 1 and any(r[1] == primary[0][0] and r[2].upper() == 'INTEGER' for r in info):
        keys.add(primary)
    indexes = conn.execute('PRAGMA ' + _q(db) + '.index_list(' + _q(table) + ')').fetchall()
    for index in indexes:
        if not index[2]:
            continue
        if index[4] or len(keys) >= 32:
            raise _error()
        fields = conn.execute('PRAGMA ' + _q(db) + '.index_xinfo(' + _q(index[1]) + ')').fetchall()
        key = tuple((r[2], r[4]) for r in fields if r[5])
        if not key or len(key) > 32 or any(c not in columns or col not in ('BINARY', 'NOCASE', 'RTRIM') for c, col in key):
            raise _error()
        keys.add(key)
    if not keys:
        # Nonunique source tables still need key update/delete watches, but no
        # unique collision can displace a different source key on INSERT.
        keys.add(((SOURCES[kind][1], 'BINARY'),))
    return sorted(keys)


def _schema(conn, db, *, create=False):
    master = _q(db) + '.sqlite_master'
    query = 'SELECT name,CASE WHEN LENGTH(CAST(sql AS BLOB))<=4096 THEN sql END FROM ' + master + " WHERE type='table' AND name IN (" + ','.join('?' for _ in _DDL) + ')'
    present = dict(conn.execute(query, tuple(_DDL)))
    found = set(present) & _DDL.keys()
    if not found:
        if not create:
            raise _error()
        for name, sql in _DDL.items():
            conn.execute(sql.replace('CREATE TABLE ', 'CREATE TABLE ' + _q(db) + '.', 1))
        conn.execute('INSERT INTO ' + _q(db) + '.sop_authority_epoch_meta VALUES(1,1,?)', (str(uuid.uuid4()),))
        present = dict(conn.execute(query, tuple(_DDL)))
    elif found != _DDL.keys():
        raise _error()
    if any(present.get(name) != sql for name, sql in _DDL.items()):
        raise _error()
    rows = conn.execute('SELECT singleton,version,CASE WHEN LENGTH(CAST(instance_id AS BLOB))=36 THEN instance_id END FROM ' + _q(db) + '.sop_authority_epoch_meta LIMIT 2').fetchall()
    try:
        valid = (len(rows) == 1 and type(rows[0][0]) is int and rows[0][0] == 1
                 and type(rows[0][1]) is int and rows[0][1] == 1
                 and str(uuid.UUID(rows[0][2])) == rows[0][2])
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise _error()
    return rows[0][2]


def _guard(conn, kind, db, *, create=False):
    table, key, fields = SOURCES[kind]
    columns = {r[1] for r in conn.execute('PRAGMA ' + _q(db) + '.table_info(' + _q(table) + ')')}
    if not {key, *fields} <= columns:
        raise _error()
    guards = conn.execute('SELECT CASE WHEN LENGTH(CAST(signature AS BLOB))=64 THEN signature END FROM ' + _q(db) + '.sop_authority_epoch_guards WHERE kind=? LIMIT 2', (kind,)).fetchall()
    definitions = _triggers(kind, _unique_keys(conn, kind, db))
    signature = hashlib.sha256(json.dumps(definitions, sort_keys=True).encode()).hexdigest()
    query = 'SELECT name,CASE WHEN LENGTH(CAST(sql AS BLOB))<=65536 THEN sql END FROM ' + _q(db) + ".sqlite_master WHERE type='trigger' AND name IN (" + ','.join('?' for _ in definitions) + ')'
    stored = dict(conn.execute(query, tuple(definitions)))
    if not guards and create:
        # Unexpected existing trigger names are a compatibility problem, not a repair.
        if any(name in stored for name in definitions):
            raise _error()
        for sql in definitions.values():
            conn.execute(sql.replace('CREATE TRIGGER ', 'CREATE TRIGGER ' + _q(db) + '.', 1))
        conn.execute('INSERT INTO ' + _q(db) + '.sop_authority_epoch_guards VALUES(?,?)', (kind, signature))
        stored = dict(conn.execute(query, tuple(definitions)))
        guards = [(signature,)]
    if len(guards) != 1 or guards[0][0] != signature or any(stored.get(name) != sql for name, sql in definitions.items()):
        raise _error()


def watch(conn, bindings, *, db='main'):
    """Install explicit derived watches inside a caller-owned transaction only."""
    selected = _bindings(bindings, db)
    if not conn.in_transaction:
        raise _error()
    _schema(conn, db, create=True)
    for kind in sorted({kind for kind, _ in selected}):
        _guard(conn, kind, db, create=True)
    for kind, key in selected:
        conn.execute('INSERT INTO ' + _q(db) + '.sop_authority_epochs VALUES(?,?,0) ON CONFLICT(kind,source_key) DO NOTHING', (kind, key))
    return read(conn, selected, db=db)


def read(conn, bindings, *, db='main'):
    """No DDL or repair; missing/changed guards cannot supply a valid proof."""
    selected = _bindings(bindings, db)
    instance = _schema(conn, db)
    for kind in sorted({kind for kind, _ in selected}):
        _guard(conn, kind, db)
    values = []
    for kind, key in selected:
        rows = conn.execute('SELECT generation FROM ' + _q(db) + '.sop_authority_epochs WHERE kind=? AND source_key=? LIMIT 2', (kind, key)).fetchall()
        if len(rows) != 1 or type(rows[0][0]) is not int or not 0 <= rows[0][0] < 9223372036854775807:
            raise _error()
        values.append([kind, key, rows[0][0]])
    return dict(instance_id=instance, schema_cookie=conn.execute('PRAGMA ' + _q(db) + '.schema_version').fetchone()[0], epochs=values)
