"""Source-calendar timing used to review published HF library entries.

This is a read-only projection, deliberately separate from commandable UTC HF
schedule rows. Publishing a source rule never changes an accepted schedule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class HfSourceCalendar:
    timezone: str
    weekdays: tuple[int, ...]
    start: str
    duration_minutes: int
    month_weeks: tuple[int, ...] = ()

    def __post_init__(self):
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ValueError("A supported source timezone is required.") from exc
        for values, low, high in ((self.weekdays, 0, 6), (self.month_weeks, 1, 5)):
            if any(
                type(value) is not int or not low <= value <= high for value in values
            ):
                raise ValueError(
                    "Invalid source-calendar weekday or monthly occurrence."
                )
        if not self.weekdays:
            raise ValueError("At least one source-calendar weekday is required.")
        if not isinstance(self.start, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d|24:00", self.start
        ):
            raise ValueError("Use HH:MM or 24:00 for a source start time.")
        if (
            type(self.duration_minutes) is not int
            or not 1 <= self.duration_minutes <= 1440
        ):
            raise ValueError("Duration must be 1–1440 elapsed minutes.")
        object.__setattr__(self, "weekdays", tuple(sorted(set(self.weekdays))))
        object.__setattr__(self, "month_weeks", tuple(sorted(set(self.month_weeks))))


@dataclass(frozen=True)
class HfSourceOccurrence:
    source_date: date
    start_utc: datetime
    end_utc: datetime


def project_hf_source_calendar(
    rule: HfSourceCalendar, after: datetime, before: datetime
) -> tuple[HfSourceOccurrence, ...]:
    """Return starts in [after,before), with cadence evaluated in the source zone.

    A nonexistent spring wall time is skipped, not moved. A repeated autumn
    wall time uses its first occurrence. Duration is elapsed time. 24:00 belongs
    to the declared source date's recurrence, then advances to next midnight.
    The bounded review horizon is at most 366 days; no external I/O is performed.
    """
    if (
        after.tzinfo is None
        or after.utcoffset() is None
        or before.tzinfo is None
        or before.utcoffset() is None
    ):
        raise ValueError("Review boundaries must include a timezone.")
    lower, upper = after.astimezone(timezone.utc), before.astimezone(timezone.utc)
    if upper <= lower or upper - lower > timedelta(days=366):
        raise ValueError("Use a positive review window of at most 366 days.")
    zone = ZoneInfo(rule.timezone)
    day = lower.astimezone(zone).date() - timedelta(days=1)
    last = upper.astimezone(zone).date()
    hour, minute = (int(part) for part in rule.start.split(":"))
    result = []
    while day <= last:
        eligible = day.weekday() in rule.weekdays and (
            not rule.month_weeks or (day.day - 1) // 7 + 1 in rule.month_weeks
        )
        if eligible:
            naive = datetime.combine(day, time()) + timedelta(
                hours=hour, minutes=minute
            )
            local = naive.replace(tzinfo=zone, fold=0)
            start = local.astimezone(timezone.utc)
            if (
                start.astimezone(zone).replace(tzinfo=None) == naive
                and lower <= start < upper
            ):
                result.append(
                    HfSourceOccurrence(
                        day, start, start + timedelta(minutes=rule.duration_minutes)
                    )
                )
        day += timedelta(days=1)
    return tuple(result)
