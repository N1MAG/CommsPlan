"""UTC eligibility for bounded map reads, separate from raw source evidence."""
from __future__ import annotations

import datetime as dt
import re

UTC = dt.timezone.utc
# Stored projection timestamps use extended ISO. Unsupported/ambiguous grammar
# is unknown evidence, not something to reinterpret using a receipt fallback.
_EXTENDED = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?$')


def parse_observation_utc(value: object) -> dt.datetime | None:
    text = str(value or '')
    if not _EXTENDED.fullmatch(text):
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def observation_instant(event: object, receipt: object, *, as_of: dt.datetime) -> dt.datetime | None:
    event_text = str(event or '')
    receipt_text = str(receipt or '')
    instant = parse_observation_utc(event_text if event_text else receipt_text)
    if instant is None or instant > as_of:
        return None
    if receipt_text:
        received = parse_observation_utc(receipt_text)
        if received is None or received > as_of:
            return None
    return instant


def candidate_date_bounds(since: dt.datetime | None, until: dt.datetime) -> tuple[str, str]:
    """Extended ISO's local date can differ from UTC by at most one day."""
    low = max(dt.date.min, since.date() - dt.timedelta(days=1)) if since and since.date() > dt.date.min else '0001-01-01'
    high = until.date() + dt.timedelta(days=2) if until.date() < dt.date(9999, 12, 30) else '9999-12-31~'
    return str(low), str(high)
