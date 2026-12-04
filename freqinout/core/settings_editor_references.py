"""Read-only reference checks for retained Settings administrative editors."""
import hashlib
import json
import sqlite3

SCOPES = {
    'auth': ('_js8_msg_auth_selected_id', '_js8_msg_auth_key_rows'),
    'expect_policy': ('_js8_expect_policy_selected_id', '_js8_expect_policy_rows'),
    'expect_entry': ('_js8_expect_entry_selected_id', '_js8_expect_entry_rows'),
}


def fingerprint(row):
    stable = {key:value for key,value in row.items() if key not in {
        'usage_count', 'created_ts', 'updated_ts', 'allow_policy_name', 'auto_reply_state', 'manual_send_available',
        'allowed_callsigns', 'allowed_groups', 'trusted_operator_groups', 'blocked_callsigns', 'source_radio_ids'}}
    if 'key_scope' in stable:
        stable['key_scope'] = stable['key_scope'] or 'signing'
    return hashlib.sha256(json.dumps(stable, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _unpack(value):
    if not isinstance(value, dict):
        return value
    if set(value) == {'map'}:
        return {_unpack(key):_unpack(item) for key,item in value['map']}
    raise ValueError('Unsupported saved editor reference.')


def reference_conflicts(envelope):
    change = ((envelope.get('payload') or {}).get('changes') or {}).get('owner:_settings_editor_bases')
    if not change:
        return []
    bases = _unpack(change['value'])
    if not isinstance(bases, dict) or set(bases) - set(SCOPES):
        return ['Saved Settings editor references have an unsupported format.']
    from freqinout.core.js8_expect_store import default_expect_db_path, list_expect_allow_policies, list_expect_entries
    conflicts = []
    for scope, reference in bases.items():
        owner_id = reference.get('id') if isinstance(reference, dict) else None
        if type(owner_id) is not int or owner_id < 0:
            conflicts.append('Invalid saved '+scope+' editor identity.')
            continue
        if owner_id == 0:
            continue
        try:
            row = None
            if scope == 'auth':
                path = default_expect_db_path()
                if path.exists():
                    with sqlite3.connect(path.as_uri()+'?mode=ro', uri=True) as conn:
                        conn.row_factory = sqlite3.Row
                        result = conn.execute("SELECT id,group_name,callsign,label,key_text,enabled,notes,COALESCE(key_scope,'signing') AS key_scope FROM js8_msg_auth_keys WHERE id=?", (owner_id,)).fetchone()
                        row = dict(result) if result else None
            else:
                rows = (list_expect_allow_policies(policy_ids=[owner_id]) if scope == 'expect_policy'
                        else list_expect_entries(entry_id=owner_id, limit=1))
                row = rows[0] if rows else None
            if row is None or fingerprint(row) != reference.get('fingerprint'):
                conflicts.append(scope+' record '+str(owner_id)+' changed or was removed. Review its saved draft before continuing.')
        except (sqlite3.Error, ValueError, OSError):
            conflicts.append('Could not verify '+scope+' record '+str(owner_id)+'. Its saved draft is preserved.')
    return conflicts


def verify_editor_write(conn, scope, expected, owner_id, *, natural_match=None):
    """Check the original editor record while holding the caller's write lock."""
    if expected is None:
        return
    if not isinstance(expected, dict) or expected.get('id') != owner_id:
        raise ValueError('The editor record identity changed. Reopen the saved record before saving.')
    if owner_id == 0:
        if natural_match is not None:
            raise ValueError('A record with this identity already exists. Open it for review; the new draft is preserved.')
        return
    table = {'auth':'js8_msg_auth_keys', 'expect_policy':'js8_expect_allow_policies',
             'expect_entry':'js8_expect_entries'}[scope]
    cursor = conn.execute('SELECT * FROM '+table+' WHERE id=?', (owner_id,))
    row = cursor.fetchone()
    values = dict(zip((column[0] for column in cursor.description), row)) if row is not None else None
    if values is None or fingerprint(values) != expected.get('fingerprint'):
        raise ValueError('The saved record changed or was removed. Your draft is preserved; reopen and review before saving.')
