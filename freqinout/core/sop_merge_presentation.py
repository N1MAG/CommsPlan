"""Detached human-readable projection of a source-update comparison.

No persistence, authority, or UI operations are performed here. The worker owns
both the validated review and resolution; this module only formats their data.
"""
from __future__ import annotations

import json
import re
import unicodedata

from freqinout.core.sop_timing import binding_label

_PAGE_SIZE = 6000
_UUID = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
_IDENTITIES = {'procedure_id', 'action_id', 'package_id'}
_PROSE = {'name', 'title', 'summary', 'purpose', 'instructions', 'completion_text',
          'common_instructions', 'instruction', 'required', 'scope', 'description',
          'adoption', 'filename', 'original_description'}
_LABELS = {
    'procedures': 'Procedures', 'actions': 'Actions', '$order': 'Order',
    'setup': 'Local setup', 'bindings': 'Local values', 'binding_definitions': 'Binding definitions',
    'binding_keys': 'Local setup fields', 'enabled_actions': 'Enabled actions',
    'route_policies': 'Route policies', 'steps_by_responsibility': 'Routes by responsibility',
    'common_instructions': 'Common instructions', 'completion_text': 'Completion guidance',
    'condition_levels': 'Applicable condition levels', 'responsibilities': 'Responsibilities',
    'cadence': 'Cadence', 'target_binding': 'Destination field', 'type': 'Field type',
    'kind': 'Kind', 'when': 'When', 'values': 'Allowed values', 'min_items': 'Minimum items',
    'max_items': 'Maximum items', 'unique': 'Distinct values required',
    'key': 'Source label', 'sha256': 'Source fingerprint',
}
_ENUMS = {
    'manual': 'Manual', 'on_entry': 'On condition entry', 'daily': 'Daily', 'weekly': 'Weekly',
    'linked_occurrence': 'Linked occurrence', 'reviewed_distribution': 'Reviewed distribution',
    'responsibility_routes': 'Routes by responsibility', 'manual_review': 'Manual review',
    'review_selected': 'Review selected destination',
    'primary_declared_unreachable': 'When the primary route is declared unreachable',
    'both_declared_unreachable': 'When primary and fallback routes are declared unreachable',
    'local_reference': 'Local value', 'local_contact_reference': 'Local contact reference',
    'configured_group_reference': 'Configured group reference', 'local_group_reference': 'Local group reference',
    'reviewed_recipient_set': 'Reviewed recipient set', 'reviewed_recipient_reference': 'Reviewed recipient',
    'local_capability_reference': 'Local capability reference', 'local_net_occurrence_reference': 'Local Net occurrence',
    'local_hhmm': 'Local time', 'iana_timezone': 'Time zone', 'iso_weekday_list': 'Weekdays',
    'enum': 'Choice', 'ALL': 'All conditions',
}


_FIELD_ORDER = {name: index for index, name in enumerate((
    'name', 'title', 'summary', 'purpose', 'common_instructions', 'instructions',
    'instruction', 'completion_text', 'responsibilities', 'responsibility_guidance',
    'condition_levels', 'cadence', 'route_policy', 'route_policies', 'actions',
    'binding_keys', 'binding_definitions', 'bindings', 'enabled_actions', 'key',
))}


def _continuation(char):
    code = ord(char)
    return (unicodedata.category(char) in {'Mn', 'Mc', 'Me'} or
            0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF or
            0x1F3FB <= code <= 0x1F3FF or char == '\u200d')


def _safe_cut(text, cut):
    # Keep a base with its combining marks, selectors and ZWJ-linked glyphs.
    # A single cluster longer than a page has no lossless solution satisfying
    # both limits, so make progress at the limit in that pathological case.
    boundary = cut
    while boundary > 0 and boundary < len(text) and (
            _continuation(text[boundary]) or text[boundary - 1] == '\u200d'):
        boundary -= 1
    return boundary or cut


def _pages(text):
    """Split at natural boundaries without changing or dropping characters."""
    if not text:
        return ['']
    pages = []
    while len(text) > _PAGE_SIZE:
        cut = text.rfind('\n', 0, _PAGE_SIZE)
        if cut < _PAGE_SIZE // 2:
            cut = text.rfind(' ', 0, _PAGE_SIZE)
        cut = cut + 1 if cut >= _PAGE_SIZE // 2 else _PAGE_SIZE
        cut = _safe_cut(text, cut)
        pages.append(text[:cut])
        text = text[cut:]
    pages.append(text)
    return pages


def _label(key):
    return _LABELS.get(key, str(key).replace('_', ' ').capitalize())


def _names(documents):
    result = {}
    for doc in documents:
        for procedure in doc.get('procedures', []):
            result[procedure['procedure_id']] = procedure.get('name') or 'Unnamed procedure'
            for action in procedure.get('actions', []):
                result[action['action_id']] = action.get('title') or 'Untitled action'
    return result


def _row_label(path, names):
    labels = []
    for index, part in enumerate(path):
        if part in names:
            labels.append(str(names[part]))
        elif _UUID.fullmatch(str(part)):
            labels.append('Unknown item')
        elif (index and path[index - 1] in {'bindings', 'binding_definitions'}):
            labels.append(binding_label(part))
        else:
            labels.append(_label(part))
    return ' / '.join(labels) or 'Procedure content'


def _format(value, key, names, definitions, reference_names, technical, indent=''):
    """Format recursively, treating only schema-known identity fields specially."""
    if isinstance(value, dict):
        if not value:
            return indent + 'Empty collection'
        lines = []
        fields = sorted(value, key=lambda field: (_FIELD_ORDER.get(field, len(_FIELD_ORDER)), field))
        for field in fields:
            child = value[field]
            if field in _IDENTITIES or field.lower().endswith('sha256'):
                technical.append(f'{_label(field)}: {child}')
                continue
            title = binding_label(field) if key in {'bindings', 'binding_definitions'} else _label(field)
            body = _format(child, field, names, definitions, reference_names, technical, indent + '  ')
            lines.append(indent + title + ':\n' + body)
        return '\n'.join(lines) if lines else indent + 'No displayable fields'
    if isinstance(value, list):
        if not value:
            return indent + 'Empty list'
        return '\n'.join(_format(item, key, names, definitions, reference_names, technical, indent)
                         for item in value)
    if value is None:
        return indent + 'Empty value'
    if isinstance(value, bool):
        return indent + ('Yes' if value else 'No')
    if isinstance(value, str):
        if value == '':
            return indent + 'Empty text'
        if key in _PROSE:
            return indent + value
        if key in {'$order', 'enabled_actions'}:
            if value in names:
                return indent + str(names[value])
            if _UUID.fullmatch(value):
                technical.append('Unresolved item identity: ' + value)
                return indent + 'Unresolved item'
        if key in {'binding_keys', 'target_binding', 'binding', 'weekdays_binding',
                   'local_time_binding', 'timezone_binding'}:
            return indent + binding_label(value)
        if definitions.get(key, {}).get('type') == 'local_net_occurrence_reference':
            if value in reference_names:
                return indent + str(reference_names[value])
            technical.append('Unresolved Local Net reference: ' + value)
            return indent + 'Unresolved Local Net occurrence · review local setup'
        if key in {'type', 'kind', 'when', 'condition_levels'}:
            return indent + _ENUMS.get(value, value.replace('_', ' '))
        return indent + value
    return indent + str(value)


def _value(wrapper, key, names, definitions, references, technical, *, updated=False, setup=False):
    if not wrapper.get('present'):
        return ('Removed from new copy' if setup else 'Removed from updated source') if updated else 'Not present in current procedure'
    if key.lower().endswith('sha256'):
        technical.append(('Updated' if updated else 'Current') + ' fingerprint: ' + str(wrapper.get('value')))
        return 'Fingerprint available in technical details'
    return _format(wrapper.get('value'), key, names, definitions, references, technical)


def project(reviewed, resolution, choices, *, reference_names=None):
    """Return the detached display contract for an already-reviewed comparison."""
    current = reviewed['model']['document']
    incoming = json.loads(reviewed['incoming_json'])
    names = _names((current, incoming))
    definitions = dict(incoming.get('binding_definitions', {}))
    definitions.update(current.get('binding_definitions', {}))
    for key, definition in incoming.get('binding_definitions', {}).items():
        if definition.get('type') == 'local_net_occurrence_reference':
            definitions[key] = definition
    references = reference_names or {}
    rows = []
    for row in resolution['changes']:
        path = row['path']
        key = path[-1] if path else ''
        technical = []
        is_setup = len(path) >= 4 and path[0] == 'setup' and path[2] == 'bindings'
        for part in path:
            if isinstance(part, str) and _UUID.fullmatch(part):
                technical.append('Item identity: ' + part)
        current_text = _value(row['current'], key, names, definitions, references, technical)
        updated_text = _value(row['updated'], key, names, definitions, references, technical, updated=True, setup=is_setup)
        fingerprint = key.lower().endswith('sha256')
        why = str(row['why'])
        if fingerprint:
            why += ' The source fingerprint changed; compare its values in technical details.'
        elif any('sha256' in entry.lower() or 'fingerprint' in entry.lower() for entry in technical):
            why += ' Source fingerprint evidence is available in technical details.'
        item = dict(change_id=row['change_id'], label=_row_label(path, names),
                    required=bool(row['required']), default=row['default'], choice=row['choice'],
                    explicit=row['change_id'] in choices, why=why,
                    current_title='Current local value' if is_setup else 'Current',
                    updated_title='Updated local setup' if is_setup else 'Source update',
                    decision_current='Keep local value' if is_setup else 'Keep current',
                    decision_update='Remove from new copy' if is_setup else 'Use update',
                    current_pages=_pages(current_text), updated_pages=_pages(updated_text))
        if technical:
            item['technical_pages'] = _pages('\n'.join(dict.fromkeys(technical)))
        rows.append(item)
    state = resolution['state']
    count = len(rows)
    pending = sum(1 for row in rows if row['required'] and row['choice'] is None)
    status = ('No source changes' if state == 'unchanged' else
              f'Ready to create an inactive copy · {count} change(s)' if state == 'ready' else
              f'{pending} required decision(s) remaining · {count} change(s)' if pending else
              f'Needs review · {count} change(s)')
    return dict(context=f'Current source {reviewed["source_version"]} → Updated source {reviewed["incoming_version"]}',
                status=status, state=state, blockers=[str(x) for x in resolution.get('blockers', [])],
                changes=rows)
