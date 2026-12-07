"""Read-only, profile-bound operator names for the Settings BBS lookup.

This is display metadata, never an access-policy or trust decision.
"""
import re
import sqlite3
from pathlib import Path
from freqinout.core.sqlite_utils import connect_sqlite_readonly, table_exists


def load_settings_operator_lookup(db_path):
    path = Path(db_path)
    if not path.exists():
        return ()
    merged = {}
    conn = connect_sqlite_readonly(path)
    try:
        conn.row_factory = sqlite3.Row
        for table in ('operator_checkins', 'local_operator_checkins'):
            if not table_exists(conn, table):
                continue
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
            selected = [key for key in ('callsign', 'name', 'first_name', 'last_name', 'state') if key in columns]
            if 'callsign' not in selected:
                continue
            for raw in conn.execute(f"SELECT {', '.join(selected)} FROM {table}"):
                row = dict(raw)
                token = str(row.get('callsign') or '').strip().upper()
                prefix = token.split('/')[0].strip()
                callsign = re.sub(r'[^A-Z0-9/]', '', prefix.split()[0]) if prefix else ''
                if not callsign:
                    continue
                name = str(row.get('name') or '').strip() or ' '.join(
                    str(row.get(key) or '').strip() for key in ('first_name', 'last_name')).strip()
                current = merged.setdefault(callsign, dict(callsign=callsign, name='', state=''))
                if len(name) > len(current['name']):
                    current['name'] = name
                if not current['state']:
                    current['state'] = str(row.get('state') or '').strip().upper()
        return tuple(merged[key] for key in sorted(merged))
    finally:
        conn.close()
