"""Readable retained-form excerpts; source text, offsets and classification stay intact."""
from __future__ import annotations

import re

_MESSAGE = re.compile(r'(?m)^:mg:(?:\d+[ \t]+)?')
_FIELD = re.compile(r'(?m)^L\d{1,3},')
_TAG = re.compile(r'(?m)^:([A-Za-z][A-Za-z0-9_]*):(?:\d+[ \t]+)?')


def readable_report_text(text: str) -> str:
    """Decode a display copy only, with no source reads or inferred facts.

    Known FLMsg body/custom fields get priority. Unknown forms retain their
    payload field labels rather than guessing which field is the narrative.
    Plain traffic and manually split bulletin items pass through unchanged.
    """
    value = str(text or '')
    if not value.lstrip().lower().startswith('<flmsg>'):
        return value
    match = _MESSAGE.search(value)
    if match:
        value = value[match.end():]
        # Custom-form L fields carry literal escaped newlines. Prefer its
        # longest field, as bulletin detection already does, for the excerpt.
        fields = list(_FIELD.finditer(value))
        if fields:
            spans = [(m.end(), fields[n+1].start() if n+1 < len(fields) else len(value))
                     for n, m in enumerate(fields)]
            start, end = max(spans, key=lambda span: span[1]-span[0])
            value = value[start:end]
    else:
        fields = list(_TAG.finditer(value))
        payload = []
        for n, field in enumerate(fields):
            if field.group(1).lower() in ('hdr_fm', 'hdr_ed', 'hdr_to'):
                continue
            end = fields[n+1].start() if n+1 < len(fields) else len(value)
            body = value[field.end():end].strip()
            if body:
                payload.append(field.group(1) + ': ' + body)
        if not payload:
            return 'FLMsg form — open retained source to review content'
        value = '\n'.join(payload)
    return value.replace('\\n', '\n').strip() or 'FLMsg form — open retained source to review content'
