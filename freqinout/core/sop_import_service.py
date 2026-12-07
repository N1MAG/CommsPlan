"""Portable SOP review and disjoint inactive staging. Never projects legacy SOPs.

All callers (including the core compatibility entry) use this service. Creating
storage is restricted to an explicit commit, not preview, listing or app startup.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from freqinout.core.sop_content_catalog import (
    CatalogError, MAX_BYTES, decode_json, require_legacy_profile_header, review_content_catalog,
)

FORMAT = 'commsplan.sop.bundle'
NAMESPACE = uuid.UUID('e6b951b8-4d4a-41cd-9aa4-f6312d3f9850')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _uuid(value):
    if not isinstance(value, str):
        raise CatalogError('Invalid portable SOP identity')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError as exc:
        raise CatalogError('Invalid portable SOP identity') from exc
    return value


def _bundle_from_catalog(catalog, *, legacy=False):
    review = review_content_catalog(catalog, allow_empty_actions=legacy)
    data = review.catalog
    package_id = str(uuid.uuid5(NAMESPACE, 'catalog:' + data['catalog_id']))
    result = dict(data)
    result.update(format=FORMAT, schema_version=3, package_id=package_id, minimum_reader=3)
    result['content_id'] = result.pop('catalog_id')
    result['content_version'] = result.pop('catalog_version')
    result['procedures'] = result.pop('templates')
    for procedure in result['procedures']:
        procedure['procedure_id'] = str(uuid.uuid5(uuid.UUID(package_id), procedure['key']))
        for action in procedure['actions']:
            action['action_id'] = str(uuid.uuid5(uuid.UUID(procedure['procedure_id']), action['key']))
    return result


_PROFILE_FIELDS = set('id name category operating_group secondary_group frequency sop_start_utc priority active window_hours created_utc updated_utc actions schedule_layer'.split())
_ACTION_FIELDS = set('id profile_id group_name condition_levels band frequency software mode action_key action_label enabled daily_start_utc daily_end_utc duration_minutes interval_hours interval_minutes interval_phase_minutes conflict_policy daily_conflict_summary net_conflict_summary schedule_applied description contact_rule contact_target sort_order last_completed_utc operating_group_frequency_key'.split())
_TIMING_FIELDS = set('band frequency software mode daily_start_utc daily_end_utc duration_minutes interval_hours interval_minutes interval_phase_minutes enabled conflict_policy schedule_applied sort_order'.split())
_LAYER_FIELDS = set('day_utc recurrence biweekly_offset_weeks month_weeks condition_levels band mode vfo frequency start_utc end_utc enabled sort_order'.split())


def _legacy_bundle(data):
    profile = require_legacy_profile_header(data)
    if profile.keys() - _PROFILE_FIELDS:
        raise CatalogError('Unknown legacy SOP fields require a compatible reader')
    if any(not isinstance(value,(str,int,float,bool,type(None))) for key,value in profile.items() if key not in {'actions','schedule_layer'}):
        raise CatalogError('Invalid legacy profile value')
    actions = profile.get('actions', [])
    if not isinstance(actions, list) or not 0 <= len(actions) <= 200:
        raise CatalogError('Legacy SOP must contain at most 200 actions')
    name = profile.get('name')
    if not isinstance(name, str) or not name.strip():
        raise CatalogError('Legacy SOP name is required')
    category = profile.get('category', 'HF')
    if category not in ('HF', 'LOCAL'):
        raise CatalogError('Unknown legacy SOP category')
    portable_actions = []
    legacy = []
    for index, action in enumerate(actions):
        if not isinstance(action, dict) or action.keys() - _ACTION_FIELDS:
            raise CatalogError('Unknown legacy SOP action fields')
        for key, value in action.items():
            if not isinstance(value, (str, int, float, bool, type(None))):
                raise CatalogError('Invalid legacy SOP action value')
        text = action.get('description', '')
        title = action.get('action_label') or action.get('action_key') or 'Legacy action'
        if not isinstance(text, str) or not isinstance(title, str):
            raise CatalogError('Legacy SOP wording must be text')
        portable_actions.append(dict(key='legacy-action-' + str(index + 1), title=title,
            purpose='Review this legacy action and its original timing before adoption.',
            condition_levels='ALL', responsibilities=['unresolved'], cadence={'kind':'manual'},
            instructions=text or 'No instructions were included in the legacy export.',
            completion_text='Needs review; no completion or delivery evidence was imported.'))
        legacy.append(dict(key='legacy-action-' + str(index + 1),
            original_action_key=str(action.get('action_key') or ''), original_description=text,
            timing={k:action[k] for k in sorted(_TIMING_FIELDS) if k in action},
            condition_levels=action.get('condition_levels', 'ALL')))
    layers = profile.get('schedule_layer', [])
    if not isinstance(layers,list) or len(layers)>1000 or any(not isinstance(layer,dict) for layer in layers):
        raise CatalogError('Invalid legacy schedule proposals')
    allowed_layer = _LAYER_FIELDS | {'id','profile_id','sop_profile_id','group_name','updated_utc','operating_group_frequency_key'}
    if any(layer.keys()-allowed_layer for layer in layers):
        raise CatalogError('Unknown legacy schedule proposal fields')
    if any(not isinstance(v,(str,int,float,bool,type(None))) for layer in layers for v in layer.values()):
        raise CatalogError('Invalid legacy proposal value')
    layers = [{k:layer[k] for k in sorted(_LAYER_FIELDS) if k in layer} for layer in layers]
    if any(not isinstance(v,(str,int,float,bool,type(None))) for layer in layers for v in layer.values()):
        raise CatalogError('Invalid legacy schedule proposal value')
    # Identity excludes storage IDs, completion, export dates and station bindings.
    portable = dict(name=name, category=category, actions=portable_actions, legacy_review=legacy,
                    profile_timing={k:profile[k] for k in ('sop_start_utc','window_hours','frequency') if k in profile}, layers=layers)
    digest = hashlib.sha256(_json(portable).encode()).hexdigest()
    catalog = dict(format='commsplan.sop.content-catalog',schema_version=1,
        catalog_id='legacy-' + digest[:32],catalog_version='1',language='und',
        authority=dict(adoption='Imported legacy wording; not adopted.',printed_draft_labels_retained=False,
                       source_documents=[dict(filename='legacy-sop.json',sha256=digest)]),
        compatibility=dict(purpose='Inactive legacy review',requires_bundle_schema=3,
                           legacy_import_supported=False,top_level_profile_intentionally_absent=True),
        common_instructions='Inactive legacy draft. Original intervals and condition values need review; no schedule, contact, activation or completion was imported.',
        templates=[dict(key='legacy-procedure',name=name,category=category,summary='Legacy procedure — local applicability needs review.',responsibilities=['unresolved'],binding_keys=['responsibility','legacy_context'],actions=portable_actions)],
        route_policies={},binding_notes=['Review category, timing, conditions, tools, contacts and local bindings before any adoption.'],
        binding_definitions=dict(responsibility=dict(type='enum',required='Review responsibility',values=['unresolved']),legacy_context=dict(type='local_reference',required='Review legacy local context')),
        posture_guidance={str(i):dict(label='Needs review',instructions='Review local applicability.',reporting='No reporting cadence adopted.',additional_restrictions='No execution authority.') for i in range(1,6)})
    result = _bundle_from_catalog(catalog, legacy=True)
    result['legacy_review'] = dict(actions=legacy,profile_timing=portable['profile_timing'],layers=layers)
    return result


@dataclass(frozen=True)
class ImportReview:
    document_json: str
    content_sha256: str
    procedure_count: int
    action_count: int

    def document(self):
        return json.loads(self.document_json)


def preview_import(value):
    """Pure bounded parse. No file/DB/category bootstrap or execution authority."""
    data = decode_json(value)
    if isinstance(data, dict) and data.get('format') == 'commsplan.sop.content-catalog':
        data = _bundle_from_catalog(data)
    elif isinstance(data, dict) and data.get('schema_version') in (1,2) and not data.get('format'):
        data = _legacy_bundle(data)
    if not isinstance(data, dict) or data.get('format') != FORMAT or type(data.get('schema_version')) is not int or data['schema_version'] != 3:
        raise CatalogError('Unsupported SOP export format/version. No SOP was imported.')
    required = set('format schema_version package_id minimum_reader content_id content_version language authority compatibility common_instructions procedures route_policies binding_notes binding_definitions posture_guidance'.split())
    if not required <= data.keys() or data.keys() - required - {'legacy_review'}:
        raise CatalogError('Unknown or missing portable SOP fields')
    if type(data['minimum_reader']) is not int or data['minimum_reader'] != 3:
        raise CatalogError('Unsupported minimum SOP reader')
    _uuid(data['package_id'])
    if not isinstance(data['procedures'], list):
        raise CatalogError('Invalid procedure collection')
    identities = set()
    catalog = dict(data)
    catalog.update(format='commsplan.sop.content-catalog',schema_version=1)
    for key in ('package_id','minimum_reader','legacy_review'):
        catalog.pop(key, None)
    catalog['catalog_id'] = catalog.pop('content_id')
    catalog['catalog_version'] = catalog.pop('content_version')
    catalog['templates'] = catalog.pop('procedures')
    # Catalog validation is detached; strip portable IDs only in that detached copy.
    catalog = json.loads(_json(catalog))
    for procedure in catalog['templates']:
        if not isinstance(procedure, dict):
            raise CatalogError('Invalid procedure')
        identity = _uuid(procedure.pop('procedure_id', None))
        if identity in identities: raise CatalogError('Duplicate portable identity')
        identities.add(identity)
        if not isinstance(procedure.get('actions'),list): raise CatalogError('Invalid actions')
        for action in procedure['actions']:
            if not isinstance(action,dict): raise CatalogError('Invalid action')
            identity = _uuid(action.pop('action_id', None))
            if identity in identities: raise CatalogError('Duplicate portable identity')
            identities.add(identity)
    validated = review_content_catalog(catalog, allow_empty_actions="legacy_review" in data)
    if 'legacy_review' in data:
        legacy = data['legacy_review']
        if not isinstance(legacy,dict) or set(legacy) != {'actions','profile_timing','layers'} or not isinstance(legacy['actions'],list) or len(legacy['actions']) != validated.action_count:
            raise CatalogError('Invalid legacy review metadata')
        legacy_keys = set()
        action_keys = [a['key'] for p in data['procedures'] for a in p['actions']]
        for item in legacy['actions']:
            if not isinstance(item,dict) or set(item) != {'key','original_action_key','original_description','timing','condition_levels'} or not isinstance(item['original_action_key'],str) or not isinstance(item['timing'],dict) or item['timing'].keys()-_TIMING_FIELDS:
                raise CatalogError('Invalid legacy timing metadata')
            if item['key'] not in action_keys or item['key'] in legacy_keys or not isinstance(item['original_description'],str):
                raise CatalogError('Legacy action identity does not match reviewed content')
            legacy_keys.add(item['key'])
            if any(not isinstance(v,(str,int,float,bool,type(None))) for v in item['timing'].values()):
                raise CatalogError('Invalid legacy timing value')
        if not isinstance(legacy['profile_timing'],dict) or legacy['profile_timing'].keys()-{'sop_start_utc','window_hours','frequency'} or any(not isinstance(v,(str,int,float,bool,type(None))) for v in legacy['profile_timing'].values()):
            raise CatalogError('Invalid legacy profile timing')
        if not isinstance(legacy['layers'],list) or len(legacy['layers'])>1000:
            raise CatalogError('Invalid legacy schedule proposals')
        for layer in legacy['layers']:
            if not isinstance(layer,dict) or layer.keys()-_LAYER_FIELDS or any(not isinstance(v,(str,int,float,bool,type(None))) for v in layer.values()):
                raise CatalogError('Invalid legacy schedule proposal')
    canonical = _json(data)
    decode_json(canonical)  # Generated UUIDs/metadata must fit the same wire limits.
    return ImportReview(canonical, hashlib.sha256(canonical.encode()).hexdigest(),validated.template_count,validated.action_count)


def read_import_file(path):
    with Path(path).open('rb') as source:
        data = source.read(MAX_BYTES + 1)
    return preview_import(data)


def _connect(path, *, read_only=False):
    path = Path(path)
    if read_only:
        return sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
    return sqlite3.connect(path,timeout=5)


def _has_store(conn):
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sop_import_store_meta'").fetchone()
    if exists:
        row = conn.execute('SELECT version FROM sop_import_store_meta WHERE singleton=1').fetchone()
        if row != (1,): raise CatalogError('SOP draft storage requires a compatible reader')
    return bool(exists)


def commit_import(db_path, review):
    # Never trust a mutable/forged preview or treat a digest as sender trust.
    checked = preview_import(review.document_json)
    if checked.content_sha256 != review.content_sha256:
        raise CatalogError('Procedure content changed after review. Review it again.')
    document = checked.document()
    conn = _connect(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if _has_store(conn):
            prior = conn.execute('SELECT draft_id,content_sha256,document_json,status,display_name FROM sop_import_drafts WHERE package_id=? AND content_version=?', (document['package_id'],document['content_version'])).fetchone()
            if prior:
                stored = preview_import(prior[2])
                if (stored.content_sha256 != prior[1] or prior[3] != 'inactive'
                        or stored.document()['package_id'] != document['package_id']
                        or stored.document()['content_version'] != document['content_version']
                        or prior[4] != '; '.join(p['name'] for p in stored.document()['procedures'])):
                    raise CatalogError('Saved draft failed its integrity check. Existing content was preserved.')
                if prior[1] != checked.content_sha256:
                    raise CatalogError('This package/version has different content. Existing drafts were preserved; the changed version needs review.')
                conn.rollback()
                return dict(draft_id=prior[0],already_imported=True,procedure_count=checked.procedure_count)
            if conn.execute('SELECT 1 FROM sop_import_drafts WHERE package_id=?', (document['package_id'],)).fetchone():
                raise CatalogError('Another version of this package exists. Version merge needs review; existing drafts were preserved.')
        conn.execute('CREATE TABLE IF NOT EXISTS sop_import_store_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        conn.execute('INSERT OR IGNORE INTO sop_import_store_meta VALUES (1,1)')
        conn.execute("CREATE TABLE IF NOT EXISTS sop_import_drafts (draft_id TEXT PRIMARY KEY,package_id TEXT NOT NULL,content_version TEXT NOT NULL,content_sha256 TEXT NOT NULL,document_json TEXT NOT NULL,status TEXT NOT NULL CHECK(status='inactive'),created_utc TEXT NOT NULL,display_name TEXT NOT NULL,UNIQUE(package_id,content_version))")
        draft_id = str(uuid.uuid4())
        conn.execute('INSERT INTO sop_import_drafts VALUES (?,?,?,?,?,?,?,?)', (draft_id,document['package_id'],document['content_version'],checked.content_sha256,checked.document_json,'inactive',datetime.now(timezone.utc).isoformat(),'; '.join(p['name'] for p in document['procedures'])))
        conn.commit()
        return dict(draft_id=draft_id,already_imported=False,procedure_count=checked.procedure_count)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_drafts(db_path):
    if not Path(db_path).is_file(): return []
    with _connect(db_path,read_only=True) as conn:
        if not _has_store(conn): return []
        rows = conn.execute('SELECT draft_id,display_name FROM sop_import_drafts ORDER BY created_utc DESC LIMIT 200').fetchall()
    return [dict(draft_id=identity,name=name) for identity,name in rows]


def load_draft(db_path, draft_id):
    _uuid(draft_id)
    with _connect(db_path,read_only=True) as conn:
        if not _has_store(conn): raise CatalogError('No imported drafts are saved')
        row=conn.execute('SELECT document_json,content_sha256,package_id,content_version,status,display_name FROM sop_import_drafts WHERE draft_id=?',(draft_id,)).fetchone()
    if row is None: raise CatalogError('This imported draft is no longer available')
    review=preview_import(row[0])
    data = review.document()
    if (review.content_sha256 != row[1] or row[2] != data['package_id']
            or row[3] != data['content_version'] or row[4] != 'inactive'
            or row[5] != '; '.join(p['name'] for p in data['procedures'])):
        raise CatalogError('Saved draft content failed its integrity check')
    return review
