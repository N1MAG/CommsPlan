"""Detached NET source resolution shared by scheduler and outlook workers.

This module never reads, saves, repairs or assigns a plan. A saved composed
window remains the command window; source enrichment supplies omitted values.
"""
from __future__ import annotations

import json
import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass

from freqinout.core.fldigi_tuning import tuning_preset_json
from freqinout.core.net_source_identity import net_source_identity
from freqinout.core.schedule_projection import _row_signature, _segment_raw
from freqinout.core.schedule_source_inputs import ScheduleSourceError


@dataclass(frozen=True)
class NetSources:
    rows: tuple
    strict: bool = False
    legacy_actions: bool = False
    dependency: str = ''
    enrich: bool = True


def _list(value, description):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError) as exc:
        raise ScheduleSourceError(f'Invalid {description}') from exc
    if not isinstance(value, (list, tuple)):
        raise ScheduleSourceError(f'Invalid {description}')
    if len(value) > 50_000:
        raise ScheduleSourceError(f'{description} exceeds supported row capacity')
    return value


def sources_for_plan(plan, *, settings, plans, live_rows):
    """Resolve only the declared local schedule dependency, never a library."""
    refs = _list(plan.get('source_refs', plan.get('source_refs_json', [])), 'plan source dependencies')
    if any(not isinstance(ref, str) for ref in refs):
        raise ScheduleSourceError('Invalid plan source dependencies')
    selected = list(dict.fromkeys(ref.split(':', 1)[1] for ref in refs if ref.startswith('hf_net_schedule:')))
    if len(selected) > 1:
        raise ScheduleSourceError('Multiple Net schedule dependencies; review the plan sources')
    if not selected:
        # Only an explicit legacy dependency participates in command-time
        # source revision checks. An unlinked snapshot cannot gain new intent.
        return NetSources(tuple(dict(row) for row in live_rows), legacy_actions=True, enrich='hf_nets' in refs)
    ident = selected[0]
    if ident == '__no_nets__':
        return NetSources((), True, False, ident)
    if ident == '__live__':
        return NetSources(tuple(dict(row) for row in live_rows), True, True, ident)
    if ident.startswith('plan:'):
        matches = [row for row in plans if str(row.get('id')) == ident[5:]
                   and str(row.get('category') or '').strip().lower() == 'hf_net_schedule']
        if len(matches) != 1:
            raise ScheduleSourceError(f'Net schedule source unavailable or ambiguous: {ident}')
        source = matches[0]
        rows = _list(source.get('schedule_refs', source.get('schedule_refs_json', [])), 'Net source rows')
    else:
        sets = _list(settings.get('freqplanner_hf_net_schedule_sets', []), 'named Net schedules')
        matches = [row for row in sets if isinstance(row, Mapping) and str(row.get('id')) == ident]
        if len(matches) != 1:
            raise ScheduleSourceError(f'Net schedule source unavailable or ambiguous: {ident}')
        rows = _list(matches[0].get('rows', []), 'Net source rows')
    if any(not isinstance(row, Mapping) for row in rows):
        raise ScheduleSourceError('Invalid Net source row')
    return NetSources(tuple(dict(row) for row in rows), True, False, ident)


def _choice(value):
    if value is None or value == '':
        return None
    if value is True or value == 1 or str(value).lower() == 'true':
        return True
    if value is False or value == 0 or str(value).lower() == 'false':
        return False
    raise ValueError('Invalid JS8 participation choice')


def _source_index(sources):
    index = {}
    try:
        for row in sources.rows:
            raw = _segment_raw(row, 'NET', _row_signature(row, 'NET'))
            index.setdefault(raw['source_key'], []).append(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return index


def resolve_net_reference(ref, sources, *, _index=None):
    """Return (effective window, verified source); preserve explicit overrides.

    Ambiguous declared dependencies hold the lane. An old standalone snapshot
    may remain a snapshot, but cannot gain inferred values or source actions.
    """
    # Internal recurrence provenance is derived here, never accepted from a
    # saved fragment or a hand-edited import.
    ref = {key: value for key, value in ref.items() if key not in
           {'_net_source_day_offset', '_net_source_start_utc', '_net_source_identity', '_net_source_continuity'}}
    def unresolved(reason):
        if sources.strict:
            raise ScheduleSourceError(reason)
        return dict(ref), None
    if sources.legacy_actions and str(ref.get('source_table') or '').lower() not in {'', 'net_schedule_tab', 'net_schedule'}:
        return unresolved('Net reference is not a local schedule source')
    key = ref.get('source_key')
    if not key:
        ident = ref.get('source_row_id') or ref.get('id')
        key = f'NET:{ident}' if ident else ''
    if key and not isinstance(key, str):
        return unresolved('Invalid Net source key; review the plan sources')
    index = _index if _index is not None else _source_index(sources)
    if index is None:
        return unresolved('Invalid Net source identity; review the source schedule')
    matches = index.get(key, []) if key else []
    if len(matches) != 1:
        return unresolved('Net source missing or ambiguous; review the plan sources')
    saved = matches[0]
    if 'resource_id' in ref and str(ref['resource_id'] or '') != str(saved.get('resource_id') or ''):
        return unresolved('Net source resource changed; review the plan sources')
    comparison = dict(saved, **ref)
    # These fields belong to the composed occurrence, not its authoring row.
    for name in ('day_utc', 'start_utc', 'end_utc', 'target_scope',
                 'target_device_profile_id', 'target_operating_profile_id', 'early_checkin'):
        comparison[name] = saved.get(name)
    try:
        if net_source_identity(comparison) != net_source_identity(saved):
            return unresolved('Net source values changed; review the plan sources')
        if 'tx_coordination_js8' in ref and _choice(ref['tx_coordination_js8']) != _choice(saved.get('tx_coordination_js8')):
            return unresolved('Net source participation changed; review the plan sources')
        tuning_preset_json(saved.get('fldigi_tuning_json', '{}'))
        if 'fldigi_tuning_json' in ref:
            tuning_preset_json(ref['fldigi_tuning_json'])
    except (TypeError, ValueError, OverflowError):
        return unresolved('Invalid Net source settings; review the source schedule')
    if not sources.enrich:
        return dict(ref), dict(saved)
    effective = dict(saved, **ref)
    original_day = str(saved.get('day_utc') or 'ALL').strip().upper()
    fragment_day = str(ref.get('day_utc') or 'ALL').strip().upper()
    daily = original_day in {'ALL', 'DAILY'} or str(saved.get('recurrence') or '').upper() == 'DAILY'
    weekdays = ('SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT')
    same_day = daily or original_day[:3] == fragment_day[:3]
    next_day = daily or (original_day[:3] in weekdays and fragment_day[:3] == weekdays[(weekdays.index(original_day[:3]) + 1) % 7])
    def minute(value):
        hour, minute = map(int, str(value).split(':'))
        if not 0 <= hour < 24 or not 0 <= minute < 60:
            raise ValueError('Invalid source window')
        return hour * 60 + minute
    try:
        original_start, original_end = minute(saved['start_utc']), minute(saved['end_utc'])
        fragment_start = minute(ref['start_utc'])
        effective['_net_source_day_offset'] = int(next_day and original_end <= original_start and fragment_start < original_end)
        effective['_net_source_start_utc'] = saved['start_utc']
        effective['_net_source_identity'] = net_source_identity(saved)
    except (KeyError, TypeError, ValueError):
        return unresolved('Invalid Net source window; review the source schedule')
    if 'early_checkin' not in ref:
        if ref.get('start_utc') != saved.get('start_utc') or not same_day:
            effective['early_checkin'] = 0
    return effective, dict(saved)


def net_source_occurrence_start(row, fragment_start):
    """Canonical event identity only; never expand a command's saved window."""
    if fragment_start is None or '_net_source_start_utc' not in row:
        return fragment_start
    hour, minute = map(int, row['_net_source_start_utc'].split(':'))
    return (fragment_start - dt.timedelta(days=row['_net_source_day_offset'])).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


def resolve_net_references(refs, sources):
    """Prove only a complete adjacent midnight seam can share apply history.

    Separate saved windows after a gap remain separate commands even when
    they originated from one reusable source. No interval is filled or widened.
    """
    index = _source_index(sources)
    if index is None:
        if sources.strict:
            raise ScheduleSourceError('Invalid Net source identity; review the source schedule')
        return [resolve_net_reference(ref, sources, _index={}) for ref in refs]
    resolved = [resolve_net_reference(ref, sources, _index=index) for ref in refs]
    groups = {}
    days = ('SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT')
    for row, saved in resolved:
        day = str(row.get('day_utc') or '')[:3].upper()
        if saved is None or '_net_source_identity' not in row or day not in days:
            continue
        anchor = (days.index(day) - row['_net_source_day_offset']) % 7
        command = tuple(str(row.get(key)) for key in ('frequency', 'band', 'mode', 'vfo', 'fldigi_mode',
            'fldigi_offset', 'fldigi_tuning_json', 'primary_js8call_group', 'tx_coordination_js8',
            'target_scope', 'target_device_profile_id', 'target_operating_profile_id'))
        key = (row['_net_source_identity'], anchor, command)
        groups.setdefault(key, []).append((row, saved))
    for key, pair in groups.items():
        if len(pair) != 2:
            continue
        first = next((item for item in pair if item[0]['_net_source_day_offset'] == 0), None)
        second = next((item for item in pair if item[0]['_net_source_day_offset'] == 1), None)
        if first is None or second is None:
            continue
        left, source = first
        right, _ = second
        if (left['start_utc'] == source['start_utc'] and left['end_utc'] == '00:00'
                and right['start_utc'] == '00:00' and right['end_utc'] == source['end_utc']):
            continuity = (*key[0], 'adjacent_midnight', key[1])
            left['_net_source_continuity'] = right['_net_source_continuity'] = continuity
    return resolved
