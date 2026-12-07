"""Redact private transport/configuration details from rendered report text.

Frozen local evidence is retained. Redactions are explicit, never silent cuts
or claims that the underlying source was complete or independently verified.
"""
import re

_PATH = re.compile(r'(?i)(?<![\w:])(?:/(?:Users|home|private|tmp|var/folders)/[^\s<>"\']+|[A-Z]:[\\/](?:[^\s<>"\']+)|\\\\[^\s<>"\']+)')
_SECRET = re.compile(r"""(?i)\b((?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|password|client[_ -]?secret)["']?\s*[:=]\s*)(?!["']?\[secret redacted\])(?:"[^"]*"|'[^']*'|[^\s;,}]+)""")
_URL_AUTH = re.compile(r'(?i)(https?://)[^\s/@:]+:[^\s/@]+@')


def public_report_text(text):
    text=_URL_AUTH.sub(r'\1[credentials redacted]@',str(text or ''))
    text=_SECRET.sub(r'\1[secret redacted]',text)
    return _PATH.sub('[private path redacted]',text)


def public_report_value(value):
    if isinstance(value,str):return public_report_text(value)
    if isinstance(value,(tuple,list)):return [public_report_value(v) for v in value]
    if isinstance(value,dict):return {k:public_report_value(v) for k,v in value.items()}
    return value
