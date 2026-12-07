"""Pure calendar slots and stable identities for reviewed SOP obligations.

This model has no scheduler, database, GUI, device or transmission authority.
Legacy interval rules deliberately do not enter this calendar engine.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc


class CalendarError(ValueError):
    pass


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or not value.isprintable():
        raise CalendarError(f'{name} must be nonempty readable text.')
    return value.strip()


def _date(value):
    if not isinstance(value, str):
        raise CalendarError('Calendar dates must be YYYY-MM-DD.')
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise CalendarError('Calendar dates must be YYYY-MM-DD.') from exc
    if result.isoformat() != value:
        raise CalendarError('Calendar dates must be YYYY-MM-DD.')
    return result


def utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CalendarError('An explicit timezone-aware instant is required.')
    return value.astimezone(UTC)


def _levels(values):
    if (not isinstance(values, (list, tuple)) or not values
            or any(type(v) is not int or not 1 <= v <= 5 for v in values)
            or len(values) != len(set(values))):
        raise CalendarError('Applicable levels must be distinct values from 1 through 5.')
    return sorted(values)


def validate_rule(rule):
    if not isinstance(rule, dict):
        raise CalendarError('A typed timing rule is required.')
    kind = rule.get('kind')
    if not isinstance(kind, str) or kind not in {'manual', 'daily', 'weekly', 'on_entry', 'linked_occurrence'}:
        raise CalendarError('Unsupported timing rule; legacy intervals keep their existing meaning.')
    required = {'kind', 'revision'}
    optional = set()
    if kind in {'daily', 'weekly'}:
        required.update({'start_date', 'timezone', 'local_time', 'window_minutes'})
        optional.add('end_date')
    if kind == 'weekly':
        required.add('weekdays'); optional.add('weekday_count')
    if kind == 'on_entry':
        optional.add('applicable_set')
    if rule.keys() - required - optional or required - rule.keys():
        raise CalendarError('Missing or unsupported timing fields.')
    result = dict(rule, revision=_text(rule['revision'], 'Rule revision'))
    if kind == 'on_entry' and 'applicable_set' in rule:
        result['applicable_set'] = _levels(rule['applicable_set'])
    if kind not in {'daily', 'weekly'}:
        return result
    start = _date(rule['start_date'])
    if type(rule['window_minutes']) is not int or not 1 <= rule['window_minutes'] <= 1440:
        raise CalendarError('Choose an explicit task window from 1 through 1440 minutes.')
    if 'end_date' in rule:
        if _date(rule['end_date']) <= start:
            raise CalendarError('End date must be after the inclusive start date.')
    if not isinstance(rule['local_time'], str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', rule['local_time']):
        raise CalendarError('Local time must be HH:MM.')
    zone = _text(rule['timezone'], 'IANA timezone')
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise CalendarError('Choose an explicit IANA timezone.') from exc
    result['timezone'] = zone
    if kind == 'weekly':
        days = rule['weekdays']
        if (not isinstance(days, (list, tuple)) or not days
                or any(type(d) is not int or not 1 <= d <= 7 for d in days)
                or len(set(days)) != len(days)):
            raise CalendarError('Choose distinct weekdays Monday=1 through Sunday=7.')
        if 'weekday_count' in rule and (type(rule['weekday_count']) is not int
                                       or rule['weekday_count'] != len(days)):
            raise CalendarError('Choose the required number of distinct weekdays.')
        result['weekdays'] = sorted(days)
    return result


def resolve_local(day, hhmm, zone):
    """Resolve a wall clock: first fold, or first valid minute after a gap."""
    target = datetime.combine(day, time.fromisoformat(hhmm))
    # Handles ordinary DST and whole-day historical offset jumps without relying
    # on a guessed transition duration or converting a nonexistent local offset.
    for minutes in range(26 * 60 + 1):
        candidate = target + timedelta(minutes=minutes)
        valid = []
        for fold in (0, 1):
            instant = candidate.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if instant.astimezone(zone).replace(tzinfo=None) == candidate:
                valid.append(instant)
        if valid:
            return min(valid), bool(minutes)
    raise CalendarError('Could not resolve this local calendar time.')


def calendar_slots(rule, window_start, window_end):
    rule = validate_rule(rule)
    start, end = utc(window_start), utc(window_end)
    if end < start or end - start > timedelta(days=366):
        raise CalendarError('Preview windows must be ordered and at most 366 days.')
    if rule['kind'] not in {'daily', 'weekly'} or end == start:
        return ()
    zone = ZoneInfo(rule['timezone'])
    try:
        day = max(_date(rule['start_date']), start.astimezone(zone).date() - timedelta(days=1))
        stop = end.astimezone(zone).date() + timedelta(days=1)
    except OverflowError as exc:
        raise CalendarError('Preview dates are outside the supported calendar range.') from exc
    if rule.get('end_date'):
        stop = min(stop, _date(rule['end_date']) - timedelta(days=1))
    slots = []
    while day <= stop:
        if rule['kind'] == 'daily' or day.isoweekday() in rule['weekdays']:
            try:
                due, adjusted = resolve_local(day, rule['local_time'], zone)
                deadline = due + timedelta(minutes=rule['window_minutes'])
            except (OverflowError, ValueError) as exc:
                raise CalendarError('Task window is outside the supported calendar range.') from exc
            if start <= due < end:
                actual = due.astimezone(zone)
                slots.append(dict(slot_key=f'{day.isoformat()}T{rule["local_time"]}[{zone.key}]',
                    due_utc=due.isoformat(), window_end_utc=deadline.isoformat(),
                    local_date=day.isoformat(), local_time=actual.strftime('%H:%M'),
                    timezone=zone.key, utc_offset=actual.strftime('%z'), gap_adjusted=adjusted))
        if day == date.max:
            break
        day += timedelta(days=1)
    return tuple(slots)


def checked_identity(identity):
    names = {'package_id', 'procedure_id', 'action_key', 'procedure_revision', 'scope', 'rule_revision'}
    if not isinstance(identity, dict) or set(identity) != names:
        raise CalendarError('Complete package, procedure, action, revision, scope and rule identity is required.')
    return {key: _text(identity[key], key) for key in sorted(names)}


def make_occurrence(identity, kind, slot_key, due_aware, *, window_end=None, **metadata):
    identity = checked_identity(identity)
    if not isinstance(kind, str) or kind not in {'manual', 'daily', 'weekly', 'on_entry', 'linked_occurrence'}:
        raise CalendarError('Unsupported occurrence kind.')
    slot_key = _text(slot_key, 'Calendar slot or request identity')
    material = dict(identity=identity, kind=kind, slot_key=slot_key)
    encoded = json.dumps(material, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    # Metadata is an inert snapshot, not part of the idempotency key. A store
    # rejects changed content for an existing key rather than overwriting it.
    try:
        payload = json.loads(json.dumps(metadata, allow_nan=False))
    except (ValueError, TypeError) as exc:
        raise CalendarError('Occurrence metadata must be finite JSON.') from exc
    if len(json.dumps(payload)) > 131072:
        raise CalendarError('Occurrence detail exceeds the supported bound.')
    due = utc(due_aware)
    end = utc(window_end) if window_end is not None else None
    if end is not None and end <= due:
        raise CalendarError('Task deadline must be after its start; airtime is a separate setting.')
    return dict(occurrence_id=hashlib.sha256(encoded.encode()).hexdigest(), **material,
                due_utc=due.isoformat(), window_end_utc=end.isoformat() if end else None, metadata=payload)


def calendar_occurrences(identity, rule, window_start, window_end):
    rule = validate_rule(rule)
    if checked_identity(identity)['rule_revision'] != rule['revision']:
        raise CalendarError('Identity and timing rule revisions differ.')
    return tuple(make_occurrence(identity, rule['kind'], slot['slot_key'],
        datetime.fromisoformat(slot['due_utc']), window_end=datetime.fromisoformat(slot['window_end_utc']), calendar=slot)
        for slot in calendar_slots(rule, window_start, window_end))


def manual_occurrence(identity, request_id, due, *, window_end=None):
    return make_occurrence(identity, 'manual', _text(request_id, 'Manual request'), due, window_end=window_end)


def linked_occurrence(identity, source_id, source_revision, due, *, window_end=None):
    source = [_text(source_id, 'Linked source'), _text(source_revision, 'Linked revision')]
    return make_occurrence(identity, 'linked_occurrence', json.dumps(source, separators=(',', ':')), due, window_end=window_end,
                           source_id=source[0], source_revision=source[1])


def entry_transition(previous_inside, level, applicable_set):
    levels = _levels(applicable_set)
    if previous_inside is not None and type(previous_inside) is not bool:
        raise CalendarError('Previous applicability must be known true/false or unknown.')
    if level is None:
        return None, False
    if type(level) is not int or not 1 <= level <= 5:
        raise CalendarError('Condition must be a known level or Unknown.')
    inside = level in levels
    return inside, previous_inside is False and inside
