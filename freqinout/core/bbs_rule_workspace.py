"""Worker-only, per-rule drafts and optimistic BBS rule commits."""
from contextlib import closing
import hashlib
import json

from freqinout.core.sqlite_utils import connect_sqlite, connect_sqlite_readonly
from freqinout.core.varac_bbs_library_store import save_station_bbs_sweeper_rules
from freqinout.core.varac_bbs_sweeper import load_bbs_sweeper_rules, bbs_sweeper_rules_to_data

PREFIX = 'bbs_rule_draft_v1:'


class RuleConflict(ValueError):
    pass


def _normalized(rows):
    return bbs_sweeper_rules_to_data(load_bbs_sweeper_rules(rows))


def _key(ident):
    if not isinstance(ident, str) or not ident or len(ident) > 200:
        raise ValueError('A stable rule identity is required.')
    return PREFIX + ident


def _saved(conn):
    row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_sweeper_rules_json'").fetchone()
    if row is None:
        return None
    value = json.loads(row[0])
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError('Saved rule collection is unreadable; it was retained unchanged.')
    return value


def _legacy_signature(conn):
    profiles = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='device_profiles'").fetchone():
        columns = {row[1] for row in conn.execute('PRAGMA table_info(device_profiles)')}
        if 'varac_bbs_sweeper_rules_v1' in columns:
            profiles = conn.execute('SELECT id,varac_bbs_sweeper_rules_v1 FROM device_profiles ORDER BY id').fetchall()
    setting = conn.execute('SELECT value FROM kv WHERE key=?', ('varac_bbs_sweeper_rules_v1',)).fetchone() if conn.execute("SELECT 1 FROM sqlite_master WHERE name='kv'").fetchone() else None
    return hashlib.sha256(json.dumps((profiles, setting), sort_keys=True).encode()).hexdigest()


def _legacy_rules(conn):
    """Read all legacy owners in the same transaction as their signature.

    The station setting is the runtime fallback; radio-owned collections are
    retained too so first station Save cannot discard another radio's rules.
    Ambiguous identities require explicit resolution rather than choosing one.
    """
    candidates = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='kv'").fetchone():
        row = conn.execute('SELECT value FROM kv WHERE key=?', ('varac_bbs_sweeper_rules_v1',)).fetchone()
        if row:
            candidates.append(row[0])
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='device_profiles'").fetchone():
        columns = {row[1] for row in conn.execute('PRAGMA table_info(device_profiles)')}
        if 'varac_bbs_sweeper_rules_v1' in columns:
            candidates.extend(row[0] for row in conn.execute('SELECT varac_bbs_sweeper_rules_v1 FROM device_profiles ORDER BY id'))
    result = {}
    for candidate in candidates:
        if not candidate:
            continue
        if isinstance(candidate, str):
            candidate = json.loads(candidate)
        if not isinstance(candidate, list):
            raise ValueError('Legacy rule collection needs review; it was retained unchanged.')
        normalized = _normalized(candidate)
        if len(normalized) != len(candidate):
            raise ValueError('Legacy rule needs review; it was retained unchanged.')
        for raw, prepared in zip(candidate, normalized):
            row = dict(raw, id=prepared['id'])
            prior = result.get(row['id'])
            if prior is not None and prior != row:
                raise ValueError('Different legacy rules share an identity. Existing rules were retained; resolve their identities before initialization.')
            result[row['id']] = row
    return list(result.values())


def load_rule_workspace(db_path):
    with closing(connect_sqlite_readonly(db_path)) as conn:
        conn.execute('BEGIN')
        saved = _saved(conn)
        legacy_signature = _legacy_signature(conn)
        legacy_rules = _legacy_rules(conn) if saved is None else []
        drafts = {}
        draft_rows = conn.execute('SELECT key,value FROM kv WHERE key LIKE ?', (PREFIX + '%',)).fetchall() if conn.execute("SELECT 1 FROM sqlite_master WHERE name='kv'").fetchone() else ()
        for key, value in draft_rows:
            try:
                raw = json.loads(value)
                if isinstance(raw, dict):
                    drafts[key[len(PREFIX):]] = raw
            except (ValueError, TypeError):
                # Retain unreadable evidence; never erase it while loading.
                continue
    revision = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
    return dict(saved=saved or [], initialized=saved is not None, drafts=drafts, revision=revision, legacy_signature=legacy_signature, legacy_rules=legacy_rules)


def save_rule_draft(db_path, rule_id, raw):
    key = _key(rule_id)
    if not isinstance(raw, dict):
        raise ValueError('Rule draft must be an object.')
    data = dict(raw, id=rule_id)
    with closing(connect_sqlite(db_path)) as conn, conn:
        conn.execute('INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)',
                     (key, json.dumps(data, sort_keys=True)))


def discard_rule_draft(db_path, rule_id):
    with closing(connect_sqlite(db_path)) as conn, conn:
        conn.execute('DELETE FROM kv WHERE key=?', (_key(rule_id),))


def _commit(db_path, rule_id, raw, expected, *, delete=False, bootstrap=None):
    _key(rule_id)
    if not delete:
        if not isinstance(raw, dict) or not str(raw.get('name') or '').strip():
            raise ValueError('Enter a rule name before saving.')
        rows = _normalized([dict(raw, id=rule_id)])
        if len(rows) != 1:
            raise ValueError('The rule could not be prepared.')
        proposed = rows[0]
        if 'source_families' in raw:
            proposed['source_families'] = [family for family in raw['source_families'] if family in ('varac_bbs','flmsg','flamp')]
        if raw.get('enabled') and not proposed['source_families']:
            raise ValueError('Choose at least one source for an enabled rule.')
        rule = load_bbs_sweeper_rules(rows)[0]
        if rule.enabled and (not rule.ready_to_apply or not rule.source_families):
            raise ValueError('An enabled rule needs sources, destinations and a sender or text match.')
    with closing(connect_sqlite(db_path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            saved = _saved(conn)
            if saved is None:
                if not bootstrap or bootstrap.get('signature') != _legacy_signature(conn) or bootstrap.get('rules') != _legacy_rules(conn):
                    raise RuleConflict('Legacy rules changed or need reviewed initialization. Existing rules and this draft were retained unchanged.')
                saved = list(bootstrap['rules'])
            current = next((row for row in saved if row.get('id') == rule_id), None)
            if current != expected:
                raise RuleConflict('This saved rule changed. Your draft is retained; refresh and compare before saving again.')
            if not delete and current is not None:
                proposed = dict(current, **proposed)
            updated = []
            found = False
            for row in saved:
                if row.get('id') == rule_id:
                    found = True
                    if not delete:
                        updated.append(proposed)
                else:
                    updated.append(row)
            if not delete and not found:
                updated.append(proposed)
            save_station_bbs_sweeper_rules(conn, updated)
            conn.execute('DELETE FROM kv WHERE key=?', (_key(rule_id),))
            conn.commit()
            return updated
        except BaseException:
            conn.rollback()
            raise


def save_rule(db_path, rule_id, raw, expected=None, bootstrap=None):
    return _commit(db_path, rule_id, raw, expected, bootstrap=bootstrap)


def delete_rule(db_path, rule_id, expected=None, bootstrap=None):
    return _commit(db_path, rule_id, None, expected, delete=True, bootstrap=bootstrap)


def save_rule_batch(db_path, rules, expected):
    """Explicit batch review, preserving drafts not included in this commit."""
    for row in rules:
        if row.get('enabled') and 'source_families' in row and not set(row['source_families']) & {'varac_bbs','flmsg','flamp'}:
            raise ValueError('Choose at least one source for every enabled staged rule.')
    proposed = _normalized(rules)
    for rule in load_bbs_sweeper_rules(proposed):
        if rule.enabled and (not rule.ready_to_apply or not rule.source_families):
            raise ValueError('Every enabled staged rule needs sources, destinations and a match.')
    with closing(connect_sqlite(db_path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            current = _saved(conn)
            if current is None or current != expected:
                raise RuleConflict('Saved rules changed. Staged rules and drafts are retained for comparison.')
            save_station_bbs_sweeper_rules(conn, rules)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
