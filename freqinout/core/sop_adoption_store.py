"""Reviewed reminder-only procedure ownership, independent of legacy RF plans.

Explicit commands use one nets transaction. Reads never initialize storage.
This store grants no RF/tool/condition authority and does not project duties;
the qualified source/occurrence adapter owns that subsequent boundary.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from freqinout.core import sop_import_service as packages
from freqinout.core import sop_procedure_service as library
from freqinout.core.sop_content_catalog import CatalogError, MAX_BYTES
from freqinout.core.sop_occurrence_model import CalendarError, utc
from freqinout.core.sop_timing import rule_for_action


_TABLES = {
    'sop_adoption_meta': {'singleton', 'version'},
    'sop_adoptions': {'adoption_id', 'category', 'entry_id', 'procedure_id', 'library_revision', 'snapshot_json', 'sha256'},
    'sop_adoption_owners': {'category', 'adoption_id'},
    'sop_adoption_commands': {'request_id', 'intent_json', 'sha256', 'result_json', 'result_sha256'},
    'sop_adoption_events': {'sequence', 'adoption_id', 'kind', 'actor', 'reason', 'recorded_utc'},
}


def _json(value):
    return packages._json(value)


def _hash(value):
    try:
        return hashlib.sha256(_json(value).encode()).hexdigest()
    except (TypeError, ValueError, RecursionError) as exc:
        raise CatalogError('Adoption values must be bounded plain data.') from exc


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or not value.isprintable():
        raise CatalogError(label + ' must be readable text of at most 512 characters.')
    return value.strip()


def _category(value):
    if value not in ('HF', 'LOCAL'):
        raise CatalogError('Choose the HF or Local procedure category.')
    return value


def _at(value):
    try:
        return utc(value if value is not None else datetime.now(timezone.utc)).isoformat()
    except (TypeError, ValueError, OverflowError) as exc:
        raise CatalogError('Use a timezone-aware adoption time.') from exc


def _legacy_category(prefix):
    # Matches SOPManager._normalize_category, including old NULL/alias rows.
    # SQLite's default trim/upper are ASCII-only. Python str.strip additionally
    # accepts these whitespace code points; long-s can uppercase to the S in
    # LOCAL COMMS. Non-text SQLite values normalize to HF in the legacy manager.
    whitespace = '\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680' + ''.join(chr(i) for i in range(0x2000, 0x200b)) + '\u2028\u2029\u202f\u205f\u3000'
    column = prefix + 'category'
    return (f"CASE WHEN typeof({column})='text' AND UPPER(REPLACE(TRIM({column},'{whitespace}'),'ſ','s')) "
            "IN ('LOCAL','LOCAL NET','LOCAL COMMS','LOCAL_COMMS') THEN 'LOCAL' ELSE 'HF' END")


def _legacy_ready(conn):
    return {'id', 'name', 'category', 'active'} <= {r[1] for r in conn.execute('PRAGMA table_info(sop_profiles)')}


def _triggers():
    result = {}
    for event in ('INSERT', 'UPDATE'):
        name = 'sop_adoption_legacy_' + event.lower()
        result[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON sop_profiles '
            "WHEN COALESCE(NEW.active,0) != 0 AND EXISTS (SELECT 1 FROM sop_adoption_owners "
            f"WHERE category=({_legacy_category('NEW.')})) "
            "BEGIN SELECT RAISE(ABORT,'A reminder-only SOP owns this category; deactivate it before activating a legacy SOP.'); END")
        name = 'sop_adoption_owner_' + event.lower()
        result[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON sop_adoption_owners BEGIN '
            "SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM sop_adoptions WHERE adoption_id=NEW.adoption_id AND category=NEW.category) "
            "THEN RAISE(ABORT,'Invalid reminder-only SOP ownership reference.') END; "
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM sop_profiles WHERE COALESCE(active,0) != 0 "
            f"AND ({_legacy_category('')})=NEW.category) "
            "THEN RAISE(ABORT,'An active legacy SOP owns this category.') END; END")
    for table in ('sop_adoptions', 'sop_adoption_commands', 'sop_adoption_events'):
        for event in ('UPDATE', 'DELETE'):
            name = table + '_immutable_' + event.lower()
            result[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON {table} '
                "BEGIN SELECT RAISE(ABORT,'SOP adoption evidence is immutable.'); END")
    return result


def _schema(conn, *, create=False):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES.keys()
    if not present and not create:
        return False
    if present:
        if present != _TABLES.keys():
            raise CatalogError('SOP adoption storage is incomplete; existing records were preserved.')
        for table, fields in _TABLES.items():
            if not fields <= {r[1] for r in conn.execute('PRAGMA table_info(' + table + ')')}:
                raise CatalogError('SOP adoption storage needs a compatible reader.')
        if conn.execute('SELECT version FROM sop_adoption_meta WHERE singleton=1').fetchone() != (1,):
            raise CatalogError('SOP adoption storage needs a compatible reader.')
        stored = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        if any(stored.get(name) != sql for name, sql in _triggers().items()):
            raise CatalogError('SOP ownership protections changed; review compatibility before continuing.')
        if not _legacy_ready(conn):
            raise CatalogError('Legacy SOP compatibility storage needs review.')
        return True
    if not _legacy_ready(conn):
        raise CatalogError('Open SOP Builder to initialize legacy compatibility checks before adoption.')
    conn.execute('CREATE TABLE sop_adoption_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
    conn.execute('INSERT INTO sop_adoption_meta VALUES (1,1)')
    conn.execute("CREATE TABLE sop_adoptions (adoption_id TEXT PRIMARY KEY,category TEXT NOT NULL CHECK(category IN ('HF','LOCAL')),entry_id TEXT NOT NULL,procedure_id TEXT NOT NULL,library_revision INTEGER NOT NULL,snapshot_json TEXT NOT NULL,sha256 TEXT NOT NULL)")
    conn.execute('CREATE INDEX sop_adoptions_source ON sop_adoptions(entry_id,procedure_id,library_revision)')
    conn.execute("CREATE TABLE sop_adoption_owners (category TEXT PRIMARY KEY CHECK(category IN ('HF','LOCAL')),adoption_id TEXT NOT NULL UNIQUE)")
    conn.execute('CREATE TABLE sop_adoption_commands (request_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,sha256 TEXT NOT NULL,result_json TEXT NOT NULL,result_sha256 TEXT NOT NULL)')
    conn.execute("CREATE TABLE sop_adoption_events (sequence INTEGER PRIMARY KEY AUTOINCREMENT,adoption_id TEXT NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('adopted','superseded','deactivated')),actor TEXT NOT NULL,reason TEXT NOT NULL,recorded_utc TEXT NOT NULL)")
    for sql in _triggers().values():
        conn.execute(sql)
    return True


def _decode(encoded, digest):
    if not isinstance(encoded, str) or len(encoded.encode()) > MAX_BYTES * 4:
        raise CatalogError('SOP adoption evidence exceeds supported bounds.')
    if hashlib.sha256(encoded.encode()).hexdigest() != digest:
        raise CatalogError('SOP adoption evidence failed its integrity check.')
    try:
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError('Duplicate evidence key')
                result[key] = value
            return result
        return json.loads(encoded, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, TypeError, RecursionError) as exc:
        raise CatalogError('SOP adoption evidence is unreadable.') from exc


def _selected(model, procedure_id):
    procedure = next((p for p in model['document']['procedures'] if p['procedure_id'] == procedure_id), None)
    if procedure is None:
        raise CatalogError('The selected procedure is no longer in the saved SOP.')
    return procedure, model['setup'][procedure_id]


def _load(conn, adoption_id):
    row = conn.execute('SELECT category,entry_id,procedure_id,library_revision,snapshot_json,sha256 FROM sop_adoptions WHERE adoption_id=?', (adoption_id,)).fetchone()
    if row is None:
        raise CatalogError('Adopted SOP is no longer available.')
    data = _decode(row[4], row[5])
    fields = {'adoption_id','category','entry_id','procedure_id','revision','name','mode','model','applicability','created_utc','actor','reason'}
    if not isinstance(data, dict) or set(data) != fields:
        raise CatalogError('Adopted SOP fields need a compatible reader.')
    if (data['adoption_id'] != adoption_id or tuple(data[k] for k in ('category','entry_id','procedure_id','revision')) != row[:4]
            or data['mode'] != 'reminder_only' or data['applicability'] != 'unresolved'):
        raise CatalogError('Adopted SOP identity does not match its snapshot.')
    packages._uuid(adoption_id); _category(data['category'])
    model = data['model']; library._validated(model)
    procedure, _ = _selected(model, data['procedure_id'])
    if (model['entry_id'] != data['entry_id'] or model['revision'] != data['revision']
            or model['document']['content_version'] != 'working-' + str(data['revision'])
            or procedure['category'] != data['category'] or procedure['name'] != data['name']):
        raise CatalogError('Adopted working revision does not match its snapshot.')
    _text(data['actor'], 'Actor'); _text(data['reason'], 'Reason')
    try:
        if _at(datetime.fromisoformat(data['created_utc'])) != data['created_utc']:
            raise ValueError()
    except (TypeError, ValueError) as exc:
        raise CatalogError('Adoption timestamp is invalid.') from exc
    return data


def _owner(conn, category):
    row = conn.execute('SELECT adoption_id FROM sop_adoption_owners WHERE category=?', (category,)).fetchone()
    return _load(conn, row[0]) if row else None


def _action_setup(procedure, local):
    result = []
    for action in procedure['actions']:
        if action['action_id'] not in local['enabled_actions'] or local['bindings'].get('responsibility') not in action['responsibilities']:
            continue
        reasons = []
        if action['condition_levels'] != 'ALL':
            reasons.append('Conditional duties need reviewed condition evidence; no level is assumed.')
        if action['cadence']['kind'] in {'daily','weekly'}:
            try:
                rule_for_action(action, local['bindings'], revision='review')
            except (CatalogError, CalendarError, ValueError) as exc:
                reasons.append(str(exc))
        if action['cadence']['kind'] == 'linked_occurrence':
            reasons.append('Link an accepted local/net occurrence before generating work.')
        if action.get('route_policy'):
            reasons.append('Recipient and capability review remains separate; no send is authorized.')
        result.append(dict(action_id=action['action_id'], title=action['title'],
            status='needs_review' if reasons else 'guidance', reasons=reasons))
    return result


def _review(conn, entry_id, procedure_id, revision):
    exists = _schema(conn)
    if not library._store(conn):
        raise CatalogError('Save the working SOP before reviewing adoption.')
    model = library._load(conn, entry_id)
    if model['revision'] != revision:
        raise CatalogError('Working SOP changed; reopen its latest revision before adoption.')
    procedure, local = _selected(model, procedure_id)
    category = procedure['category']; owner = _owner(conn, category) if exists else None
    blockers, legacy = [], []
    if not _legacy_ready(conn):
        blockers.append('Open SOP Builder to initialize legacy compatibility checks before adoption.')
    else:
        legacy = [dict(id=row[0], name=row[1]) for row in conn.execute(
            f'SELECT id,name FROM sop_profiles WHERE COALESCE(active,0) != 0 AND ({_legacy_category("")})=? ORDER BY id LIMIT 26', (category,))]
        if legacy:
            blockers.append('An active legacy SOP owns this category. Manage it before adopting another procedure.')
    if 'legacy_review' in model['document']:
        blockers.append('Legacy wording needs a reviewed calendar template before adoption.')
    group_key = 'operating_group' if category == 'HF' else 'local_group'
    if not local['bindings'].get(group_key) or not local['bindings'].get('responsibility'):
        blockers.append('Choose an operating group and responsibility in Local setup before adoption.')
    if owner and (owner['entry_id'], owner['procedure_id']) != (entry_id, procedure_id):
        blockers.append('Another reminder-only procedure owns this category. Deactivate it explicitly before replacing it.')
    result = dict(review_version=1, entry_id=entry_id, procedure_id=procedure_id, revision=revision,
        category=category, name=procedure['name'], library_digest=_hash(model),
        expected_owner_id=owner['adoption_id'] if owner else None, blockers=blockers,
        legacy_owners=legacy[:25], legacy_owners_truncated=len(legacy)>25,
        action_setup=_action_setup(procedure, local), mode='reminder_only', condition_state='unresolved')
    result['review_sha256'] = _hash(result)
    return result


def review_adoption(db_path, entry_id, procedure_id, *, revision):
    packages._uuid(entry_id); packages._uuid(procedure_id)
    if type(revision) is not int or revision < 1:
        raise CatalogError('Choose a saved working revision.')
    if not Path(db_path).is_file():
        raise CatalogError('Save the working SOP before reviewing adoption.')
    with closing(packages._connect(db_path, read_only=True)) as conn:
        # One coherent review snapshot; no schema assurance or data write.
        conn.execute('BEGIN')
        return _review(conn, entry_id, procedure_id, revision)


def _command(request_id, kind, *, actor, reason, now_utc, **values):
    packages._uuid(request_id)
    actor = _text(actor, 'Actor'); reason = _text(reason, 'Reason')
    recorded = _at(now_utc)
    return dict(kind=kind, actor=actor, reason=reason,
        requested_utc=recorded if now_utc is not None else None, **values), recorded


def _replayed(conn, request_id, intent):
    row = conn.execute('SELECT intent_json,sha256,result_json,result_sha256 FROM sop_adoption_commands WHERE request_id=?', (request_id,)).fetchone()
    if row is None:
        return None
    if _decode(row[0], row[1]) != intent:
        raise CatalogError('This adoption request was already used for a different command.')
    return _decode(row[2], row[3])


def _record_command(conn, request_id, intent, result):
    conn.execute('INSERT INTO sop_adoption_commands VALUES (?,?,?,?,?)', (request_id, _json(intent), _hash(intent), _json(result), _hash(result)))


def _event(conn, adoption_id, kind, intent, recorded):
    conn.execute('INSERT INTO sop_adoption_events(adoption_id,kind,actor,reason,recorded_utc) VALUES (?,?,?,?,?)',
        (adoption_id, kind, intent['actor'], intent['reason'], recorded))


def _adoption_intent(review, *, request_id, actor, reason, now_utc=None):
    if not isinstance(review, dict) or type(review.get('review_version')) is not int or review['review_version'] != 1:
        raise CatalogError('Review the saved SOP before adoption.')
    proof = deepcopy(review); claimed = proof.pop('review_sha256', None)
    if _hash(proof) != claimed:
        raise CatalogError('Adoption review changed; review again before committing.')
    for key in ('entry_id','procedure_id'):
        packages._uuid(review.get(key))
    if type(review.get('revision')) is not int or review['revision'] < 1:
        raise CatalogError('Choose a saved working revision.')
    return _command(request_id, 'adopt', actor=actor, reason=reason, now_utc=now_utc, review_sha256=claimed)


def _adopt_conn(conn, review, *, request_id, intent, recorded):
    """Existing adoption owner inside a caller's transaction, never a wrapper commit."""
    if not conn.in_transaction:
        raise CatalogError('Adoption requires its owning transaction.')
    if _schema(conn):
        prior = _replayed(conn, request_id, intent)
        if prior is not None:
            return _load(conn, prior['adoption_id'])
    current = _review(conn, review['entry_id'], review['procedure_id'], review['revision'])
    if current != review:
        raise CatalogError('SOP or category ownership changed; review again before adopting.')
    if current['blockers']:
        raise CatalogError(' '.join(current['blockers']))
    model = library._load(conn, review['entry_id'])
    owner = _owner(conn, review['category']) if _schema(conn) else None
    _schema(conn, create=True)
    if owner and owner['revision'] == review['revision']:
        _record_command(conn, request_id, intent, {'adoption_id':owner['adoption_id']})
        return owner
    adoption_id = str(uuid.uuid4())
    result = dict(adoption_id=adoption_id, category=review['category'], entry_id=review['entry_id'],
        procedure_id=review['procedure_id'], revision=review['revision'], name=review['name'],
        mode='reminder_only', model=model, applicability='unresolved', created_utc=recorded,
        actor=intent['actor'], reason=intent['reason'])
    conn.execute('INSERT INTO sop_adoptions VALUES (?,?,?,?,?,?,?)', (adoption_id, result['category'], result['entry_id'], result['procedure_id'], result['revision'], _json(result), _hash(result)))
    if owner:
        _event(conn, owner['adoption_id'], 'superseded', intent, recorded)
        conn.execute('UPDATE sop_adoption_owners SET adoption_id=? WHERE category=? AND adoption_id=?',
            (adoption_id, result['category'], owner['adoption_id']))
    else:
        conn.execute('INSERT INTO sop_adoption_owners VALUES (?,?)', (result['category'], adoption_id))
    _event(conn, adoption_id, 'adopted', intent, recorded)
    _record_command(conn, request_id, intent, {'adoption_id':adoption_id})
    return result


def adopt(db_path, review, *, request_id, actor, reason, now_utc=None):
    intent, recorded = _adoption_intent(review, request_id=request_id, actor=actor, reason=reason, now_utc=now_utc)
    if not Path(db_path).is_file():
        raise CatalogError('The reviewed SOP is no longer available.')
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return _adopt_conn(conn, review, request_id=request_id, intent=intent, recorded=recorded)


def active_adoptions(db_path):
    if not Path(db_path).is_file():
        return []
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):
            return []
        result = []
        for category, identity in conn.execute('SELECT category,adoption_id FROM sop_adoption_owners ORDER BY category').fetchall():
            data = _load(conn, identity)
            if data['category'] != category:
                raise CatalogError('SOP ownership category needs review.')
            procedure, local = _selected(data['model'], data['procedure_id'])
            result.append({key:deepcopy(data[key]) for key in ('adoption_id','category','entry_id','procedure_id','revision','name','mode','created_utc')}
                | dict(group=local['bindings'].get('operating_group' if category=='HF' else 'local_group'), responsibility=local['bindings'].get('responsibility')))
        return result


def load_adoption(db_path, adoption_id):
    packages._uuid(adoption_id)
    if not Path(db_path).is_file():
        raise CatalogError('Adopted SOP is no longer available.')
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):
            raise CatalogError('No reminder-only SOP has been adopted.')
        return _load(conn, adoption_id)


def deactivate(db_path, category, *, expected_adoption_id, request_id, actor, reason, now_utc=None):
    category = _category(category); packages._uuid(expected_adoption_id)
    intent, recorded = _command(request_id, 'deactivate', actor=actor, reason=reason, now_utc=now_utc,
        category=category, expected_adoption_id=expected_adoption_id)
    if not Path(db_path).is_file():
        raise CatalogError('No reminder-only SOP is active in this category.')
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return _deactivate_conn(conn, category, expected_adoption_id=expected_adoption_id,
                                request_id=request_id, intent=intent, recorded=recorded)


def _deactivate_conn(conn, category, *, expected_adoption_id, request_id, intent, recorded):
    """Preserve the original owner CAS inside the caller's transaction."""
    if not conn.in_transaction:
        raise CatalogError('Deactivation requires its owning transaction.')
    if not _schema(conn):
        raise CatalogError('No reminder-only SOP is active in this category.')
    prior = _replayed(conn, request_id, intent)
    if prior is not None:
        return prior
    owner = _owner(conn, category)
    if owner is None or owner['adoption_id'] != expected_adoption_id:
        raise CatalogError('Category ownership changed; refresh before deactivating.')
    conn.execute('DELETE FROM sop_adoption_owners WHERE category=? AND adoption_id=?', (category, expected_adoption_id))
    _event(conn, expected_adoption_id, 'deactivated', intent, recorded)
    result = dict(category=category, adoption_id=expected_adoption_id, deactivated_utc=recorded)
    _record_command(conn, request_id, intent, result)
    return result
