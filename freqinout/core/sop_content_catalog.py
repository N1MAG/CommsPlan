"""Bounded, authoring-only SOP catalog review; no I/O, adoption or authority.

The content catalog is intentionally distinct from both legacy SOP profiles and
portable version3 bundles. Valid wording/references confer no execution rights.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re


MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
IDENTIFIER = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z')
BINDING_TYPES = {'enum', 'iana_timezone', 'iso_weekday_list', 'local_hhmm',
    'local_reference', 'local_contact_reference', 'configured_group_reference',
    'reviewed_recipient_set', 'reviewed_recipient_reference', 'local_capability_reference',
    'local_group_reference', 'local_net_occurrence_reference'}


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class CatalogReview:
    catalog: dict
    content_sha256: str
    template_count: int
    action_count: int
    unresolved_bindings: tuple
    execution_allowed: bool = field(default=False, init=False)


def decode_json(value):
    """Validate encoding/size/duplicate keys before any persistence is possible."""
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise CatalogError('Duplicate JSON key: ' + key)
            result[key] = item
        return result
    try:
        if isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        elif isinstance(value, str):
            value = value.encode('utf-8')
        if not isinstance(value, bytes) or len(value) > MAX_BYTES:
            raise CatalogError('SOP content must be JSON of at most 2 MiB')
        parsed = json.loads(value.decode('utf-8'), object_pairs_hook=pairs,
                            parse_constant=lambda _: (_ for _ in ()).throw(CatalogError('Non-finite JSON number')))
    except (UnicodeError, TypeError, ValueError, RecursionError) as exc:
        raise CatalogError(str(exc)) from exc
    text_bytes = 0
    nodes = 0
    def walk(item, depth=0):
        nonlocal text_bytes, nodes
        nodes += 1
        if depth > 20 or nodes > 100_000:
            raise CatalogError('SOP content exceeds nesting or item limits')
        if isinstance(item, str):
            size = len(item.encode('utf-8'))
            if size > 16 * 1024:
                raise CatalogError('SOP text field exceeds 16 KiB')
            text_bytes += size
        elif isinstance(item, dict):
            for key, child in item.items():
                walk(key, depth + 1)
                walk(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                walk(child, depth + 1)
        elif isinstance(item, float) and not math.isfinite(item):
            raise CatalogError('Non-finite JSON number')
    try:
        walk(parsed)
    except UnicodeError as exc:
        raise CatalogError('Invalid Unicode in SOP content') from exc
    if text_bytes > MAX_TEXT_BYTES:
        raise CatalogError('Decoded SOP text exceeds 1 MiB')
    return parsed


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise CatalogError('Unexpected or missing SOP content fields')
    return value


def _text(value, maximum=16 * 1024):
    if not isinstance(value, str) or not value.strip() or len(value.encode('utf-8')) > maximum:
        raise CatalogError('Invalid SOP text')
    return value


def _id(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise CatalogError('Invalid SOP content identifier')
    return value


def _unique(values, maximum=200):
    if not isinstance(values, list) or not values or len(values) > maximum or any(not isinstance(x, str) for x in values) or len(set(values)) != len(values):
        raise CatalogError('Expected a nonempty, unique SOP identifier list')
    return {_id(value) for value in values}


def _levels(value):
    if value == 'ALL':
        return {1, 2, 3, 4, 5}
    if not isinstance(value, list) or not value or any(type(level) is not int or not 1 <= level <= 5 for level in value) or len(set(value)) != len(value):
        raise CatalogError('Invalid SOP condition levels')
    return set(value)


def require_legacy_profile_header(payload):
    """Never let a modern/disguised envelope reach legacy category writers.

    This is format discrimination only. It does not make the legacy importer
    an inactive/diff-reviewed importer; that remains the separate bundle service.
    """
    if (not isinstance(payload,dict) or set(payload) != {'schema_version','exported_utc','profile'}
            or type(payload.get('schema_version')) is not int or payload['schema_version'] not in {1,2}
            or not isinstance(payload.get('profile'),dict) or not isinstance(payload.get('exported_utc'),str)):
        raise CatalogError('Unsupported SOP export format/version. No SOP was imported.')
    return payload['profile']


def review_content_catalog(value, *, allow_empty_actions=False):
    try:
        return _review_content_catalog(value, allow_empty_actions=allow_empty_actions)
    except CatalogError:
        raise
    except (TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        raise CatalogError('Malformed SOP catalog structure') from exc


def _review_content_catalog(value, *, allow_empty_actions=False):
    data = decode_json(value)
    _object(data, ('format','schema_version','catalog_id','catalog_version','language','authority',
        'compatibility','common_instructions','templates','route_policies','binding_notes',
        'binding_definitions','posture_guidance'))
    if data['format'] != 'commsplan.sop.content-catalog' or type(data['schema_version']) is not int or data['schema_version'] != 1:
        raise CatalogError('Unsupported SOP catalog format/version')
    _id(data['catalog_id']); _text(data['catalog_version'],128); _text(data['language'],32)
    _text(data['common_instructions'])
    authority = _object(data['authority'], ('adoption','printed_draft_labels_retained','source_documents'))
    _text(authority['adoption'])
    if type(authority['printed_draft_labels_retained']) is not bool:
        raise CatalogError('Invalid source provenance flag')
    documents = authority['source_documents']
    if not isinstance(documents,list) or not 1 <= len(documents) <= 50:
        raise CatalogError('Invalid source document collection')
    names = set()
    for document in documents:
        _object(document, ('filename','sha256'))
        name = _text(document['filename'],256)
        if any(char in name for char in '/\\:*?"<>|') or any(ord(char) < 32 for char in name) or name != name.strip() or name in {'.','..'} or name in names:
            raise CatalogError('Source document names must be unique portable filenames')
        names.add(name)
        if not isinstance(document['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',document['sha256']):
            raise CatalogError('Invalid source document digest')
    compatibility = _object(data['compatibility'], ('purpose','requires_bundle_schema','legacy_import_supported','top_level_profile_intentionally_absent'))
    _text(compatibility['purpose'])
    if (type(compatibility['requires_bundle_schema']) is not int or compatibility['requires_bundle_schema'] != 3
            or compatibility['legacy_import_supported'] is not False or compatibility['top_level_profile_intentionally_absent'] is not True):
        raise CatalogError('Catalog must remain separate from legacy import/adoption')
    definitions = data['binding_definitions']
    if not isinstance(definitions,dict) or not 1 <= len(definitions) <= 200:
        raise CatalogError('Invalid binding definitions')
    for name, definition in definitions.items():
        _id(name); _object(definition, ('type','required'), ('scope','values','min_items','max_items','unique'))
        if definition['type'] not in BINDING_TYPES:
            raise CatalogError('Unsupported binding type')
        extra = ('values',) if definition['type'] == 'enum' else ('min_items','max_items','unique') if definition['type'] == 'iso_weekday_list' else ()
        _object(definition, ('type','required'), ('scope', *extra))
        _text(definition['required'])
        if 'scope' in definition: _text(definition['scope'])
        if definition['type'] == 'enum': _unique(definition.get('values'),50)
        if definition['type'] == 'iso_weekday_list':
            low, high = definition.get('min_items'), definition.get('max_items')
            if type(low) is not int or type(high) is not int or not 1 <= low <= high <= 7 or definition.get('unique') is not True:
                raise CatalogError('Invalid calendar weekday binding')
    responsibilities = set(definitions.get('responsibility',{}).get('values') or [])
    if definitions.get('responsibility',{}).get('type') != 'enum' or not responsibilities:
        raise CatalogError('Missing responsibility binding')
    routes = data['route_policies']
    if not isinstance(routes,dict) or len(routes) > 200:
        raise CatalogError('Invalid route policy collection')
    def route_steps(steps):
        if not isinstance(steps,list) or not 1 <= len(steps) <= 50:
            raise CatalogError('Invalid reviewed route steps')
        needed = set()
        for step in steps:
            if isinstance(step,dict) and step.get('kind') == 'manual_review':
                _object(step, ('kind','instruction')); _text(step['instruction'])
            else:
                _object(step, ('target_binding','when'))
                target = _id(step['target_binding'])
                recipient_types = {'local_contact_reference','configured_group_reference','reviewed_recipient_set',
                                   'reviewed_recipient_reference','local_group_reference'}
                if (target not in definitions or definitions[target]['type'] not in recipient_types
                        or step['when'] not in {'review_selected','primary_declared_unreachable','both_declared_unreachable'}):
                    raise CatalogError('Unknown route target or decision kind')
                needed.add(target)
        return needed
    route_bindings = {}
    for name, route in routes.items():
        _id(name)
        if isinstance(route,dict) and route.get('kind') == 'responsibility_routes':
            _object(route, ('kind','steps_by_responsibility'))
            branches = route['steps_by_responsibility']
            if not isinstance(branches,dict) or not branches or branches.keys() - responsibilities:
                raise CatalogError('Unknown route responsibility')
            route_bindings[name] = {role:route_steps(steps) for role,steps in branches.items()}
        else:
            _object(route, ('kind','steps'))
            if route['kind'] != 'reviewed_distribution': raise CatalogError('Unsupported route kind')
            route_bindings[name] = {role:route_steps(route['steps']) for role in responsibilities}
    templates = data['templates']
    if not isinstance(templates,list) or not 1 <= len(templates) <= 20:
        raise CatalogError('Invalid template collection')
    keys = set(); count = 0; unresolved = set()
    for template in templates:
        _object(template, ('key','name','category','summary','responsibilities','actions','binding_keys'), ('responsibility_guidance',))
        key = _id(template['key'])
        if key in keys: raise CatalogError('Duplicate template identity')
        keys.add(key); _text(template['name'],256); _text(template['summary'])
        if template['category'] not in {'HF','LOCAL'}: raise CatalogError('Unsupported procedure category')
        roles = _unique(template['responsibilities'],50)
        selected = _unique(template['binding_keys'])
        if roles - responsibilities or selected - definitions.keys(): raise CatalogError('Unresolved template role/binding')
        unresolved.update(selected)
        guidance = template.get('responsibility_guidance',{})
        if not isinstance(guidance,dict) or guidance.keys() - roles: raise CatalogError('Unknown guidance responsibility')
        for text in guidance.values(): _text(text)
        actions = template['actions']
        if not isinstance(actions,list) or not (0 if allow_empty_actions else 1) <= len(actions) <= 200: raise CatalogError('Invalid action collection')
        action_keys = set()
        for action in actions:
            _object(action, ('key','title','purpose','condition_levels','responsibilities','cadence','instructions','completion_text'), ('route_policy',))
            action_key = _id(action['key'])
            if action_key in action_keys: raise CatalogError('Duplicate action identity')
            action_keys.add(action_key); count += 1
            for name in ('title','purpose','instructions','completion_text'): _text(action[name])
            levels = _levels(action['condition_levels'])
            action_roles = _unique(action['responsibilities'],50)
            if action_roles - roles: raise CatalogError('Action responsibility outside template')
            required = set()
            cadence = action['cadence']
            kind = cadence.get('kind') if isinstance(cadence,dict) else None
            fields = {'manual':(), 'on_entry':('applicable_set',), 'weekly':('weekdays_binding','local_time_binding','timezone_binding'),
                      'daily':('local_time_binding','timezone_binding'), 'linked_occurrence':('binding',)}
            if kind not in fields: raise CatalogError('Unsupported cadence kind')
            _object(cadence, ('kind',*fields[kind]), ('weekday_count',) if kind == 'weekly' else ())
            if kind == 'on_entry' and _levels(cadence['applicable_set']) != levels: raise CatalogError('On-entry applicability differs from action')
            expected = {'weekdays_binding':'iso_weekday_list','local_time_binding':'local_hhmm','timezone_binding':'iana_timezone',
                        'binding':'local_net_occurrence_reference'}
            for name in fields[kind]:
                if name == 'applicable_set': continue
                target = _id(cadence[name]); required.add(target)
                if definitions.get(target,{}).get('type') != expected[name]: raise CatalogError('Incorrect cadence binding type')
            if 'weekday_count' in cadence:
                number = cadence['weekday_count']; definition = definitions[cadence['weekdays_binding']]
                if type(number) is not int or not definition['min_items'] <= number <= definition['max_items']: raise CatalogError('Invalid required weekday count')
            if 'route_policy' in action:
                branches = route_bindings.get(action['route_policy'])
                if branches is None or action_roles - branches.keys(): raise CatalogError('Unresolved action route')
                for role in action_roles: required.update(branches[role])
            if required - selected: raise CatalogError('Action references unselected bindings')
    notes = data['binding_notes']
    if not isinstance(notes,list) or len(notes) > 100: raise CatalogError('Invalid binding notes')
    for note in notes: _text(note)
    posture = data['posture_guidance']
    if not isinstance(posture,dict) or set(posture) != {'1','2','3','4','5'}: raise CatalogError('Incomplete posture guidance')
    for item in posture.values():
        _object(item, ('label','instructions','reporting','additional_restrictions'))
        for text in item.values(): _text(text)
    canonical = json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
    return CatalogReview(data,hashlib.sha256(canonical).hexdigest(),len(templates),count,tuple(sorted(unresolved)))
