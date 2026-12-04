"""Station-private working revisions of portable SOP content.

Reads never initialize schema. Explicit Save is a single nets-DB transaction;
no legacy profile, Settings, schedule, tool or radio writer is called here.
"""
from __future__ import annotations

from copy import deepcopy
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from freqinout.core import sop_import_service as packages
from freqinout.core.sop_content_catalog import CatalogError, decode_json


def _json(value):
    return packages._json(value)


def _connect(path, *, read_only=False):
    return packages._connect(path, read_only=read_only)


def _store(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sop_library_meta'").fetchone():
        return False
    if not {'singleton','version'} <= {row[1] for row in conn.execute('PRAGMA table_info(sop_library_meta)')}:
        raise CatalogError('Working SOP storage is incomplete; existing data was preserved.')
    if conn.execute('SELECT version FROM sop_library_meta WHERE singleton=1').fetchone() != (1,):
        raise CatalogError('Working SOP storage needs a compatible reader.')
    required = {
        'sop_library_entries': {'entry_id','package_id','head_revision'},
        'sop_library_revisions': {'entry_id','revision','document_json','content_sha256','setup_json',
                                  'source_json','source_sha256','created_utc','setup_sha256'},
    }
    for table, columns in required.items():
        if not columns <= {row[1] for row in conn.execute('PRAGMA table_info(' + table + ')')}:
            raise CatalogError('Working SOP storage is incomplete; existing data was preserved.')
    return True


def new_working(review):
    """Pure detached copy; original source identity and full wording retained."""
    checked = packages.preview_import(review.document_json)
    if checked.content_sha256 != review.content_sha256:
        raise CatalogError('Package changed after review.')
    doc = checked.document()
    from freqinout.core.sop_timing import prepare_calendar_document
    doc = prepare_calendar_document(doc)
    doc['package_id'] = str(uuid.uuid4())
    doc['content_version'] = 'working-1'
    return dict(entry_id=None, revision=0, document=doc,
                setup={p['procedure_id']: dict(bindings={}, enabled_actions=[a['action_id'] for a in p['actions']])
                       for p in doc['procedures']},
                source_json=checked.document_json, source_sha256=checked.content_sha256)


def _binding(value, definition):
    kind = definition['type']
    if kind == 'iso_weekday_list':
        if (not isinstance(value, list) or any(type(x) is not int or not 1 <= x <= 7 for x in value)
                or len(set(value)) != len(value) or not definition['min_items'] <= len(value) <= definition['max_items']):
            raise CatalogError('Choose the required number of distinct weekdays (Monday=1 through Sunday=7).')
        return sorted(value)
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or not value.isprintable():
        raise CatalogError('Local setup values must be readable text of at most 512 characters.')
    value = value.strip()
    if kind == 'enum' and value not in definition['values']:
        raise CatalogError('Choose a supported responsibility.')
    if kind == 'local_hhmm' and not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
        raise CatalogError('Local time must be HH:MM on a 24-hour clock.')
    if kind == 'iana_timezone':
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise CatalogError('Choose an IANA time zone.') from exc
    return value


def validate_setup(document, setup, *, local_procedure_id=None):
    if local_procedure_id is not None and local_procedure_id not in {p['procedure_id'] for p in document['procedures']}:
        raise CatalogError('Selected procedure is no longer in this working SOP.')
    if not isinstance(setup, dict) or setup.keys() != {p['procedure_id'] for p in document['procedures']}:
        raise CatalogError('Local setup must match the reviewed procedures.')
    definitions = document['binding_definitions']
    result = {}
    for procedure in document['procedures']:
        current = setup[procedure['procedure_id']]
        if not isinstance(current, dict) or set(current) != {'bindings', 'enabled_actions'}:
            raise CatalogError('Unknown local setup fields.')
        values, enabled = current['bindings'], current['enabled_actions']
        if not isinstance(values, dict) or values.keys() - set(procedure['binding_keys']):
            raise CatalogError('Unknown local binding.')
        if (not isinstance(enabled, list) or any(not isinstance(x, str) for x in enabled)
                or len(enabled) != len(set(enabled))
                or set(enabled) - {a['action_id'] for a in procedure['actions']}):
            raise CatalogError('Enabled actions must match this procedure.')
        if local_procedure_id is not None and procedure['procedure_id'] != local_procedure_id:
            # Preview one procedure without applying or normalizing unrelated
            # unfinished local values. Save/share still use full validation.
            result[procedure['procedure_id']] = dict(bindings=deepcopy(values), enabled_actions=enabled[:])
            continue
        from freqinout.core.sop_timing import FIELDS, binding_label, validate_calendar_values
        normalized = {}
        for key,value in values.items():
            try:
                normalized[key] = _binding(value, definitions[key])
            except CatalogError as exc:
                raise CatalogError(f'{procedure["name"]} · {binding_label(key)}: {exc}') from exc
        try:
            validate_calendar_values({key:value for key,value in normalized.items()
                                      if key in FIELDS and definitions.get(key)==FIELDS[key]})
        except CatalogError as exc:
            raise CatalogError(f'{procedure["name"]}: {exc}') from exc
        if normalized.get('responsibility') and normalized['responsibility'] not in procedure['responsibilities']:
            raise CatalogError('Responsibility does not apply to this procedure.')
        result[procedure['procedure_id']] = dict(bindings=normalized, enabled_actions=enabled[:])
    return result


def readiness(document, setup):
    """Authoring requirements only; never converts descriptive prose to authority."""
    result = []
    for procedure in document['procedures']:
        current = setup[procedure['procedure_id']]
        values, enabled = current['bindings'], set(current['enabled_actions'])
        legacy = 'legacy_review' in document
        required = {'responsibility', 'legacy_context'} if legacy else {'responsibility', 'operating_group' if procedure['category'] == 'HF' else 'local_group'}
        role = values.get('responsibility')
        for action in procedure['actions']:
            if action['action_id'] not in enabled or role not in action['responsibilities']:
                continue
            cadence = action['cadence']
            if cadence['kind'] in {'daily','weekly'}:
                required.update({'cp_calendar_start','cp_task_window'})
            required.update(cadence[key] for key in ('weekdays_binding', 'local_time_binding', 'timezone_binding', 'binding') if key in cadence)
            route = document['route_policies'].get(action.get('route_policy'), {})
            steps = route.get('steps', []) if route.get('kind') != 'responsibility_routes' else route.get('steps_by_responsibility', {}).get(role, [])
            required.update(step['target_binding'] for step in steps if 'target_binding' in step)
        missing = sorted(key for key in required if key not in values)
        result.append(dict(procedure_id=procedure['procedure_id'], name=procedure['name'], missing=missing,
                           status='Legacy content only · use a reviewed template for adoption' if legacy else 'Local setup needs review' if missing else 'Ready for timing and adoption review'))
    return result


def _validated(model, *, local_procedure_id=None):
    if not isinstance(model, dict) or set(model) != {'entry_id','revision','document','setup','source_json','source_sha256'}:
        raise CatalogError('Unknown working SOP fields.')
    if type(model['revision']) is not int or model['revision'] < 0:
        raise CatalogError('Invalid working revision.')
    if model['entry_id'] is not None:
        packages._uuid(model['entry_id'])
    elif model['revision'] != 0:
        raise CatalogError('New SOP must start at revision zero.')
    source = packages.preview_import(model['source_json'])
    if source.content_sha256 != model['source_sha256']:
        raise CatalogError('Source package failed its integrity check.')
    review = packages.preview_import(model['document'])
    setup = validate_setup(review.document(), model['setup'], local_procedure_id=local_procedure_id)
    # Bound station-private text/collections using the same hostile-input limits.
    decode_json(_json(setup))
    return review, setup, source


def save_entry(db_path, model):
    review, setup, source = _validated(model)
    doc = review.document()
    revision = model['revision'] + 1
    doc['content_version'] = 'working-' + str(revision)
    review = packages.preview_import(doc)
    entry_id = model['entry_id'] or str(uuid.uuid4())
    conn = _connect(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        exists = _store(conn)
        if model['entry_id']:
            if not exists:
                raise CatalogError('Working SOP no longer exists; keep this editor open and save a copy.')
            row = conn.execute('SELECT head_revision,package_id FROM sop_library_entries WHERE entry_id=?', (entry_id,)).fetchone()
            if row != (model['revision'], doc['package_id']):
                raise CatalogError('A newer revision was saved elsewhere. Your edits are retained; reopen before replacing it.')
            prior = _load(conn, entry_id)
            if prior['source_json'] != source.document_json:
                raise CatalogError('Original source provenance cannot be replaced.')
            # Repeated Save without changes is a zero-write no-op.
            old_doc = deepcopy(prior['document']); old_doc['content_version'] = doc['content_version']
            if old_doc == doc and prior['setup'] == setup:
                conn.rollback()
                return prior
        conn.execute('CREATE TABLE IF NOT EXISTS sop_library_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)')
        conn.execute('INSERT OR IGNORE INTO sop_library_meta VALUES (1,1)')
        conn.execute('CREATE TABLE IF NOT EXISTS sop_library_entries (entry_id TEXT PRIMARY KEY,package_id TEXT NOT NULL UNIQUE,head_revision INTEGER NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS sop_library_revisions (entry_id TEXT NOT NULL,revision INTEGER NOT NULL,document_json TEXT NOT NULL,content_sha256 TEXT NOT NULL,setup_json TEXT NOT NULL,source_json TEXT NOT NULL,source_sha256 TEXT NOT NULL,created_utc TEXT NOT NULL,setup_sha256 TEXT NOT NULL,PRIMARY KEY(entry_id,revision))')
        conn.execute('INSERT INTO sop_library_revisions VALUES (?,?,?,?,?,?,?,?,?)',
                     (entry_id, revision, review.document_json, review.content_sha256, _json(setup), source.document_json, source.content_sha256, datetime.now(timezone.utc).isoformat(), hashlib.sha256(_json(setup).encode()).hexdigest()))
        if model['entry_id']:
            conn.execute('UPDATE sop_library_entries SET head_revision=? WHERE entry_id=?', (revision, entry_id))
        else:
            conn.execute('INSERT INTO sop_library_entries VALUES (?,?,?)', (entry_id, doc['package_id'], revision))
        result = _load(conn, entry_id)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _load(conn, entry_id):
    row = conn.execute('SELECT r.revision,r.document_json,r.content_sha256,r.setup_json,r.source_json,r.source_sha256,e.package_id,r.setup_sha256 FROM sop_library_entries e JOIN sop_library_revisions r ON r.entry_id=e.entry_id AND r.revision=e.head_revision WHERE e.entry_id=?', (entry_id,)).fetchone()
    if row is None:
        raise CatalogError('Working SOP is no longer available.')
    review = packages.preview_import(row[1])
    if review.content_sha256 != row[2] or review.document()['package_id'] != row[6]:
        raise CatalogError('Working SOP failed its integrity check.')
    if hashlib.sha256(row[3].encode()).hexdigest() != row[7]:
        raise CatalogError('Local setup failed its integrity check.')
    model = dict(entry_id=entry_id, revision=row[0], document=review.document(), setup=decode_json(row[3]), source_json=row[4], source_sha256=row[5])
    _validated(model)
    if model['document']['content_version'] != 'working-' + str(row[0]):
        raise CatalogError('Working SOP revision does not match its content.')
    return model


def load_entry(db_path, entry_id):
    packages._uuid(entry_id)
    with closing(_connect(db_path, read_only=True)) as conn:
        if not _store(conn):
            raise CatalogError('No working SOPs are saved.')
        return _load(conn, entry_id)


def list_entries(db_path):
    if not Path(db_path).is_file():
        return []
    with closing(_connect(db_path, read_only=True)) as conn:
        if not _store(conn):
            return []
        ids = conn.execute('SELECT entry_id FROM sop_library_entries ORDER BY rowid DESC LIMIT 200').fetchall()
        result = []
        for (entry_id,) in ids:
            model = _load(conn, entry_id)
            result.append(dict(entry_id=entry_id, revision=model['revision'], name='; '.join(p['name'] for p in model['document']['procedures'])))
        return result


def share_entry(model):
    """Portable content only; bindings, selected role, history and activation absent."""
    review, _, _ = _validated(model)
    return review


def binding_choices(db_path):
    """Bounded read-only lookup from this profile, never an authority grant."""
    from zoneinfo import available_timezones
    from freqinout.core.operator_groups import _row_groups
    result = dict(procedure_timezone=sorted(available_timezones()))
    if not Path(db_path).is_file():
        return result
    with closing(_connect(db_path, read_only=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        hf, local, groups, regions, categories = set(), set(), set(), set(), set()
        if 'operator_checkins' in tables:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(operator_checkins)')}
            keys = [k for k in ('callsign','group1','group2','group3','groups_json','roster_region') if k in columns]
            if 'callsign' in keys:
                for row in conn.execute('SELECT '+','.join(keys)+' FROM operator_checkins LIMIT 20000'):
                    values = dict(zip(keys,row))
                    if values.get('callsign'): hf.add(str(values['callsign']))
                    groups.update(_row_groups(values))
                    if values.get('roster_region'): regions.add(str(values['roster_region']))
        if 'local_operator_checkins' in tables:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(local_operator_checkins)')}
            if {'callsign','category'} <= columns:
                for call, category in conn.execute('SELECT callsign,category FROM local_operator_checkins LIMIT 20000'):
                    if call: local.add(str(call))
                    if category: categories.add(str(category))
        for key in ('alternate_contact','hub_contact','directed_recipient','other_hubs','regional_audience'):
            result[key] = sorted(hf)
        result['local_liaison'] = sorted(hf)
        result['local_contacts'] = sorted(local)
        result['downstream_audience'] = sorted(hf | local)
        result['operating_group'] = sorted(groups)
        result['regional_tag'] = sorted(groups)
        result['region'] = sorted(regions)
        result['local_group'] = sorted(categories)
    return result
