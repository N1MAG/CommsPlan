"""Bounded, source-backed recorded station activity for detached map workers.

Apps/families and events are distinct. A cached inbox/QSO/check-in row is a
recorded event, not proof of direct reception or present connectivity.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict

APPS = frozenset(('varac', 'js8call', 'fldigi'))
EVENTS = frozenset(('beacon', 'cq', 'message', 'qso', 'checkin', 'unknown'))
APP_LABELS = {'varac': 'VarAC / VARA family', 'js8call': 'JS8Call / JS8', 'fldigi': 'FLDigi / mode unknown'}
EVENT_LABELS = {'beacon': 'Beacon', 'cq': 'CQ', 'message': 'Recorded message / broadcast',
                'qso': 'Recorded QSO', 'checkin': 'Recorded check-in', 'unknown': 'Unknown event type'}
ROW_LIMIT = 3000
GRID_RE = re.compile(r'^[A-R]{2}\d{2}(?:[A-X]{2}(?:\d{2})?)?$')


def reported_grid_center(value):
    grid = str(value or '').strip().upper()
    if not GRID_RE.fullmatch(grid):
        return None
    lon = -180 + (ord(grid[0])-65)*20 + int(grid[2])*2
    lat = -90 + (ord(grid[1])-65)*10 + int(grid[3])
    width, height = 2.0, 1.0
    if len(grid) >= 6:
        width, height = 1/12, 1/24
        lon += (ord(grid[4])-65)*width
        lat += (ord(grid[5])-65)*height
    if len(grid) == 8:
        width, height = width/10, height/10
        lon += int(grid[6])*width
        lat += int(grid[7])*height
    return (lat+height/2, lon+width/2)


def normalize_call(value):
    return re.sub(r"/(P|M|MM|QRP|SOTA|ROVER|[A-Z0-9]{1,4})$", "", str(value or '').strip().upper())


def _columns(conn, table):
    return {r[1] for r in conn.execute('PRAGMA table_info('+table+')').fetchall()}


def _band_sql(band, frequency):
    # Derive a band only from that same observation's frequency, never a station
    # aggregate. Unknown frequency cannot satisfy a frequency/band constraint.
    ranges = (('160M',1800000,2000000),('80M',3500000,4000000),('60M',5000000,5500000),
              ('40M',7000000,7300000),('30M',10100000,10150000),('20M',14000000,14350000),
              ('17M',18068000,18168000),('15M',21000000,21450000),('12M',24890000,24990000),
              ('10M',28000000,29700000),('6M',50000000,54000000),('2M',144000000,148000000))
    clauses = ' '.join(f"WHEN {frequency} BETWEEN {lo} AND {hi} THEN '{label}'" for label,lo,hi in ranges)
    return f"COALESCE(NULLIF(UPPER(TRIM({band})),''),CASE {clauses} ELSE '' END)"


def load_station_activity(conn, *, as_of: float, age_seconds: int, apps=None, events=None,
                          band_filter=None, radio_labels=None, row_limit=ROW_LIMIT, callsigns=None, match_station=None):
    """Read one frozen activity scope. No schema writes, native files or endpoints.

    SQL applies all event facets before reducing repeats and limiting distinct
    evidence groups. A busy single sender cannot consume the entire display cap.
    Optional legacy columns/tables remain unknown. Other SQLite failures propagate
    to the map read budget rather than becoming successful empty data.
    """
    apps = APPS if apps is None else APPS.intersection(apps)
    events = EVENTS if events is None else EVENTS.intersection(events)
    result = {'by_call': {}, 'capped': [], 'pending': 0, 'unavailable': []}
    if not apps or not events or callsigns is not None and not callsigns:
        return result
    if not math.isfinite(as_of) or as_of <= 0:
        raise ValueError('Invalid activity asOf')
    cutoff = max(0.0, as_of - age_seconds) if age_seconds > 0 else 0.0
    radio_labels = radio_labels or {}
    by_call = defaultdict(list)
    if callsigns is not None:
        allowed_calls = frozenset(normalize_call(c) for c in callsigns)
        conn.create_function('_fio_activity_scope', 1, lambda call: int(normalize_call(call) in allowed_calls), deterministic=True)
    row_limit = max(1, min(ROW_LIMIT, int(row_limit)))
    if match_station is not None:
        conn.create_function('_fio_activity_search', 2, lambda call, grid: int(match_station(normalize_call(call), str(grid or ''))), deterministic=True)

    def read(table, app, required, fields, *, predicate='1', extra_args=()):
        if app not in apps:
            return
        cols = _columns(conn, table)
        if not required <= cols:
            result['unavailable'].append(table)
            return
        # field expressions may be column-dependent, but never input SQL.
        f = fields(cols)
        stamp, kind = f['stamp'], f['event_kind']
        where = [f'{stamp}>0', f'{stamp}>=?', f'{stamp}<=?', predicate,
                 kind+' IN ('+','.join('?' for _ in events)+')']
        params = [cutoff, as_of, *extra_args, *sorted(events)]
        if callsigns is not None:
            where.append('_fio_activity_scope('+f['callsign']+')=1')
        if match_station is not None:
            where.append('_fio_activity_search('+f['callsign']+','+f['grid']+')=1')
        band = band_filter or {}
        if band.get('type') == 'band':
            where.append(_band_sql(f['band'],f['freq'])+'=?');params.append(str(band.get('value') or '').upper())
        elif band.get('type') == 'freq':
            target = float(band.get('value') or 0) * 1_000_000
            where.append(f"{f['freq']} BETWEEN ? AND ?");params.extend((target-1000,target+1000))
        projected = ','.join(expr+' AS '+key for key,expr in f.items())
        # Keep separate source/radio/type/grid records for a station. Latest
        # usable location can survive a newer matching record without a locator.
        partition = ','.join((f"UPPER(TRIM({f['callsign']}))", kind, f['source_key'], f['radio_id'], f['grid']))
        sql = (f'SELECT * FROM (SELECT {projected}, ROW_NUMBER() OVER (PARTITION BY {partition} '
               f'ORDER BY {stamp} DESC,{f["ident"]} DESC) AS seq FROM {table} WHERE '+
               ' AND '.join(where)+') WHERE seq=1 ORDER BY stamp DESC,ident DESC LIMIT ?')
        cursor = conn.execute(sql, (*params,row_limit+1))
        names = [x[0] for x in cursor.description]
        rows = cursor.fetchall()
        if len(rows) > row_limit:
            result['capped'].append(table)
        for values in rows[:row_limit]:
            row = dict(zip(names,values))
            call = normalize_call(row['callsign'])
            # Do not turn recipient/mentions/protocol fragments into stations.
            if not re.fullmatch(r'[A-Z0-9/]{3,20}',call) or not re.search(r'[A-Z]',call):
                continue
            stamp_value = float(row['stamp'] or 0)
            if not math.isfinite(stamp_value) or not cutoff <= stamp_value <= as_of:
                continue
            grid = str(row['grid'] or '').strip().upper()
            source_radio = str(row['radio_id'] or '')
            row.update(callsign=call,stamp=stamp_value,app=app,app_label=APP_LABELS[app],
                       event_label=EVENT_LABELS.get(row['event_kind'],EVENT_LABELS['unknown']),
                       grid=grid if GRID_RE.fullmatch(grid) else '',
                       radio_label=str(row['radio_label'] or radio_labels.get(source_radio) or ''),
                       source_label=str(row['source_label'] or APP_LABELS[app]))
            for key in ('seq',):row.pop(key,None)
            by_call[call].append(row)

    def base(**kwargs):
        value = dict(callsign="''",stamp='0',event_kind="'unknown'",band="''",freq='NULL',
                     grid="''",radio_id="''",radio_label="''",source_key="''",source_label="''",ident='rowid')
        value.update(kwargs);return value

    if 'varac' in apps and events & {'beacon','cq','unknown'}:
        read('varac_station_activity','varac',{'callsign','event_ts','event_kind','source_key','native_id'},
             lambda c:base(callsign='callsign',stamp='event_ts',event_kind='event_kind',band='band',freq='freq_hz',
                           grid='locator',radio_id='radio_id',radio_label='radio_label',source_key='source_key',
                           source_label='source_label',ident='native_id'),predicate='COALESCE(is_deleted,0)=0')
        if _columns(conn,'varac_station_activity_progress'):
            result['pending'] = int(conn.execute('SELECT COUNT(*) FROM varac_station_activity_progress WHERE pending<>0').fetchone()[0])
    if 'varac' in apps and events & {'qso','message'}:
        cols = _columns(conn,'varac_messages')
        pred = "COALESCE(is_deleted,0)=0 AND (source IN ('qso','broadcast') OR (source='vmail' AND UPPER(folder_label)='INBOX'))" if 'folder_label' in cols else "COALESCE(is_deleted,0)=0 AND source IN ('qso','broadcast')"
        if 'is_deleted' not in cols:
            pred = pred.replace('COALESCE(is_deleted,0)=0 AND ', '')
        read('varac_messages','varac',{'from_call','ts','source','id'},
             lambda c:base(callsign='from_call',stamp='ts',event_kind="CASE WHEN source='qso' THEN 'qso' ELSE 'message' END",
                           band='band' if 'band' in c else "''",freq='freq_hz' if 'freq_hz' in c else 'NULL',
                           source_key='ingest_source_key' if 'ingest_source_key' in c else "''",ident='id',
                           source_label="'VarAC recorded history'"),predicate=pred)
    if 'js8call' in apps:
        js8cols = _columns(conn,'js8_messages')
        js8predicate = "UPPER(COALESCE(msg_type,'')) NOT LIKE 'TX%'" if 'msg_type' in js8cols else '1'
        if 'received_ts' in js8cols:
            js8predicate += ' AND (received_ts IS NULL OR received_ts<=0 OR received_ts<='+str(float(as_of))+')'
        read('js8_messages','js8call',{'from_call','utc_ts','id'},
             lambda c:base(callsign="COALESCE(NULLIF(rx_sender,''),from_call)" if 'rx_sender' in c else 'from_call',
                           stamp='utc_ts',event_kind="'message'",band='rx_band' if 'rx_band' in c else "''",
                           freq='rx_freq_hz' if 'rx_freq_hz' in c else 'NULL',
                           source_key='source_key' if 'source_key' in c else "''",
                           radio_id='source_radio_id' if 'source_radio_id' in c else "''",ident='id',
                           source_label="'JS8 inbox record'"),predicate=js8predicate)
        read('js8_callsign_stats','js8call',{'callsign','last_seen_ts'},
             lambda c:base(callsign='callsign',stamp='last_seen_ts',event_kind="'unknown'",
                           band='last_band' if 'last_band' in c else "''",freq='last_freq_hz' if 'last_freq_hz' in c else 'NULL',
                           source_key='last_source_id' if 'last_source_id' in c else "''",
                           radio_id='last_source_radio_id' if 'last_source_radio_id' in c else "''",
                           source_label="'JS8 latest activity summary'"))
    read('fldigi_checkins','fldigi',{'callsign','last_seen_ts'},
         lambda c:base(callsign='callsign',stamp='last_seen_ts',event_kind="'checkin'",
                       source_label="'FLDigi recorded check-in'"))
    for call, entries in by_call.items():
        entries.sort(key=lambda e:(-e['stamp'],e['app'],str(e['source_key']),str(e['ident'])))
        located = next((e for e in entries if e['grid']),None)
        result['by_call'][call] = {'events':entries[:8], 'latest':entries[0],
                                  'grid':located['grid'] if located else '',
                                  'grid_stamp':located['stamp'] if located else None,
                                  'event_groups':len(entries), 'as_of':as_of}
    return result
