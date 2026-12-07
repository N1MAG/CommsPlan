"""Review-only timing defaults; never rewrites a publisher or saved schedule."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class MeetingReviewWindow:
    start: datetime
    end: datetime
    defaulted: bool


def meeting_review_window(start: datetime, *, duration_minutes: int | None = None,
                          published_end: datetime | None = None,
                          ambiguity: str | None = None) -> MeetingReviewWindow:
    """Derive an editable elapsed-hour end after resolving the local start."""
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("Choose the meeting timezone before deriving its end")
    valid = []
    for fold in (0, 1):
        value = start.replace(fold=fold)
        back = value.astimezone(timezone.utc).astimezone(start.tzinfo)
        if back.replace(tzinfo=None) == start.replace(tzinfo=None):
            if not any(v.utcoffset() == value.utcoffset() for v in valid):
                valid.append(value)
    if not valid:
        raise ValueError("This local start time does not exist; choose another time")
    if len(valid) > 1:
        if ambiguity not in {"earlier", "later"}:
            raise ValueError("This local start occurs twice; choose earlier or later")
        valid.sort(key=lambda value: value.astimezone(timezone.utc))
        start = valid[0 if ambiguity == "earlier" else -1]
    else:
        start = valid[0]
    if published_end is not None:
        if published_end.tzinfo is None or published_end.utcoffset() is None:
            raise ValueError("The published end needs a timezone")
        if published_end.astimezone(timezone.utc) < start.astimezone(timezone.utc):
            raise ValueError("The published end precedes the meeting start")
        return MeetingReviewWindow(start, published_end, False)
    duration = 60 if duration_minutes is None else duration_minutes
    if type(duration) is not int or duration < 0 or duration > 1440:
        raise ValueError("Choose a meeting duration from zero to 1440 minutes")
    end = (start.astimezone(timezone.utc) + timedelta(minutes=duration)).astimezone(start.tzinfo)
    return MeetingReviewWindow(start, end, duration_minutes is None)
