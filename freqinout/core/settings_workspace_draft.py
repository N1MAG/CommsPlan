"""Revision-fenced Settings workspace retention, never configuration publication.

One stable record per CP profile. Detached raw UI and owner state are stored in
kv, separately from runtime configuration. All entry points belong on workers.
"""
from copy import deepcopy
import json

from freqinout.core.configuration_edit_session import ConfigurationConflict

KEY = 'settings_workspace_draft_v1'
VERSION = 1
MAX_BYTES = 4 * 1024 * 1024


def _decode(raw):
    if raw is None:
        return {'version': VERSION, 'revision': 0, 'payload': None}
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_BYTES:
        raise ValueError('The Settings draft exceeds the supported size. It has been preserved.')
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get('version') != VERSION
            or type(value.get('revision')) is not int or value['revision'] < 0
            or (value.get('payload') is not None and not isinstance(value['payload'], dict))):
        raise ValueError('The Settings draft format is unsupported. It has been preserved.')
    payload = value.get('payload')
    if payload is not None and (not isinstance(payload.get('session_id'), str)
            or not payload['session_id'] or not isinstance(payload.get('changes'), dict)):
        raise ValueError('The Settings draft is incomplete. It has been preserved.')
    return value


def _read(conn):
    row = conn.execute('SELECT value FROM kv WHERE key=?', (KEY,)).fetchone()
    return _decode(row[0] if row else None)


def load_settings_workspace(store):
    with store.connect_readonly() as conn:
        envelope = _read(conn)
    from freqinout.core.settings_editor_references import reference_conflicts
    envelope['editor_conflicts'] = reference_conflicts(envelope)
    return envelope


def retain_settings_workspace(store, request):
    """Atomically retain workspace + currently open canonical child drafts.

    A child CAS conflict rolls back the entire operation. No runtime rows,
    native files or settings cache are changed, even for invalid raw values.
    """
    request = deepcopy(request)
    expected = request['revision']
    if type(expected) is not int or expected < 0:
        raise ValueError('Invalid Settings draft revision.')
    session_id = request.get('session_id')
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('The Settings draft has no editing session.')
    payload = {'session_id': session_id, 'changes': request['changes'],
               'form_dirty':bool(request.get('form_dirty', False)),
               'pending_owned':bool(request.get('pending_owned', False))}
    encoded = json.dumps({'version': VERSION, 'revision': expected + 1,
                          'payload': payload if payload['changes'] else None},
                         ensure_ascii=False, allow_nan=False, sort_keys=True)
    if len(encoded.encode('utf-8')) > MAX_BYTES:
        raise ValueError('Settings draft is too large to retain. Keep CP open and save individual editors.')
    # Decode our detached request before taking any write locks.
    _decode(encoded)
    with store.configuration_save_transaction() as transaction:
        with store.connect() as conn:
            envelope = _read(conn)
            previous = envelope.get('payload') or {}
            if envelope['revision'] != expected:
                raise ConfigurationConflict('The Settings draft changed in another session. Keep this window open and review it.')
            if previous and previous['session_id'] not in {session_id, request.get('recovered_from')}:
                raise ConfigurationConflict('Resume or delete the previous Settings draft before replacing it.')
            child_results = []
            for child in request.get('children', []):
                if child['kind'] == 'application':
                    from freqinout.core.operator_application_configuration import retain_operator_application
                    result = retain_operator_application(store, child['payload'])
                elif child['kind'] == 'radio':
                    from freqinout.core.operator_radio_configuration import retain_operator_radio
                    result = retain_operator_radio(store, child['payload'])
                else:
                    raise ValueError('Unsupported unfinished Settings editor.')
                child_results.append(result)
            conn.execute('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (KEY, encoded))
            transaction.complete()
    return {'revision': expected + 1, 'payload': payload if payload['changes'] else None,
            'children': child_results}


def discard_settings_workspace(store, expected_revision):
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('Invalid Settings draft revision.')
    with store.configuration_save_transaction() as transaction:
        with store.connect() as conn:
            envelope = _read(conn)
            if envelope['revision'] != expected_revision:
                raise ConfigurationConflict('The Settings draft changed. Reload it before deleting.')
            result = {'version': VERSION, 'revision': expected_revision + 1, 'payload': None}
            conn.execute('INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (KEY, json.dumps(result)))
            transaction.complete()
    return result
