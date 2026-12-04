"""Detached Week canvas preparation using the existing schedule projection."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from freqinout.core.schedule_projection import ScheduleSegment, build_blended_schedule_projection
from freqinout.core.plan_view_focus import activity_categories
from freqinout.core.local_net_models import LocalNetSchedule
from freqinout.core.local_net_recurrence import MAX_HORIZON_DAYS, project_occurrences

UTC = dt.timezone.utc
_DAYS = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')
_LIMIT = 500


@dataclass(frozen=True)
class WeekCanvasData:
    days: tuple[dict, ...]
    activities: tuple[dict, ...]
    cells: tuple[ScheduleSegment | None, ...]
    title: str
    status: str
    timezone_name: str = "UTC"
    display_timezone: object = UTC


def _sunday(day):
    return day - dt.timedelta(days=(day.weekday() + 1) % 7)


def _minute(value):
    try:
        hour, minute = str(value).split(':', 1)
        return int(hour) * 60 + int(minute)
    except (TypeError, ValueError):
        return None


def _repeat(segment):
    raw = segment.raw
    text = str(raw.get('recurrence') or segment.recurrence or 'Weekly').strip()
    normalized = text.upper()
    if normalized == 'DAILY' or (segment.source == 'HF' and normalized == 'WEEKLY'
                                 and str(raw.get('day_utc') or raw.get('day') or '').strip().upper() == 'ALL'):
        return 'Daily', True
    if normalized == 'WEEKLY': return 'Weekly', True
    if normalized == 'BI-WEEKLY':
        return f"Bi-Weekly · offset {raw.get('biweekly_offset_weeks') or 0}", True
    if normalized in {'PERIODIC', 'MONTHLY'}:
        weeks = str(raw.get('month_weeks') or '').strip()
        return f'Periodic · weeks {weeks or "not specified"}', bool(weeks)
    return f'{text or "Unknown"} · needs review', False


def _source_label(segment):
    return {'HF': 'Daily baseline', 'NET': 'Net overlay', 'SOP': 'SOP condition'}.get(segment.source, 'Source · needs review')


def build_week_canvas(hf_rows, net_rows, sop_rows, policy_rows, *, reference_utc, timezone_name='UTC', show_local=True, week_offset=0, base_projection=None, local_entries=()):
    if not isinstance(reference_utc, dt.datetime) or reference_utc.utcoffset() is None:
        raise ValueError('reference_utc must be timezone-aware')
    if type(week_offset) is not int or not -8 <= week_offset <= 8:
        raise ValueError('week_offset must be between -8 and 8')
    warning = ''
    if show_local:
        try:
            zone = ZoneInfo(timezone_name or 'UTC')
            basis = timezone_name or 'UTC'
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            zone, basis = UTC, 'UTC'
            warning = 'Timezone unavailable; showing UTC.'
    else:
        zone, basis = UTC, 'UTC'
    reference = reference_utc.astimezone(zone)
    monday = reference.date() - dt.timedelta(days=reference.weekday()) + dt.timedelta(weeks=week_offset)
    start = dt.datetime.combine(monday, dt.time.min, zone).astimezone(UTC)
    end = dt.datetime.combine(monday + dt.timedelta(days=7), dt.time.min, zone).astimezone(UTC)
    days = tuple({'date': (monday + dt.timedelta(days=i)).isoformat(),
                  'label': (monday + dt.timedelta(days=i)).strftime('%a %d %b'),
                  'today': (monday + dt.timedelta(days=i)) == reference.date()} for i in range(7))
    # A Saturday source split at Sunday belongs to the preceding UTC week.
    # Include that week when the display starts on Sunday UTC; the oracle
    # determines whether its Saturday recurrence actually applies.
    first = _sunday(start.date())
    if start.weekday() == 6:
        first -= dt.timedelta(days=7)
    last = _sunday((end - dt.timedelta(microseconds=1)).date())
    occurrences = []
    week = first
    while week <= last:
        projection = (base_projection if getattr(base_projection, 'week_start_utc', None) == week else
                      build_blended_schedule_projection(hf_rows, net_rows, sop_rows, policy_rows, week_start_utc=week))
        for original in projection.source_segments:
            segment = deepcopy(original)
            day = week + dt.timedelta(days=_DAYS.index(segment.day_utc.title()))
            raw_start = str(segment.raw.get('start_utc') or segment.raw.get('start') or '')
            raw_end = str(segment.raw.get('end_utc') or segment.raw.get('end') or '')
            raw_start_minute, raw_end_minute = _minute(raw_start), _minute(raw_end)
            wraps_midnight = (raw_start_minute is not None and raw_end_minute is not None
                              and raw_start_minute >= raw_end_minute and raw_start_minute != 0)
            # The oracle splits Saturday overnight at Sunday but labels both
            # with one projection week. Place the continuation on next Sunday.
            if segment.day_utc.upper() == 'SUNDAY' and segment.start_minute == 0 and wraps_midnight:
                occurrence_start = segment.raw.get('occurrence_start_utc')
                occurrence_end = segment.raw.get('occurrence_end_utc')
                try:
                    occ_start = dt.datetime.fromisoformat(str(occurrence_start).replace('Z', '+00:00'))
                    occ_end = dt.datetime.fromisoformat(str(occurrence_end).replace('Z', '+00:00'))
                    if occ_start.utcoffset() is None or occ_end.utcoffset() is None:
                        raise ValueError('Occurrence provenance must include timezone')
                    occ_start, occ_end = occ_start.astimezone(UTC), occ_end.astimezone(UTC)
                    sunday_start = dt.datetime.combine(day, dt.time.min, UTC)
                    belongs_to_sunday = occ_start < sunday_start + dt.timedelta(minutes=segment.end_minute) and occ_end > sunday_start
                except (TypeError, ValueError):
                    belongs_to_sunday = False
                if not belongs_to_sunday:
                    day += dt.timedelta(days=7)
            a = dt.datetime.combine(day, dt.time.min, UTC) + dt.timedelta(minutes=segment.start_minute)
            b = dt.datetime.combine(day, dt.time.min, UTC) + dt.timedelta(minutes=segment.end_minute)
            a, b = max(a, start), min(b, end)
            while a < b:
                local_start = a.astimezone(zone)
                next_midnight = dt.datetime.combine(local_start.date() + dt.timedelta(days=1), dt.time.min, zone).astimezone(UTC)
                piece_end = min(b, next_midnight)
                local_end = piece_end.astimezone(zone)
                ending = '24:00' if local_end.date() != local_start.date() and local_end.time() == dt.time.min else local_end.strftime('%H:%M')
                source = _source_label(segment)
                repeat, supported = _repeat(segment)
                raw = segment.raw
                name = str(raw.get('action_label') or segment.net_name or segment.profile_name or segment.group_name or segment.label)
                what = str(raw.get('action_label') or raw.get('description') or raw.get('comment') or source)
                where = ' · '.join(x for x in (segment.band, segment.frequency, segment.mode) if x) or 'Location not specified'
                stable_source = raw.get('source_key') or raw.get('source_row_id') or segment.row_signature
                identity = json.dumps([segment.source, stable_source, raw.get('target_scope'),
                                       raw.get('target_device_profile_id'), raw.get('target_operating_profile_id'),
                                       a.isoformat(), piece_end.isoformat()], sort_keys=True, default=str, separators=(',', ':'))
                key = hashlib.sha256(identity.encode('utf-8')).hexdigest()
                identity_text = str(raw.get('source_key') or raw.get('source_row_id') or segment.row_signature or 'unidentified source')
                reason = f'{source} · {repeat} · {identity_text}. Review the source and edit scope before changes.'
                if segment.start_minute == 0 and wraps_midnight:
                    reason += ' Continued from previous UTC day.'
                if local_start.date() != (dt.datetime.combine(day, dt.time.min, UTC) + dt.timedelta(minutes=segment.start_minute)).astimezone(zone).date():
                    reason += ' Continued from previous day.'
                start_label = local_start.strftime('%H:%M')
                if local_start.utcoffset() != local_end.utcoffset():
                    start_label += ' ' + local_start.strftime('%z')
                    ending += ' ' + local_end.strftime('%z')
                occurrences.append((a, piece_end, key, segment, dict(key=key, date=local_start.date().isoformat(), title=name,
                    time=f'{start_label}–{ending}', where=where, what=what, source_label=source,
                    repeat=repeat, editable=supported, reason=reason,
                    start_utc=a.isoformat(), end_utc=piece_end.isoformat(),
                    categories=tuple(sorted(activity_categories(segment.source))))))
                a = piece_end
        week += dt.timedelta(days=7)
    invalid_local = 0
    for entry in local_entries:
        try:
            if isinstance(entry, dict) and set(entry) == {'warning'}:
                notice = entry['warning']
                if not isinstance(notice, str) or not notice.strip():
                    raise ValueError('Invalid Local Net warning')
                warning = ' '.join(x for x in (warning, notice.strip()) if x)
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get('schedule'), LocalNetSchedule):
                raise ValueError('Invalid Local Net input')
            schedule = entry['schedule']
            if not schedule.enabled:
                continue
            where = entry.get('where') or 'Location not specified'
            health = entry.get('health') or ''
            if not isinstance(where, str) or not isinstance(health, str):
                raise ValueError('Invalid Local Net display metadata')
            # The shared projector scans only one prior calendar day. Start
            # earlier for long reminders so ongoing occurrences are retained.
            query_start = start - dt.timedelta(minutes=schedule.duration_minutes)
            horizon = max(1, int((end - query_start + dt.timedelta(days=1) - dt.timedelta(microseconds=1)).total_seconds() // 86400))
            if horizon > MAX_HORIZON_DAYS:
                raise ValueError('Local Net duration exceeds the bounded outlook')
            local_rows = project_occurrences(schedule, query_start, horizon_days=horizon)
            for occurrence in local_rows:
                a, b = max(occurrence.start_utc, start), min(occurrence.end_utc, end)
                while a < b:
                    local_start = a.astimezone(zone)
                    midnight = dt.datetime.combine(local_start.date() + dt.timedelta(days=1), dt.time.min, zone).astimezone(UTC)
                    piece_end = min(b, midnight)
                    local_end = piece_end.astimezone(zone)
                    ending = '24:00' if local_end.date() != local_start.date() and local_end.time() == dt.time.min else local_end.strftime('%H:%M')
                    begin = local_start.strftime('%H:%M')
                    if local_start.utcoffset() != local_end.utcoffset():
                        begin += ' ' + local_start.strftime('%z')
                        ending += ' ' + local_end.strftime('%z')
                    repeat = {'one_time': 'One time', 'weekly': 'Weekly', 'daily': 'Daily', 'biweekly': 'Bi-Weekly', 'periodic': 'Periodic'}[schedule.recurrence]
                    identity = json.dumps(['LOCAL', occurrence.occurrence_key, a.isoformat(), piece_end.isoformat()], separators=(',', ':'))
                    key = hashlib.sha256(identity.encode()).hexdigest()
                    reason = 'Local net reminder only; it does not tune, transmit, launch software, or change radio ownership.'
                    if health:
                        reason += ' ' + health
                    if a > occurrence.start_utc:
                        reason += ' Continued from an earlier time.'
                    card = dict(key=key, date=local_start.date().isoformat(), title=schedule.name,
                        time=f'{begin}–{ending}', where=where,
                        what=schedule.participation_notes or 'Review this manual Local Net reminder.',
                        source_label='Local net · reminder only', repeat=repeat, editable=True,
                        reason=reason, start_utc=a.isoformat(), end_utc=piece_end.isoformat(),
                        owner='LOCAL', local_schedule_key=schedule.local_net_schedule_key,
                        commandable=False, categories=tuple(sorted(activity_categories('LOCAL', sop_id=schedule.sop_id))))
                    occurrences.append((a, piece_end, key, None, card))
                    a = piece_end
        except (ValueError, TypeError, KeyError, OverflowError):
            invalid_local += 1
    if invalid_local:
        warning = ' '.join(x for x in (warning, f'{invalid_local} Local Net reminder(s) could not be displayed; review Local Nets.') if x)
    occurrences.sort(key=lambda x: (x[0], x[1], x[2]))
    counts = Counter(item[2] for item in occurrences)
    ordinals = Counter()
    for _, _, key, _, card in occurrences:
        if counts[key] > 1:
            ordinals[key] += 1
            card['key'] = f'{key}-{ordinals[key]}'
            card['editable'] = False
            card['reason'] += ' Identical source entries need review before editing.'
    total = len(occurrences)
    if total > _LIMIT:
        warning = ' '.join(x for x in (warning, f'Showing {_LIMIT} of {total} activities; refine the selected sources.') if x)
    selected = occurrences[:_LIMIT]
    return WeekCanvasData(days, tuple(x[4] for x in selected), tuple(x[3] for x in selected),
                          f'{monday:%d %b} – {monday + dt.timedelta(days=6):%d %b} · {basis}', warning, basis, zone)
