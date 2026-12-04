"""Explicit station-owned authority policies, separate from portable SOP text.

Saving a policy never accepts a condition, generates a duty or commands a radio.
Source/roster/authentication admission must be fenced by its owning adapter.
"""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import re
import uuid

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_condition_store as facts
from freqinout.core import sop_import_service as packages
from freqinout.core.operator_roles import normalize_operator_role
from freqinout.core.sop_content_catalog import CatalogError

_TABLES = {
    'sop_condition_policy_meta': {'singleton', 'version'},
    'sop_condition_policies': {'scope_key', 'policy_id', 'revision', 'content_json', 'content_sha256'},
    'sop_condition_policy_history': {'policy_id', 'revision', 'content_json', 'content_sha256'},
    'sop_condition_policy_commands': {'request_id', 'intent_json', 'intent_sha256', 'result_json', 'result_sha256'},
}
_FIELDS = {'group', 'region', 'scope_kind', 'name', 'enabled', 'allowed_callsigns', 'allowed_roles', 'require_signed'}
_PRIMARY_KEYS = {
    'sop_condition_policy_meta': ('singleton',),
    'sop_condition_policies': ('scope_key',),
    'sop_condition_policy_history': ('policy_id', 'revision'),
    'sop_condition_policy_commands': ('request_id',),
}


def _error():
    return CatalogError('Condition authority policy storage needs compatibility review; existing data was preserved.')


def _triggers():
    result = {
        f'{table}_immutable_{operation.lower()}':
        f"CREATE TRIGGER {table}_immutable_{operation.lower()} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'Condition authority evidence is immutable.'); END"
        for table in ('sop_condition_policy_history', 'sop_condition_policy_commands')
        for operation in ('UPDATE', 'DELETE')
    }
    result['sop_condition_policy_keep_identity'] = (
        'CREATE TRIGGER sop_condition_policy_keep_identity BEFORE UPDATE OF scope_key,policy_id ON sop_condition_policies '
        'WHEN OLD.scope_key IS NOT NEW.scope_key OR OLD.policy_id IS NOT NEW.policy_id '
        "BEGIN SELECT RAISE(ABORT,'Condition authority policy identity is permanent.'); END"
    )
    result['sop_condition_policy_keep_head'] = (
        'CREATE TRIGGER sop_condition_policy_keep_head BEFORE DELETE ON sop_condition_policies '
        "BEGIN SELECT RAISE(ABORT,'Disable a condition authority policy instead of deleting its history.'); END"
    )
    return result


def _schema(conn, *, create=False):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES.keys()
    if not present:
        if not create:
            return False
        conn.execute('CREATE TABLE sop_condition_policy_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        conn.execute('INSERT INTO sop_condition_policy_meta VALUES(1,1)')
        conn.execute('CREATE TABLE sop_condition_policies(scope_key TEXT PRIMARY KEY,policy_id TEXT NOT NULL UNIQUE,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)')
        conn.execute('CREATE TABLE sop_condition_policy_history(policy_id TEXT NOT NULL,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL,PRIMARY KEY(policy_id,revision))')
        conn.execute('CREATE TABLE sop_condition_policy_commands(request_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,result_json TEXT NOT NULL,result_sha256 TEXT NOT NULL)')
        for statement in _triggers().values():
            conn.execute(statement)
    elif present != _TABLES.keys():
        raise _error()
    for name, columns in _TABLES.items():
        info = conn.execute('PRAGMA table_info(' + name + ')').fetchall()
        primary = tuple(r[1] for r in sorted(info, key=lambda row: row[5]) if r[5])
        if not columns <= {r[1] for r in info} or primary != _PRIMARY_KEYS[name]:
            raise _error()
        for column in info:
            if column[1] not in columns:
                continue
            expected_type = 'INTEGER' if column[1] in {'singleton', 'version', 'revision'} else 'TEXT'
            if column[2].upper() != expected_type:
                raise _error()
    unique = set()
    for index in conn.execute('PRAGMA index_list(sop_condition_policies)'):
        if not index[2] or index[4]:
            continue  # Partial/expression indexes cannot fence all owners.
        quoted = '"' + index[1].replace('"', '""') + '"'
        unique.add(tuple(row[2] for row in conn.execute('PRAGMA index_info(' + quoted + ')')))
    if ('policy_id',) not in unique:
        raise _error()
    if conn.execute('SELECT COUNT(*) FROM sop_condition_policy_meta').fetchone() != (1,):
        raise _error()
    if conn.execute('SELECT version FROM sop_condition_policy_meta WHERE singleton=1').fetchone() != (1,):
        raise _error()
    stored = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    if any(stored.get(name) != sql for name, sql in _triggers().items()):
        raise _error()
    return True


def _document(document):
    if not isinstance(document, dict) or set(document) != _FIELDS:
        raise CatalogError('Review the complete station authority policy; imported SOP roles are not authority.')
    result = deepcopy(document)
    if type(result['enabled']) is not bool or type(result['require_signed']) is not bool:
        raise CatalogError('Choose explicit enabled and signature-required options.')
    scope = facts._scope(result['group'], result['region'], result['scope_kind'])
    from freqinout.core.operating_group_identity import normalize_logical_group_name
    result['group'] = normalize_logical_group_name(result['group'])
    result['region'] = result['region'].strip().upper()
    if (len(result['group']) > 120 or len(result['region']) > 120
            or (result['region'] and not result['region'].isprintable())):
        raise CatalogError('Choose a short readable operating group and region.')
    name = result['name']
    if not isinstance(name, str) or len(name) > 160 or (name and not name.isprintable()):
        raise CatalogError('Choose a short readable policy name.')
    result['name'] = name.strip()
    for field in ('allowed_callsigns', 'allowed_roles'):
        values = result[field]
        if not isinstance(values, list) or len(values) > 200:
            raise CatalogError('Choose at most 200 callsigns or roles per policy.')
        normalized = []
        for value in values:
            if field == 'allowed_roles':
                value = normalize_operator_role(value)
                if not value:
                    raise CatalogError('Choose readable HF roster role names, including custom roles.')
            else:
                if not isinstance(value, str):
                    raise CatalogError('Choose individual HF roster callsigns.')
                value = value.strip().upper()
                if not re.fullmatch(r'[A-Z0-9][A-Z0-9/-]{0,31}', value):
                    raise CatalogError('Choose individual callsigns; group tags belong in the scope.')
            normalized.append(value)
        result[field] = sorted(set(normalized))
    if result['enabled'] and (not result['name'] or not (result['allowed_callsigns'] or result['allowed_roles'])):
        raise CatalogError('Before enabling, name this policy and select allowed callsigns or roles. You can save it disabled.')
    return result, scope


def new_policy(group, *, scope_kind, region=''):
    document = dict(group=group, region=region, scope_kind=scope_kind, name='', enabled=False,
                    allowed_callsigns=[], allowed_roles=[], require_signed=False)
    return _document(document)[0]


def _decode(body, digest):
    record = owners._decode(body, digest)
    if not isinstance(record, dict) or set(record) != {'policy_id', 'scope_key', 'revision', 'document', 'updated_utc', 'actor', 'reason'}:
        raise _error()
    packages._uuid(record['policy_id'])
    if type(record['revision']) is not int or record['revision'] < 1:
        raise _error()
    document, key = _document(record['document'])
    if document != record['document'] or key != record['scope_key']:
        raise _error()
    from freqinout.core.sop_applicability import _instant
    if _instant(record['updated_utc']).isoformat() != record['updated_utc']:
        raise _error()
    owners._text(record['actor'], 'Policy owner')
    owners._text(record['reason'], 'Policy review reason')
    return record


def _load(conn, key):
    row = conn.execute('SELECT policy_id,revision,content_json,content_sha256 FROM sop_condition_policies WHERE scope_key=?', (key,)).fetchone()
    if row is None:
        return None
    record = _decode(row[2], row[3])
    history = conn.execute('SELECT content_json,content_sha256 FROM sop_condition_policy_history WHERE policy_id=? AND revision=?', row[:2]).fetchone()
    latest = conn.execute('SELECT MAX(revision) FROM sop_condition_policy_history WHERE policy_id=?', (row[0],)).fetchone()[0]
    if ((record['policy_id'], record['revision'], record['scope_key']) != (*row[:2], key)
            or history != row[2:] or latest != record['revision']):
        raise _error()
    return record


def load_policy(db_path, group, *, scope_kind, region=''):
    key = facts._scope(group, region, scope_kind)
    if not Path(db_path).is_file():
        return None
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        return _load(conn, key) if _schema(conn) else None


def _review(conn, document, expected_revision):
    canonical, key = _document(document)
    current = _load(conn, key) if conn is not None and _schema(conn) else None
    if type(expected_revision) is not int or expected_revision < 0 or (current['revision'] if current else 0) != expected_revision:
        raise CatalogError('The authority policy changed; retain your draft and refresh before saving.')
    review = dict(review_version=1, scope_key=key, policy_id=current['policy_id'] if current else None,
                  expected_revision=expected_revision, document=canonical,
                  current_sha256=owners._hash(current) if current else None,
                  required_sender_trust=True, national_setter_roles=['S2'], mode='policy_only')
    review['review_sha256'] = owners._hash(review)
    return review


def review_policy(db_path, document, *, expected_revision):
    if not Path(db_path).is_file():
        return _review(None, document, expected_revision)
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        return _review(conn, document, expected_revision)


def _save_intent(reviewed, *, request_id, actor, reason, now_utc=None):
    if not isinstance(reviewed, dict) or type(reviewed.get('review_version')) is not int or reviewed['review_version'] != 1:
        raise CatalogError('Review this authority policy before saving.')
    # A form can continue changing on the UI thread while its worker saves the
    # reviewed command. Keep one immutable intent throughout validation/commit.
    reviewed = deepcopy(reviewed)
    proof = deepcopy(reviewed)
    claimed = proof.pop('review_sha256', None)
    if owners._hash(proof) != claimed:
        raise CatalogError('Authority policy changed; review it again.')
    intent, recorded = owners._command(request_id, 'save_condition_policy', actor=actor, reason=reason,
                                       now_utc=now_utc, review_sha256=claimed)
    return reviewed, intent, recorded


def _save_conn(conn, reviewed, *, request_id, intent, recorded):
    if not conn.in_transaction:
        raise CatalogError('Authority policy Save requires its owning transaction.')
    if _schema(conn):
        previous = conn.execute('SELECT intent_json,intent_sha256,result_json,result_sha256 FROM sop_condition_policy_commands WHERE request_id=?', (request_id,)).fetchone()
        if previous:
            if owners._decode(previous[0], previous[1]) != intent:
                raise CatalogError('This policy request already has different intent.')
            return _decode(previous[2], previous[3])
    if _review(conn, reviewed.get('document'), reviewed.get('expected_revision')) != reviewed:
        raise CatalogError('Authority policy ownership changed; review before saving.')
    _schema(conn, create=True)
    result = dict(policy_id=reviewed['policy_id'] or str(uuid.uuid4()), scope_key=reviewed['scope_key'],
                  revision=reviewed['expected_revision'] + 1, document=reviewed['document'],
                  updated_utc=recorded, actor=intent['actor'], reason=intent['reason'])
    body, digest = owners._json(result), owners._hash(result)
    conn.execute('INSERT INTO sop_condition_policy_history VALUES(?,?,?,?)', (result['policy_id'], result['revision'], body, digest))
    conn.execute('INSERT INTO sop_condition_policies VALUES(?,?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET revision=excluded.revision,content_json=excluded.content_json,content_sha256=excluded.content_sha256',
                 (result['scope_key'], result['policy_id'], result['revision'], body, digest))
    conn.execute('INSERT INTO sop_condition_policy_commands VALUES(?,?,?,?,?)',
                 (request_id, owners._json(intent), owners._hash(intent), body, digest))
    return deepcopy(result)


def save_policy(db_path, reviewed, *, request_id, actor, reason, now_utc=None):
    reviewed, intent, recorded = _save_intent(reviewed, request_id=request_id, actor=actor, reason=reason, now_utc=now_utc)
    if not Path(db_path).is_file():
        raise CatalogError('Initialize the station profile before saving its authority policy.')
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return _save_conn(conn, reviewed, request_id=request_id, intent=intent, recorded=recorded)


def reducer_policy(record):
    """Translate a loaded station record; no roster or source authority is inferred."""
    canonical = _decode(owners._json(record), owners._hash(record))
    result = deepcopy(canonical['document'])
    result.pop('name')
    result.update(policy_id=canonical['policy_id'], revision=str(canonical['revision']),
                  national_setter_roles=['S2'])
    return result


def policy_history(db_path, policy_id, *, after_revision=0, limit=100):
    packages._uuid(policy_id)
    if type(after_revision) is not int or after_revision < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise CatalogError('Choose a bounded authority policy history page.')
    if not Path(db_path).is_file():
        return dict(items=(), next_revision=None)
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):
            return dict(items=(), next_revision=None)
        rows = conn.execute('SELECT revision,content_json,content_sha256 FROM sop_condition_policy_history WHERE policy_id=? AND revision>? ORDER BY revision LIMIT ?',
                            (policy_id, after_revision, limit + 1)).fetchall()
        items = [_decode(row[1], row[2]) for row in rows[:limit]]
        if any(item['policy_id'] != policy_id or item['revision'] != row[0] for item, row in zip(items, rows)):
            raise _error()
        return dict(items=tuple(items), next_revision=rows[limit - 1][0] if len(rows) > limit else None)
