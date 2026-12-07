"""Read-state presentation aliases without rewriting native message statuses."""
from __future__ import annotations


def message_status_label(value: object) -> str:
    text = str(value or '').strip()
    return 'UNREAD' if text.upper() in {'NEW', 'UNREAD'} else 'READ' if text.upper() == 'READ' else text


def message_status_values(value: object) -> tuple[str, ...]:
    text = str(value or '').strip()
    return ('NEW', 'UNREAD') if text.upper() in {'NEW', 'UNREAD'} else (text,)


def message_status_choices(values) -> tuple[str, ...]:
    return tuple(sorted({message_status_label(value) for value in values if str(value or '').strip()}))
