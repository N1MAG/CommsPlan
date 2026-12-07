"""Source-scoped, bounded receive-history mirror; never opens a radio endpoint."""
from __future__ import annotations

import sqlite3
import math
import re

from freqinout.core.observation_time import parse_observation_utc

BATCH_SIZE = 250


def parse_activity_time(value) -> float:
    """VarAC database receive instants are UTC, including naive legacy text."""
    try:
        numeric = float(value)
    except (ValueError, TypeError):
        # VarAC17 stores .NET seven-digit fractions. Preserve source text in
        # the mirror; Python epoch instants retain its first six digits.
        text = re.sub(r"(\.\d{6})\d(?=Z|[+-]\d{2}:\d{2}$|$)", r"\1", str(value or '').strip())
        stamp = parse_observation_utc(text)
        return stamp.timestamp() if stamp else 0.0
    if not math.isfinite(numeric) or numeric <= 0:
        return 0.0
    return numeric / 1000.0 if numeric > 1e12 else numeric


def ensure_activity_schema(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE IF NOT EXISTS varac_station_activity (
        source_key TEXT NOT NULL, native_id INTEGER NOT NULL,
        event_ts REAL, callsign TEXT, event_kind TEXT, band TEXT, freq_hz REAL,
        locator TEXT, snr REAL, source_label TEXT, radio_id TEXT, radio_label TEXT,
        native_type TEXT, native_time TEXT, is_deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(source_key, native_id))''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_varac_station_activity_ts ON varac_station_activity(event_ts)')
    conn.execute('''CREATE TABLE IF NOT EXISTS varac_station_activity_progress (
        source_key TEXT PRIMARY KEY, last_id INTEGER NOT NULL DEFAULT 0,
        pending INTEGER NOT NULL DEFAULT 1, review_id INTEGER NOT NULL DEFAULT 0, head_id INTEGER NOT NULL DEFAULT 0)''')


def mirror_cq_activity(local: sqlite3.Connection, native: sqlite3.Connection, *,
                       source_key: str, source_label: str, radio_id: str = '',
                       radio_label: str = '', parse_time, on_event=None) -> int:
    """Resume independently of old ingest watermarks; preserve source collisions.

    The source is already open read-only by its existing ingest worker. Each call
    copies at most 250 new and 250 historical/review rows plus look-aheads. Native instance_id is deliberately
    unused: it is not a CP radio identifier. No old mirror is migrated/relabelled.
    """
    ensure_activity_schema(local)
    columns = {row[1] for row in native.execute('PRAGMA table_info(cqframe)')}
    if not {'id', 'cqframe_time', 'from_callsign'} <= columns:
        return 0
    progress = local.execute('SELECT last_id,pending,review_id,head_id FROM varac_station_activity_progress WHERE source_key=?',
                             (source_key,)).fetchone()
    last_id = int(progress[0]) if progress else 0
    names = ('id', 'cqframe_time', 'from_callsign', 'cqframe_type_id', 'frequency',
             'band', 'locator', 'snr', 'is_deleted')
    fields = ','.join(name if name in columns else 'NULL AS '+name for name in names)
    rows = native.execute(f'SELECT {fields} FROM cqframe WHERE id>? ORDER BY id LIMIT ?',
                          (last_id, BATCH_SIZE + 1)).fetchall()
    head_id = int(progress[3]) if progress else 0
    newest = native.execute(f'SELECT {fields} FROM cqframe WHERE id>? ORDER BY id DESC LIMIT ?',
                            (head_id, BATCH_SIZE)).fetchall()
    if newest:
        head_id = int(newest[0][0])
    reviewing = bool(progress and not progress[1] and not rows)
    if reviewing:
        # Once caught up, use otherwise idle batches to reconcile old native
        # edits/tombstones and type-LUT corrections. Never reset the ingest head.
        rows = native.execute(f'SELECT {fields} FROM cqframe WHERE id>? ORDER BY id LIMIT ?',
                              (int(progress[2]), BATCH_SIZE + 1)).fetchall()
    types = {}
    type_cols = {row[1] for row in native.execute('PRAGMA table_info(cqframe_type)')}
    if {'cqframe_type_id', 'cqframe_type'} <= type_cols:
        types = {str(row[0]): str(row[1] or '').strip().upper()
                 for row in native.execute('SELECT cqframe_type_id,cqframe_type FROM cqframe_type')}
    review_id = int(progress[2]) if progress else 0
    fields_out = ('source_key','native_id','event_ts','callsign','event_kind','band','freq_hz',
                  'locator','snr','source_label','radio_id','radio_label','native_type','native_time','is_deleted')
    mutable = fields_out[2:]
    upsert = ('INSERT INTO varac_station_activity ('+','.join(fields_out)+') VALUES ('+
              ','.join('?' for _ in fields_out)+') ON CONFLICT(source_key,native_id) DO UPDATE SET '+
              ','.join(f'{field}=excluded.{field}' for field in mutable)+' WHERE '+
              ' OR '.join(f'varac_station_activity.{field} IS NOT excluded.{field}' for field in mutable))
    seen = set()
    for ident, stamp, call, type_id, freq, band, grid, snr, deleted in newest + rows[:BATCH_SIZE]:
        if ident in seen:
            continue
        seen.add(ident)
        native_type = types.get(str(type_id), '')
        kind = {'BEACON': 'beacon', 'CQ': 'cq'}.get(native_type, 'unknown')
        event_ts = parse_time(stamp)
        is_deleted = int(str(deleted or '0').strip() not in {'', '0'})
        local.execute(upsert,
            (source_key, int(ident), event_ts, str(call or '').strip().upper(), kind,
             str(band or '').strip().upper(), freq, str(grid or '').strip().upper(), snr,
             source_label, radio_id, radio_label, native_type, str(stamp or ''),
             is_deleted))
        if on_event is not None and event_ts and event_ts > 0 and not is_deleted:
            on_event(call, event_ts, band, freq, snr)
    if rows[:BATCH_SIZE]:
        if reviewing:
            review_id = int(rows[:BATCH_SIZE][-1][0])
        else:
            last_id = int(rows[:BATCH_SIZE][-1][0])
    pending = int(progress[1]) if reviewing else int(len(rows) > BATCH_SIZE)
    if reviewing and len(rows) <= BATCH_SIZE:
        review_id = 0
    next_progress = (last_id, pending, review_id, head_id)
    if not progress or tuple(progress) != next_progress:
        local.execute('''INSERT OR REPLACE INTO varac_station_activity_progress(source_key,last_id,pending,review_id,head_id)
                         VALUES(?,?,?,?,?)''', (source_key, *next_progress))
    return len(seen)
