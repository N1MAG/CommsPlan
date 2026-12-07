"""Explicit source updates create inactive copies; existing SOP ownership is untouched.

Worker-only reads/commits and pure bounded resolution share one comparison model.
A digest detects stale content; it is not sender trust or execution authority.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import uuid

from freqinout.core import sop_condition_admission as profiles
from freqinout.core import sop_import_service as packages
from freqinout.core import sop_procedure_service as library
from freqinout.core.sop_content_catalog import CatalogError, MAX_BYTES
from freqinout.core.sop_occurrence_model import utc
from freqinout.core.sop_timing import prepare_calendar_document

MAX_CHANGES = 1000
MAX_REVIEW_BYTES = 16 * 1024 * 1024
_MISSING = object()
_FORMAT = 'commsplan.sop.source-update'
_TABLES = {
    'sop_update_meta': {'singleton', 'version'},
    'sop_update_commands': {'request_id', 'intent_json', 'intent_sha256', 'result_json', 'result_sha256'},
    'sop_update_lineage': {'entry_id', 'lineage_json', 'lineage_sha256'},
}


def _plain(value):
    try:
        encoded = packages._json(value).encode('utf-8')
        if len(encoded) > MAX_REVIEW_BYTES:
            raise CatalogError('Source review is too large; use a smaller procedure package.')
        return json.loads(encoded)
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise CatalogError('Source review must contain bounded plain data.') from exc


def _hash(value):
    return hashlib.sha256(packages._json(value).encode('utf-8')).hexdigest()


def _copy(value):
    return _MISSING if value is _MISSING else deepcopy(value)


def _equal(left, right):
    if left is _MISSING or right is _MISSING:
        return left is right
    return packages._json(left) == packages._json(right)


def _display(value):
    return {'present': False} if value is _MISSING else {'present': True, 'value': deepcopy(value)}


def _content(document):
    result = deepcopy(document)
    for key in ('package_id', 'content_version'):
        result.pop(key)
    return result


class _Comparison:
    def __init__(self, model, incoming, choices):
        self.model, self.incoming, self.choices = model, incoming, choices
        self.rows, self.unresolved = [], []
        self.names = {}
        for document in (model['document'], incoming):
            for procedure in document['procedures']:
                self.names[procedure['procedure_id']] = procedure['name']
                self.names.update((action['action_id'], action['title']) for action in procedure['actions'])
        self.used_bindings = {key for setup in model['setup'].values() for key in setup['bindings']}

    def _impact(self, path, local, updated):
        if updated is _MISSING and local is not _MISSING:
            if len(path) == 2 and path[0] == 'procedures':
                setup = self.model['setup'].get(path[1], {})
                if setup.get('bindings') or setup.get('enabled_actions'):
                    return 'Removing this procedure also removes its local setup from the new copy.'
            if len(path) == 4 and path[0] == 'procedures' and path[2] == 'actions':
                if path[3] in self.model['setup'].get(path[1], {}).get('enabled_actions', []):
                    return 'This action is enabled locally; review its removal explicitly.'
        if len(path) >= 2 and path[0] == 'binding_definitions' and path[1] in self.used_bindings:
            if len(path) == 2 or path[-1] in {'type', 'values', 'min_items', 'max_items'}:
                return 'This definition has a saved local value; review its meaning before retaining it.'
        return ''

    def pick(self, base, local, updated, path, *, required_reason=''):
        if _equal(base, local) and _equal(local, updated) and not required_reason:
            return _copy(local)
        auto = ('current' if _equal(local, updated) or _equal(base, updated)
                else 'update' if _equal(base, local) else None)
        why = required_reason or self._impact(path, local, updated)
        required = auto is None or bool(why)
        key = _hash(list(path))
        choice = self.choices.get(key, auto if not required else None)
        if choice is None:
            self.unresolved.append(key)
        label = ' / '.join(self.names.get(part, part.replace('_', ' ').replace('$order', 'order')) for part in path)
        self.rows.append(dict(change_id=key, path=list(path), label=label,
            base=_display(base), current=_display(local), updated=_display(updated),
            required=required, default=auto, choice=choice,
            why=why or ('Both the source and local wording changed.' if auto is None
                        else 'Local edits are retained.' if auto == 'current' else 'The source changed this value.')))
        if len(self.rows) > MAX_CHANGES:
            raise CatalogError('Too many source changes to review safely; use a smaller package.')
        return _copy(updated if choice == 'update' else local)

    def merge(self, base, local, updated, path=()):
        values = (base, local, updated)
        if all(isinstance(value, dict) for value in values):
            result = {}
            for key in sorted(set(base) | set(local) | set(updated)):
                value = self.merge(base.get(key, _MISSING), local.get(key, _MISSING),
                                   updated.get(key, _MISSING), (*path, key))
                if value is not _MISSING:
                    result[key] = value
            return result
        identity = ('procedure_id' if path == ('procedures',) else
                    'action_id' if len(path) == 3 and path[0] == 'procedures' and path[2] == 'actions' else None)
        if identity and all(isinstance(value, list) for value in values):
            maps = [{item[identity]: item for item in value} for value in values]
            orders = [[item[identity] for item in value] for value in values]
            order = self.pick(*orders, (*path, '$order'))
            merged = self.merge(*maps, path)
            # An order decision cannot implicitly discard independently retained
            # additions. Each removal still owns its own explicit comparison.
            order = list(dict.fromkeys([*order, *orders[1], *orders[2], *merged]))
            return [merged[key] for key in order if key in merged]
        return self.pick(base, local, updated, path)

    def setup(self, document):
        values = {pid: deepcopy(setup['bindings']) for pid, setup in self.model['setup'].items()}
        incoming_procedures = {item['procedure_id']: item for item in self.incoming['procedures']}
        for pid, bindings in values.items():
            incoming_procedure = incoming_procedures.get(pid)
            if incoming_procedure is None:
                continue  # Whole-procedure removal already owns this decision.
            for key, value in list(bindings.items()):
                updated_definition = self.incoming['binding_definitions'].get(key)
                current_definition = self.model['document']['binding_definitions'][key]
                invalid = key not in incoming_procedure['binding_keys'] or updated_definition is None
                if not invalid:
                    try:
                        library._binding(value, updated_definition)
                    except CatalogError:
                        invalid = True
                    invalid |= updated_definition['type'] != current_definition['type']
                    invalid |= key == 'responsibility' and value not in incoming_procedure['responsibilities']
                if invalid:
                    chosen = self.pick(value, value, _MISSING, ('setup', pid, 'bindings', key),
                        required_reason='Review this local value: keep it only with a compatible definition, or remove it from the new copy.')
                    if chosen is _MISSING:
                        bindings.pop(key)
        result = {}
        for procedure in document['procedures']:
            pid = procedure['procedure_id']
            actions = [action['action_id'] for action in procedure['actions']]
            old = self.model['setup'].get(pid)
            result[pid] = dict(bindings=values.get(pid, {}),
                enabled_actions=actions if old is None else [key for key in old['enabled_actions'] if key in actions])
        return result


def _plan(model, incoming_json, choices):
    model = _plain(model)
    current, local_setup, source = library._validated(model)
    incoming = packages.preview_import(incoming_json)
    original, updated = source.document(), incoming.document()
    if original['package_id'] != updated['package_id']:
        raise CatalogError('Choose an updated version of this exact source package, not a same-name procedure.')
    same = source.content_sha256 == incoming.content_sha256
    if same:
        if choices:
            raise CatalogError('This source is unchanged; no source-update decisions apply.')
        return dict(state='unchanged', changes=[], blockers=[], document=current.document(),
                    setup=local_setup, requirements=library.readiness(current.document(), local_setup))
    if not same and original['content_version'] == updated['content_version']:
        raise CatalogError('The source version is unchanged but its content differs; obtain a distinct reviewed version.')
    comparison = _Comparison(model, prepare_calendar_document(updated), choices)
    document = comparison.merge(_content(prepare_calendar_document(original)),
                                _content(current.document()), _content(comparison.incoming))
    document.update(package_id=current.document()['package_id'], content_version=current.document()['content_version'])
    setup = comparison.setup(document)
    unknown = set(choices) - {row['change_id'] for row in comparison.rows}
    if unknown:
        raise CatalogError('Source decisions no longer match this comparison; compare again.')
    blockers = []
    if comparison.unresolved:
        blockers.append('Resolve every required source and local-setup decision before creating the new procedure.')
    else:
        candidate = dict(model, document=document, setup=setup,
                         source_json=incoming.document_json, source_sha256=incoming.content_sha256)
        try:
            checked, setup, _ = library._validated(candidate)
            document = checked.document()
        except CatalogError as exc:
            blockers.append(str(exc))
    return dict(state='unchanged' if same else 'needs_review' if blockers else 'ready',
        changes=comparison.rows, blockers=blockers, document=document, setup=setup,
        requirements=library.readiness(document, setup) if not blockers else [])


def _bounded_library(conn, entry_id):
    if not library._store(conn):
        raise CatalogError('Save this procedure before reviewing a source update.')
    row = conn.execute('SELECT LENGTH(CAST(document_json AS BLOB)), LENGTH(CAST(setup_json AS BLOB)), '
        'LENGTH(CAST(source_json AS BLOB)) FROM sop_library_revisions r JOIN sop_library_entries e '
        'ON e.entry_id=r.entry_id AND e.head_revision=r.revision WHERE e.entry_id=?', (entry_id,)).fetchone()
    if row is None or any(value is None or value > MAX_BYTES for value in row):
        raise CatalogError('Saved procedure is missing or exceeds its bounded content size.')
    return library._load(conn, entry_id)


def _review_conn(conn, identity, model, incoming, recorded):
    _schema(conn)
    model = _plain(model)
    library._validated(model)
    if model['entry_id'] is None:
        raise CatalogError('Save this procedure before reviewing a source update.')
    saved = _bounded_library(conn, model['entry_id'])
    if (model['revision'] != saved['revision'] or model['source_json'] != saved['source_json']
            or model['source_sha256'] != saved['source_sha256']
            or model['document']['package_id'] != saved['document']['package_id']):
        raise CatalogError('The saved head or original source changed; retain your draft and compare again.')
    checked = packages.preview_import(incoming)
    plan = _plan(model, checked.document_json, {})
    review = dict(format=_FORMAT, version=1, profile_identity=identity, reviewed_utc=recorded,
        model=model, model_sha256=_hash(model), saved_sha256=_hash(saved),
        incoming_json=checked.document_json, incoming_sha256=checked.content_sha256,
        source_version=packages.preview_import(saved['source_json']).document()['content_version'],
        incoming_version=checked.document()['content_version'], changes=plan['changes'], state=plan['state'])
    review['review_sha256'] = _hash(review)
    return _plain(review)


def review_update(db, settings, model, incoming, *, now_utc=None):
    recorded = utc(now_utc or datetime.now(timezone.utc)).isoformat()
    with profiles._connection(db, settings) as (conn, identity):
        return _review_conn(conn, identity, model, incoming, recorded)


def _checked(reviewed, choices):
    review = _plain(reviewed)
    required = {'format', 'version', 'profile_identity', 'reviewed_utc', 'model', 'model_sha256',
                'saved_sha256', 'incoming_json', 'incoming_sha256', 'source_version',
                'incoming_version', 'changes', 'state', 'review_sha256'}
    if not isinstance(review, dict) or set(review) != required or review['format'] != _FORMAT or type(review['version']) is not int or review['version'] != 1:
        raise CatalogError('Source review needs a compatible reader.')
    digest = review.pop('review_sha256')
    if _hash(review) != digest or _hash(review['model']) != review['model_sha256']:
        raise CatalogError('Source review changed; compare again before creating a procedure.')
    review['review_sha256'] = digest
    if not isinstance(choices, dict) or len(choices) > MAX_CHANGES or any(
            not isinstance(key, str) or value not in ('current', 'update') for key, value in choices.items()):
        raise CatalogError('Choose Keep current or Use update for each source decision.')
    return review, dict(choices)


def resolve_update(reviewed, choices):
    review, choices = _checked(reviewed, choices)
    return _plan(review['model'], review['incoming_json'], choices)


def _schema(conn, *, create=False):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES.keys()
    if present:
        if present != _TABLES.keys() or any(not fields <= {row[1] for row in conn.execute('PRAGMA table_info('+table+')')}
                                          for table, fields in _TABLES.items()):
            raise CatalogError('Source-update history is incomplete; existing records were preserved.')
        if conn.execute('SELECT singleton,version FROM sop_update_meta LIMIT 2').fetchall() != [(1, 1)]:
            raise CatalogError('Source-update history needs a compatible reader.')
        return True
    if create:
        conn.execute('CREATE TABLE sop_update_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        conn.execute('INSERT INTO sop_update_meta VALUES (1,1)')
        conn.execute('CREATE TABLE sop_update_commands (request_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,result_json TEXT NOT NULL,result_sha256 TEXT NOT NULL)')
        conn.execute('CREATE TABLE sop_update_lineage (entry_id TEXT PRIMARY KEY,lineage_json TEXT NOT NULL,lineage_sha256 TEXT NOT NULL)')
    return False


def _stored_json(conn, table, key, value, names, *, revision=None):
    # Fixed internal table/key/column names only; lengths are checked before fetch.
    where = ' FROM '+table+' WHERE '+key+'=?'+(' AND revision=?' if revision is not None else '')
    arguments = (value,) if revision is None else (value, revision)
    lengths = conn.execute('SELECT '+','.join('LENGTH(CAST('+name+' AS BLOB))' for name in names)+where, arguments).fetchone()
    if lengths is None:
        return None
    if any(length is None or length > MAX_BYTES for length in lengths):
        raise CatalogError('Source-update receipt exceeds its integrity bounds.')
    return conn.execute('SELECT '+','.join(names)+where, arguments).fetchone()


def _created(conn, result):
    if (not isinstance(result, dict) or set(result) != {'entry_id', 'revision', 'content_sha256', 'setup_sha256', 'source_sha256'}
            or type(result['revision']) is not int or result['revision'] != 1):
        raise CatalogError('The source-update result is incomplete.')
    entry_id = result['entry_id']
    packages._uuid(entry_id)
    head = conn.execute('SELECT package_id,head_revision FROM sop_library_entries WHERE entry_id=?', (entry_id,)).fetchone()
    row = _stored_json(conn, 'sop_library_revisions', 'entry_id', entry_id,
        ('revision', 'document_json', 'content_sha256', 'setup_json', 'source_json', 'source_sha256', 'setup_sha256'), revision=1)
    # Source updates always create revision one. Later edits to its head remain
    # untouched; the receipt refers to that exact original created revision.
    if row is None or row[0] != 1 or head is None or type(head[1]) is not int or head[1] < 1:
        raise CatalogError('The created procedure no longer matches its source-update receipt.')
    model = dict(entry_id=entry_id, revision=1, document=packages.preview_import(row[1]).document(), setup=packages.decode_json(row[3]),
                 source_json=row[4], source_sha256=row[5])
    checked, setup, source = library._validated(model)
    if (checked.document()['package_id'] != head[0] or checked.content_sha256 != row[2]
            or hashlib.sha256(row[3].encode('utf-8')).hexdigest() != row[6] or _hash(setup) != row[6]
            or result != dict(entry_id=entry_id, revision=1, content_sha256=row[2], setup_sha256=row[6], source_sha256=source.content_sha256)):
        raise CatalogError('The created procedure failed its source-update integrity check.')
    return dict(entry_id=entry_id, revision=1, model=model, mode='inactive', commandable=False)


def _receipt_json(raw, digest):
    value = packages.decode_json(raw)
    if not isinstance(value, dict) or _hash(value) != digest:
        raise CatalogError('Source-update receipt failed its integrity check.')
    return value


def _replay(conn, review, choices, current_model, request_id):
    intent = dict(version=1, review_sha256=review['review_sha256'], choices=choices)
    if not _schema(conn):
        return None
    prior = _stored_json(conn, 'sop_update_commands', 'request_id', request_id,
                         ('intent_json', 'intent_sha256', 'result_json', 'result_sha256'))
    if prior:
        _receipt_json(prior[0], prior[1])
        result = _receipt_json(prior[2], prior[3])
        if prior[0] != packages._json(intent):
            raise CatalogError('This source-update request was already used for different decisions.')
        if 'entry_id' not in result:
            raise CatalogError('Source-update receipt has no created procedure identity.')
        packages._uuid(result['entry_id'])
        lineage = _stored_json(conn, 'sop_update_lineage', 'entry_id', result['entry_id'], ('lineage_json', 'lineage_sha256'))
        line = _receipt_json(*lineage) if lineage else None
        expected_line = dict(version=1, request_id=request_id, prior_entry_id=current_model['entry_id'],
            prior_revision=current_model['revision'], prior_model_sha256=review['model_sha256'],
            original_source_sha256=current_model['source_sha256'], incoming_source_sha256=review['incoming_sha256'],
            review_sha256=review['review_sha256'], choices=choices, result=result)
        if (not isinstance(line, dict) or set(line) != set(expected_line) | {'recorded_utc'}
                or _hash(line) != lineage[1]
                or {key:value for key,value in line.items() if key != 'recorded_utc'} != expected_line):
            raise CatalogError('Source-update lineage failed its integrity check.')
        try:
            utc(datetime.fromisoformat(line['recorded_utc']))
        except (ValueError, TypeError) as exc:
            raise CatalogError('Source-update lineage has an invalid receipt time.') from exc
        return _created(conn, result)
    return None


def find_created(db, settings, reviewed, choices, *, current_model, request_id):
    """Read an exact completed request without creating schema or changing heads."""
    review, choices = _checked(reviewed, choices)
    packages._uuid(request_id)
    if _hash(_plain(current_model)) != review['model_sha256']:
        raise CatalogError('Your working draft changed; retain it and compare the source again.')
    with profiles._connection(db, settings) as (conn, identity):
        if identity != review['profile_identity']:
            raise CatalogError('The selected profile changed; review the source update again.')
        return _replay(conn, review, choices, current_model, request_id)


def create_updated(db, settings, reviewed, choices, *, current_model, request_id, now_utc=None):
    review, choices = _checked(reviewed, choices)
    packages._uuid(request_id)
    if _hash(_plain(current_model)) != review['model_sha256']:
        raise CatalogError('Your working draft changed; retain it and compare the source again.')
    intent = dict(version=1, review_sha256=review['review_sha256'], choices=choices)
    recorded = utc(now_utc or datetime.now(timezone.utc)).isoformat()
    with profiles._connection(db, settings, write=True) as (conn, identity):
        if identity != review['profile_identity']:
            raise CatalogError('The selected profile changed; review the source update again.')
        prior = _replay(conn, review, choices, current_model, request_id)
        if prior is not None:
            return prior
        current = _review_conn(conn, identity, current_model, review['incoming_json'], review['reviewed_utc'])
        if current != review:
            raise CatalogError('Saved source or head changed; retain your draft and compare again.')
        plan = resolve_update(review, choices)
        if plan['state'] == 'unchanged':
            return dict(entry_id=current_model['entry_id'], revision=current_model['revision'], mode='unchanged', commandable=False)
        if plan['state'] != 'ready':
            raise CatalogError(' '.join(plan['blockers']))
        document = deepcopy(plan['document'])
        document.update(package_id=str(uuid.uuid4()), content_version='working-1')
        new_model = dict(entry_id=None, revision=0, document=document, setup=plan['setup'],
                         source_json=review['incoming_json'], source_sha256=review['incoming_sha256'])
        checked, setup, source = library._validated(new_model)
        entry_id = str(uuid.uuid4())
        result = dict(entry_id=entry_id, revision=1, content_sha256=checked.content_sha256,
                      setup_sha256=_hash(setup), source_sha256=source.content_sha256)
        lineage = dict(version=1, request_id=request_id, prior_entry_id=current_model['entry_id'],
            prior_revision=current_model['revision'], prior_model_sha256=review['model_sha256'],
            original_source_sha256=current_model['source_sha256'], incoming_source_sha256=source.content_sha256,
            review_sha256=review['review_sha256'], choices=choices, result=result, recorded_utc=recorded)
        _schema(conn, create=True)
        conn.execute('INSERT INTO sop_library_revisions VALUES (?,?,?,?,?,?,?,?,?)',
            (entry_id, 1, checked.document_json, checked.content_sha256, packages._json(setup), source.document_json,
             source.content_sha256, recorded, result['setup_sha256']))
        conn.execute('INSERT INTO sop_library_entries VALUES (?,?,?)', (entry_id, document['package_id'], 1))
        conn.execute('INSERT INTO sop_update_lineage VALUES (?,?,?)', (entry_id, packages._json(lineage), _hash(lineage)))
        conn.execute('INSERT INTO sop_update_commands VALUES (?,?,?,?,?)',
            (request_id, packages._json(intent), _hash(intent), packages._json(result), _hash(result)))
        return _created(conn, result)
