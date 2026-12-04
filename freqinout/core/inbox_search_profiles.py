"""Worker-only, profile-local named Inbox searches; no message/settings writes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import time
import unicodedata
import uuid

from freqinout.core.sqlite_utils import connect_sqlite_readonly

TABLE = 'inbox_search_profiles'
_FIELDS = frozenset(('focus', 'age', 'groups', 'sources', 'show_all_groups', 'search',
                     'type', 'status', 'from', 'to', 'hide_types', 'watch', 'conditions',
                     'keywords', 'keyword_mode', 'intel_status', 'intel_topic',
                     'traffic_action', 'map_context'))
_TEXT = ('focus', 'search', 'type', 'status', 'from', 'to', 'intel_status',
         'intel_topic', 'traffic_action')


def normalize_search(criteria):
    """Validate a complete snapshot; never broaden a corrupt saved search."""
    if not isinstance(criteria, dict) or set(criteria) != _FIELDS:
        raise ValueError('This saved search has incomplete or unsupported filters.')
    value = json.loads(json.dumps(criteria, ensure_ascii=False, allow_nan=False))
    for key in _TEXT:
        if not isinstance(value[key], str) or len(value[key]) > 2048:
            raise ValueError('This saved search contains an invalid text filter.')
    # Empty startup controls and hydrated no-filter captions mean the same
    # thing. Canonicalize on read as well as Save, without rewriting records.
    for key, caption in (('type', 'MSG Type...'), ('status', 'Status...')):
        if value[key] == caption:
            value[key] = ''
    if value['focus'] not in ('all', 'new', 'forms', 'spotter', 'commstat', 'js8call', 'mesh', 'varac', 'local_ncs', 'bbs'):
        raise ValueError('This saved search contains an unsupported Focus.')
    age = value['age']
    if not ((type(age) is int) or
            (isinstance(age, list) and len(age) == 2 and all(type(n) is int for n in age))):
        raise ValueError('This saved search contains an invalid received period.')
    if isinstance(age, list) and (any(n < 0 for n in age) or (age[1] and age[0] > age[1])):
        raise ValueError('This saved search contains an invalid received period.')
    for key in ('groups', 'sources', 'hide_types', 'conditions', 'keywords'):
        items = value[key]
        if key in ('groups', 'sources') and items is None:
            continue
        if (not isinstance(items, list) or len(items) > 500 or
                any(not isinstance(s, str) or not s.strip() or len(s) > 2048 for s in items)):
            raise ValueError('This saved search contains an invalid selection.')
        value[key] = list(dict.fromkeys(items))
    if set(value['conditions']) - {'red', 'yellow', 'green', 'unknown'}:
        raise ValueError('This saved search contains an unsupported condition.')
    watch = value['watch']
    if watch is not None and (not isinstance(watch, list) or len(watch) > 500 or
                             any(type(n) is not int or n <= 0 for n in watch)):
        raise ValueError('This saved search contains an invalid Watch selection.')
    if type(value['show_all_groups']) is not bool or value['keyword_mode'] not in ('any', 'all'):
        raise ValueError('This saved search contains an unsupported filter mode.')
    context = value['map_context']
    if (not isinstance(context, dict) or
            set(context) - {'state_filter', 'grid_filter', 'fema_region_filter', 'concern_only'} or
            any((type(v) is not bool if k == 'concern_only' else not isinstance(v, str))
                for k, v in context.items())):
        raise ValueError('This saved search contains an unsupported map constraint.')
    return value


def _name(value):
    if not isinstance(value, str):
        raise ValueError('Enter a search name.')
    value = ' '.join(unicodedata.normalize('NFKC', value).split())
    if not value or len(value) > 80 or any(ord(c) < 32 for c in value):
        raise ValueError('Use a search name of 1–80 characters.')
    return value


def _records(conn):
    rows = conn.execute(f'SELECT id,name,criteria_json,updated FROM {TABLE} ORDER BY name_key,id LIMIT 51').fetchall()
    if len(rows) > 50:
        raise ValueError('There are more than 50 saved searches.')
    records = []
    for identity, name, raw, updated in rows:
        if len(raw) > 65536:
            raise ValueError('A saved search is too large to load safely.')
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1:
            raise ValueError('A saved search needs a newer CommsPlan version.')
        revision = hashlib.sha256((name + '\0' + raw + '\0' + str(updated)).encode()).hexdigest()
        records.append(dict(id=identity, name=name, criteria=normalize_search(data.get('criteria')), revision=revision))
    return tuple(records)


def manage_inbox_searches(db_path, action='list', *, search_id='', name='', criteria=None, expected_revision=None):
    """One short transaction; caller supplies the verified active traffic DB.

    Caller owns worker scheduling and result fencing. This store never chooses
    a profile or searches filesystem locations for a database.
    """
    if action not in ('list', 'save', 'rename', 'delete'):
        raise ValueError('Unsupported saved-search action.')
    if not isinstance(search_id, str) or len(search_id) > 64:
        raise ValueError('Invalid saved-search identity.')
    if action in ('save', 'rename'):
        name = _name(name)
    payload = normalize_search(criteria) if action == 'save' else None
    if action == 'list':
        if not Path(db_path).is_file():
            return dict(searches=(), selected_id='')
        conn = connect_sqlite_readonly(db_path, timeout=.5)
    else:
        # Do not create a traffic database in a mistyped/non-active profile.
        if not Path(db_path).is_file():
            raise ValueError('The active profile database is unavailable. Retry after Inbox has loaded.')
        conn = sqlite3.connect(db_path, timeout=.5)
    try:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
        if action == 'list':
            return dict(searches=_records(conn) if exists else (), selected_id='')
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(f'CREATE TABLE IF NOT EXISTS {TABLE}(id TEXT PRIMARY KEY,name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,criteria_json TEXT NOT NULL,updated REAL NOT NULL)')
        records = _records(conn)
        current = next((r for r in records if r['id'] == search_id), None)
        if search_id and (current is None or current['revision'] != expected_revision):
            raise ValueError('This saved search changed or was removed. Reload before changing it.')
        if action in ('save', 'rename') and any(r['name'].casefold() == name.casefold() and r['id'] != search_id for r in records):
            raise ValueError('That name is already saved. Update that search or choose another name.')
        if action == 'save':
            if not search_id and len(records) >= 50:
                raise ValueError('Save at most 50 Inbox searches.')
            search_id = search_id or str(uuid.uuid4())
            raw = json.dumps(dict(version=1, criteria=payload), ensure_ascii=False, allow_nan=False)
            if len(raw) > 65536:
                raise ValueError('This search has too many filters to save.')
            conn.execute(f'INSERT INTO {TABLE} VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,name_key=excluded.name_key,criteria_json=excluded.criteria_json,updated=excluded.updated',
                         (search_id, name, name.casefold(), raw, time.time()))
        elif action == 'rename':
            if not current:
                raise ValueError('Select a saved search to rename.')
            conn.execute(f'UPDATE {TABLE} SET name=?,name_key=?,updated=? WHERE id=?', (name, name.casefold(), time.time(), search_id))
        else:
            if not current:
                raise ValueError('Select a saved search to delete.')
            conn.execute(f'DELETE FROM {TABLE} WHERE id=?', (search_id,))
            search_id = ''
        result = dict(searches=_records(conn), selected_id=search_id)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
