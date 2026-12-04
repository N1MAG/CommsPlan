"""Freeze structured status evidence from the selected report population only."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping

from freqinout.core.intelligence_receipts import contains_rrsr
from freqinout.core.js8_spotter_decode import split_spotter_form_text, parse_spotter_bracket_fields
from freqinout.core.js8_spotter_status import classify_spotter_status

_FORMS = {'104', '301', '304', '701B', '701C'}
_TABLES = {'spotter_traffic', 'commstat_artifacts', 'sitrep_events'}
_STATUSES = {'red', 'yellow', 'green', 'unknown'}


def _field(value, name, default=''):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _obj(value):
    if isinstance(value, Mapping):
        return dict(value)
    try:
        result = json.loads(value or '{}')
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _stamp(value):
    try:
        v = float(value or 0)
        return v if math.isfinite(v) and 0 < v <= 253402300799 else 0.0
    except (ValueError, TypeError):
        return 0.0


def _status(value):
    return {'1': 'green', '2': 'yellow', '3': 'red', '4': 'unknown', '5': 'unknown',
            'g': 'green', 'y': 'yellow', 'r': 'red', 'green': 'green',
            'yellow': 'yellow', 'red': 'red', 'unknown': 'unknown'}.get(str(value or '').strip().lower(), 'unknown')


def _location(value):
    text = ' '.join(str(value or '').strip().upper().split())
    return text[:80] if re.fullmatch(r"[A-Z0-9][A-Z0-9 .,'-]{0,79}", text) else ''


def _native_refs(conn, parent, allowed, tables):
    result = set()
    for ref in allowed:
        match = re.fullmatch(r'(spotter_traffic|commstat_artifacts|sitrep_events):([0-9]+)', str(ref))
        if match:
            result.add((match.group(1), int(match.group(2))))
    if result and not any(str(x).startswith('receipt:') for x in allowed):
        return sorted(result)
    if 'message_external_refs' not in tables or not parent:
        return sorted(result)
    cols = {r[1] for r in conn.execute('PRAGMA table_info(message_external_refs)')}
    if not {'message_id', 'source_id', 'external_kind', 'external_key', 'metadata_json'} <= cols:
        return sorted(result)
    # An item-only source reference identifies its exact parent; receipts, when
    # present, narrow the parent to the included native references.
    receipts = {str(x) for x in allowed if str(x).startswith('receipt:')}
    sql = 'SELECT * FROM message_external_refs WHERE message_id=?'
    for row in _rows(conn, sql, (parent,)):

        token = 'receipt:' + str(row['source_id']) + ':' + str(row['external_kind']) + ':' + str(row['external_key'])
        if receipts and token not in receipts:
            continue
        meta = {}
        if 'message_sources' in tables:
            scols = {r[1] for r in conn.execute('PRAGMA table_info(message_sources)')}
            if {'source_id', 'provenance_json'} <= scols:
                source = _rows(conn, 'SELECT provenance_json FROM message_sources WHERE source_id=?', (row['source_id'],))
                if source:
                    meta.update(_obj(source[0]['provenance_json']))
        meta.update(_obj(row.get('metadata_json')))
        kind = str(row.get('external_kind') or '')
        table = str(meta.get('source_table') or {'spotter_message': 'spotter_traffic', 'commstat_artifact': 'commstat_artifacts', 'sitrep_event': 'sitrep_events'}.get(kind, ''))
        rid = meta.get('row_id') or row.get('external_key')
        if table in _TABLES and str(rid).isdigit() and int(rid) > 0:
            result.add((table, int(rid)))
    return sorted(result)


def _classify(table, row, entry, *, whole_parent=False):
    payload = _obj(row.get('payload_json') or row.get('raw_payload_json'))
    raw = str(row.get('raw_text') or payload.get('raw_text') or payload.get('msgtxt') or '')
    if contains_rrsr(raw, row.get('body_text'), row.get('remarks_text'), _field(entry, 'body_text'), _field(entry, 'excerpt')):
        return None
    subtype = str(row.get('subtype') or '').upper()
    if table == 'spotter_traffic' or subtype.startswith('SPOTTER_'):
        form, response, _, _ = split_spotter_form_text(raw)
        form = str(form or row.get('form_id') or payload.get('form_id') or subtype.removeprefix('SPOTTER_')).upper().removeprefix('F!')
        response = response or str(payload.get('responses') or '')
        if form not in _FORMS or not response:
            return None
        if not re.fullmatch(r'[1-5]+', response):
            response = ''
        status, _, basis = classify_spotter_status(form, response)
        basis = 'Spotter ' + form + ' ' + basis
    elif table == 'commstat_artifacts':
        if str(row.get('artifact_kind') or '').upper() not in {'STATREP', 'SITREP'} or subtype not in {'COMMSTAT_12', 'COMMSTAT_FWD'}:
            return None
        status = _status(row.get('status_label'))
        basis = 'CommStat explicit overall status'
    else:
        if subtype not in {'COMMSTAT_12', 'COMMSTAT_FWD'}:
            return None
        status = _status(row.get('overall_status'))
        basis = 'CommStat explicit overall status'
    # A selected segment must itself contain its Spotter form. Whole-parent
    # entries have no item_id and use the native source directly.
    if _field(entry, 'item_id') and not whole_parent:
        selected = str(_field(entry, 'body_text') or '')
        evidence = raw or str(row.get('body_text') or row.get('remarks_text') or '')
        if not evidence.strip() or evidence.strip() not in selected:
            return None
    fields = parse_spotter_bracket_fields(raw) if raw else {}
    body = ' '.join((raw, str(row.get('body_text') or ''), str(row.get('remarks_text') or '')))
    state_field = re.search(r'(?i)\b(?:state|st)\s*(?:[:=]|\[)\s*([A-Z]{2})\b', body)
    state = _location(fields.get('ST') or (state_field.group(1) if state_field else '') or payload.get('reported_state') or (payload.get('state') if payload.get('state_confidence') == 'explicit' else ''))
    if not state and str(row.get('state_confidence') or '').lower() == 'explicit':
        state = _location(row.get('state_code'))
    country = _location(fields.get('CC') or payload.get('reported_country') or payload.get('country'))
    origin = str(payload.get('relay_origin') or payload.get('origin_call') or payload.get('cssr_from') or row.get('from_call') or '').strip().upper()
    relay = str(payload.get('relay_via') or row.get('relay_via') or '').strip().upper()
    if subtype == 'COMMSTAT_FWD' and not (payload.get('relay_origin') or payload.get('origin_call') or payload.get('cssr_from')):
        origin = ''
    if relay and relay == origin and not (payload.get('relay_origin') or payload.get('origin_call') or payload.get('cssr_from')):
        # Spotter's historical direct-reception marker can equal its author.
        if table != 'spotter_traffic':
            origin = ''
    if not re.fullmatch(r'[A-Z0-9/]{3,32}', origin):
        origin = ''
    return status if status in _STATUSES else 'unknown', basis, state, country, origin


def freeze_status_sources(conn, entries):
    """Resolve exact native references within the caller's read transaction."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {t: {r[1] for r in conn.execute('PRAGMA table_info(' + t + ')')} for t in _TABLES & tables}
    records, skipped, cache, parent_cache = [], 0, {}, {}
    for entry in entries:
        entry_id = str(_field(entry, 'message_id'))
        parent = str(_field(entry, 'parent_message_id') or entry_id)
        refs = tuple(_field(entry, 'source_refs', ()) or ())
        item_id = str(_field(entry, 'item_id'))
        if str(_field(entry, 'traffic_context')).lower() == 'test' or _field(entry, 'context_conflicted', False) or (item_id and not _field(entry, 'body_complete', False)):
            skipped += 1
            continue
        whole_parent = False
        if item_id and {'message_intelligence_parents', 'message_intelligence_items'} <= tables:
            if parent not in parent_cache:
                rows = _rows(conn, '''SELECT p.is_bulletin, COUNT(i.item_id) AS n, MIN(i.item_id) AS sole_id
                    FROM message_intelligence_parents p LEFT JOIN message_intelligence_items i ON i.parent_id=p.parent_id
                    WHERE p.parent_id=? GROUP BY p.parent_id''', (parent,))
                parent_cache[parent] = rows[0] if rows else None
            evidence = parent_cache[parent]
            whole_parent = bool(evidence and not evidence['is_bulletin'] and evidence['n'] == 1 and evidence['sole_id'] == item_id)
        found = False
        for table, rid in _native_refs(conn, parent, refs, tables):
            if table not in columns or 'id' not in columns[table]:
                continue
            key = (table, rid)
            if key not in cache:
                rows = _rows(conn, 'SELECT * FROM ' + table + ' WHERE id=?', (rid,))
                cache[key] = rows[0] if rows else None
            row = cache[key]
            classified = _classify(table, row, entry, whole_parent=whole_parent) if row else None
            if not classified:
                continue
            status, basis, state, country, origin = classified
            records.append({'entry_id': entry_id, 'origin': origin, 'state': state, 'country': country,
                            'status': status, 'event_ts': _stamp(row.get('event_ts') or row.get('utc_ts') or _field(entry, 'event_ts')),
                            'received_ts': _stamp(_field(entry, 'received_ts')), 'source_refs': [f'{table}:{rid}'],
                            'classification_basis': basis})
            found = True
        if not found:
            skipped += 1
    records.sort(key=lambda r: (r['entry_id'], r['event_ts'], r['received_ts'], r['source_refs']))
    return {'version': 1, 'records': records, 'skipped_entries': skipped}


def status_summary_line(data, excluded_ids=()):
    excluded = set(excluded_ids)
    records = [r for r in data.get('records', ()) if r.get('entry_id') not in excluded]
    if not records:
        return ''
    origins, unattributed = defaultdict(list), []
    for r in records:
        (origins[r['origin']] if r.get('origin') else unattributed).append(r)
    groups = defaultdict(lambda: defaultdict(int))
    unknown_time = 0
    for rows in origins.values():
        # Receipt time does not resolve conflicts about the same reported event
        # time, nor does it order a report whose event time is missing.
        missing_time = any(not _stamp(r.get('event_ts')) for r in rows)
        if missing_time:
            unknown_time += 1
            tied = rows
        else:
            newest = max(_stamp(r.get('event_ts')) for r in rows)
            tied = [r for r in rows if _stamp(r.get('event_ts')) == newest]
        states = {r.get('state', '') for r in tied}; countries = {r.get('country', '') for r in tied}
        location = (next(iter(countries)) if len(countries) == 1 else '', next(iter(states)) if len(states) == 1 else '')
        statuses = {r.get('status', 'unknown') for r in tied}
        status = next(iter(statuses)) if not missing_time and len(statuses) == 1 else 'unknown'
        groups[location][status] += 1
    parts = []
    for (country, state), counts in sorted(groups.items()):
        label = (country or 'Unknown country') + (' / ' + state if state else ' / Unknown state')
        parts.append(f"{label}: R {counts['red']} Y {counts['yellow']} G {counts['green']} ? {counts['unknown']}")
    if unknown_time:
        parts.append(f'{unknown_time} station(s) with unknown event time')
    if unattributed:
        parts.append(f'{len({r["entry_id"] for r in unattributed})} unattributed report(s)')
    return 'Reporting stations, latest within selected period — ' + '; '.join(parts)
