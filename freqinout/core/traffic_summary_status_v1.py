"""Opt-in frozen status policy for newly generated report snapshots.

Absence of the versioned diagnostic preserves historical saved renderings.
Native source resolution happens only on the generating worker's connection.
"""
from dataclasses import replace
import datetime as dt

from freqinout.core.intelligence_status_summary import freeze_status_sources, status_summary_line
from freqinout.core.traffic_airtime import estimate_airtime_seconds

STATUS_KEY = 'station_status_v1'
STATUS_PREFIX = 'Reporting stations, latest within selected period — '


def freeze_status_diagnostics(conn, entries, diagnostics=None):
    result = dict(diagnostics or {})
    result.pop(STATUS_KEY, None)
    data = freeze_status_sources(conn, entries)
    if data['records']:
        result[STATUS_KEY] = data
    return result


def _data(snapshot):
    data = snapshot.item_diagnostics.get(STATUS_KEY)
    if data is not None and (snapshot.schema_version < 3 or data.get('version') != 1):
        raise ValueError('Unsupported frozen station status policy')
    return data


def _insert(text, lines):
    original = text.splitlines()
    # Keep the protected identity/header and final station signature intact.
    index = next((n for n, line in enumerate(original) if line == '[COMPUTED COUNTS]'), len(original)-1)
    original[index:index] = lines
    return '\n'.join(original) + '\n'


def status_brief(snapshot, result, *, target_minutes=1.5, excluded_ids=()):
    data = _data(snapshot)
    line = status_summary_line(data, excluded_ids) if data else ''
    if not line:
        return result
    text = _insert(result.text, [line])
    target = target_minutes * 60
    if estimate_airtime_seconds(text) > target and not any(l.startswith('EXTENDED — exceeds target:') for l in text.splitlines()):
        text = _insert(text, ['EXTENDED — exceeds target: developments and reported station status retained; narrow topic or period.'])
    accounting = dict(result.accounting, target_seconds=target, station_status_policy=1)
    return replace(result, text=text, accounting=accounting, airtime_seconds=estimate_airtime_seconds(text))


def status_detailed(snapshot, text, *, excluded_ids=()):
    data = _data(snapshot)
    line = status_summary_line(data, excluded_ids) if data else ''
    if not line:
        return text
    excluded = set(excluded_ids)
    refs = {e.message_id: f'R{n:03d}' for n, e in enumerate(snapshot.entries, 1)}
    rows = [line, 'STATUS SOURCE RECORDS — selected reports; latest per station counted above.']
    for record in data['records']:
        if record['entry_id'] in excluded:
            continue
        stamp = float(record.get('event_ts') or 0)
        try:
            event = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime('%Y-%m-%d %H:%MZ') if stamp else 'unknown event time'
        except (OverflowError, OSError, ValueError):
            event = 'unknown event time'
        rows.append('Status source ' + '; '.join((refs.get(record['entry_id'], 'Unknown source'),
            record['origin'] or 'Unattributed', record['status'], record['country'] or 'Country unreported',
            record['state'] or 'State unreported', event, record['classification_basis'])))
    return _insert(text, rows)
