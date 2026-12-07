"""Worker-side catalog snapshot and pure selected Spotter choice extraction.

Catalog discovery belongs to a query worker, never a paint, resize or keystroke
path. Once loaded, the returned mapping and all nested values are immutable.
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from collections.abc import Mapping

from freqinout.core.inbox_content_evidence import _DATECODE, _FORM_ROUTE, _FORMS, _transport_body
from freqinout.core.js8_message_policy import directed_js8_payload
from freqinout.core.js8_spotter_forms import (
    FORM_FILE_RE, MAX_SPOTTER_FORM_BYTES, MAX_SPOTTER_IMPORT_FILES,
    parse_spotter_form_fields, resolve_effective_spotter_forms_dir,
)

_BUILTIN = frozenset({'F!103', 'F!104', 'F!301', 'F!304', 'F!701B', 'F!701C'})


def load_form_choices(settings_snapshot=None):
    """Read one effective catalog; raise if it cannot be read completely.

    The snapshot may contain ``js8_forms_path`` and
    ``legacy_js8_forms_path``. An explicit path never silently falls back.
    """
    settings = settings_snapshot if isinstance(settings_snapshot, Mapping) else {}
    root = resolve_effective_spotter_forms_dir(settings.get('js8_forms_path', ''),
                                               settings.get('legacy_js8_forms_path', ''))
    try:
        paths = []
        with os.scandir(root) as entries:
            for entry in entries:
                match = FORM_FILE_RE.fullmatch(Path(entry.name).stem)
                if match and entry.name.lower().endswith('.txt') and entry.is_file():
                    paths.append((entry.name, Path(entry.path), 'F!' + match.group(1).upper()))
                    if len(paths) > MAX_SPOTTER_IMPORT_FILES:
                        raise ValueError('Spotter form catalog exceeds the discovery limit')
        if not paths:
            raise ValueError('Spotter form catalog contains no forms')
        catalog = {}
        for _, path, code in sorted(paths):
            with path.open('rb') as stream:
                data = stream.read(MAX_SPOTTER_FORM_BYTES + 1)
            if len(data) > MAX_SPOTTER_FORM_BYTES:
                raise ValueError(f'Spotter form {code} exceeds the size limit')
            text = data.decode('utf-8-sig')
            first = next((line.strip() for line in text.splitlines() if line.strip()), '')
            if '|' not in first or first.rsplit('|', 1)[1].strip().upper() != code:
                raise ValueError(f'Invalid Spotter form header in {code}')
            choices = tuple(tuple((token.upper(), label) for token, label in field.options)
                            for field in parse_spotter_form_fields(text) if field.kind == 'choice')
            if code in catalog:
                raise ValueError(f'Duplicate Spotter form {code}')
            # Tokens map one transmitted character to one choice. Ambiguous
            # choices must not be interpreted as selected content.
            if any(not options or any(len(token) != 1 or not token.isalnum() or not label for token, label in options)
                   for options in choices):
                raise ValueError(f'Invalid Spotter form choices in {code}')
            catalog[code] = choices
        return MappingProxyType(catalog)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f'Spotter form catalog unavailable: {root}') from exc


def augment_form_values(payload, catalog):
    """Return a detached payload with only explicit selected choice meanings."""
    intelligence = payload.intelligence if isinstance(payload.intelligence, Mapping) else {}
    items = intelligence.get('items_v1')
    body = items.get('text') if isinstance(items, Mapping) else ''
    body = body if isinstance(body, str) and body.strip() else payload.body_preview
    if not isinstance(body, str):
        return payload
    body = _transport_body(body)
    if not _FORMS.match(body):
        body = _FORM_ROUTE.sub('', directed_js8_payload(body))
    header = _FORMS.match(body)
    if not header:
        return payload
    form = header[1].upper()
    head, newline, rest = body.partition('\n')
    if newline and rest.startswith(('Response Code:', 'Spotter Token:')):
        attributes = rest.partition('\nUnparsed Text:')[0]
        codes = [line.partition(':')[2].strip().upper() for line in attributes.splitlines()
                 if line.startswith('Response Code:')]
        response = codes[0] if len(codes) == 1 else ''
    elif newline and head.strip() == header[0] and (rest.startswith('\n') or not rest):
        response = ''
    else:
        content = _DATECODE.sub('', body[header.end():]).strip()
        response = content.split(maxsplit=1)[0].upper() if content else ''
    if not re.fullmatch(r'[A-Z0-9]+', response):
        return payload
    code = 'F!' + form
    declared = _FORMS.match(str(payload.message_type or '').strip())
    if declared and declared[1].upper() != form:
        return payload
    if not form or code in _BUILTIN or code not in catalog or not response:
        return payload
    choices = catalog[code]
    if len(response) > len(choices):
        return payload
    selected = []
    for token, options in zip(response, choices):
        meanings = [text for option, text in options if token == option]
        if len(meanings) != 1:
            return payload
        selected.append(meanings[0])
    entities = dict(payload.entities) if isinstance(payload.entities, Mapping) else {}
    existing = entities.get('inbox_keyword_values', ())
    if not isinstance(existing, (list, tuple)):
        existing = ()
    entities['inbox_keyword_values'] = tuple(value for value in existing if isinstance(value, str)) + tuple(selected)
    return replace(payload, entities=entities)
