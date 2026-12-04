"""Bounded, pure classification of candidate report content.

This module never changes or opens an original artifact. A non-text or
uncertain result must remain available to the Inbox, but is not report text.
"""
from __future__ import annotations

import unicodedata

MAX_CONTENT_BYTES = 1024 * 1024

_BINARY_SIGNATURES = (
    (b'\x89PNG\r\n\x1a\n', 'PNG image'),
    (b'\xff\xd8\xff', 'JPEG image'),
    (b'GIF87a', 'GIF image'),
    (b'GIF89a', 'GIF image'),
    (b'%PDF-', 'PDF document'),
    (b'PK\x03\x04', 'ZIP archive'),
    (b'PK\x05\x06', 'ZIP archive'),
    (b'PK\x07\x08', 'ZIP archive'),
    (b'\x1f\x8b\x08', 'GZIP archive'),
)
_BINARY_SUFFIXES = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.pdf', '.zip', '.gz', '.gzip', '.sig'})
_BINARY_DECLARATIONS = frozenset({'attachment', 'binary', 'image', 'application/pdf',
                                   'application/zip', 'application/gzip',
                                   'application/octet-stream'})
_TEXT_DECLARATIONS = frozenset({'text', 'text/plain', 'text/html', 'text/xml',
                                 'application/xml', 'application/json'})


def _result(kind, reason, text=''):
    return {'kind': kind, 'text_eligible': kind == 'text', 'text': text if kind == 'text' else '', 'reason': reason}


def _suffix(filename):
    name = str(filename or '').replace('\\', '/').rsplit('/', 1)[-1].strip().lower()
    return '.' + name.rsplit('.', 1)[-1] if '.' in name and not name.endswith('.') else ''


def _is_binary_declaration(value):
    return value in _BINARY_DECLARATIONS or value.startswith('image/')


def _text_result(value):
    if not value.strip():
        return _result('unknown', 'Empty content requires source review.')
    normalized = value.lstrip('\ufeff \t\r\n').replace('\r\n', '\n')
    if normalized.startswith('-----BEGIN PGP SIGNATURE-----'):
        return _result('attachment', 'Detached signature is retained; it is not report text.')
    if normalized.startswith('-----BEGIN PGP MESSAGE-----'):
        return _result('unknown', 'Encrypted or armored PGP content requires source review.')
    if normalized.startswith('-----BEGIN PGP SIGNED MESSAGE-----'):
        header, separator, body = normalized.partition('\n\n')
        if not separator:
            return _result('unknown', 'Clear-signed message is incomplete; inspect the original.')
        lines = body.split('\n')
        try:
            begin = lines.index('-----BEGIN PGP SIGNATURE-----')
            end = lines.index('-----END PGP SIGNATURE-----', begin + 1)
        except ValueError:
            return _result('unknown', 'Clear-signed message is incomplete; inspect the original.')
        if not any(line.strip() for line in lines[:begin]) or not any(line.strip() for line in lines[begin + 1:end]):
            return _result('unknown', 'Clear-signed message is incomplete; inspect the original.')
    # Disallow control characters except common whitespace. This avoids using
    # opaque payloads as prose while allowing normal CRLF and tabular traffic.
    if any(unicodedata.category(ch) == 'Cc' and ch not in '\n\r\t' for ch in value):
        return _result('unknown', 'Content contains control characters; inspect the original.')
    if '\ufffd' in value or any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        return _result('unknown', 'Text decoding is incomplete or invalid; inspect the original.')
    return _result('text', 'Text content is available.', value)


def classify_bytes(data: bytes, filename='', complete=True):
    """Classify a complete bounded byte payload before decoding it as text."""
    if not isinstance(data, bytes):
        raise TypeError('Content must be bytes')
    if not complete:
        return _result('unknown', 'Content is incomplete; inspect the original.')
    if len(data) > MAX_CONTENT_BYTES:
        return _result('unknown', 'Content exceeds the text review limit.')
    if not data:
        return _result('unknown', 'Content is empty; inspect the original.')
    for signature, label in _BINARY_SIGNATURES:
        if data.startswith(signature):
            return _result('attachment', label + ' attachment; open the original to inspect it.')
    if len(data) >= 2 and any(signature.startswith(data) for signature, _ in _BINARY_SIGNATURES):
        return _result('unknown', 'Content has an incomplete attachment signature; inspect the original.')
    if _suffix(filename) == '.sig':
        return _result('attachment', 'Detached signature is retained; it is not report text.')
    if _suffix(filename) in _BINARY_SUFFIXES:
        return _result('unknown', 'Content and attachment filename do not establish a text report.')
    try:
        if data.startswith((b'\xff\xfe', b'\xfe\xff')):
            value = data.decode('utf-16', errors='strict')
        else:
            value = data.decode('utf-8-sig', errors='strict')
    except UnicodeError:
        return _result('unknown', 'Content is not valid supported text; inspect the original.')
    return _text_result(value)


def classify_retained_text(text: str, filename='', declared_kind=''):
    """Classify an already-retained text copy, conservatively on lost bytes.

    Replacement-decoded legacy PNG signatures remain recognizable; other
    damaged encodings stay unknown unless an attachment declaration identifies
    them. This never presents its input as report text after such uncertainty.
    """
    if not isinstance(text, str):
        raise TypeError('Retained content must be text')
    kind = str(declared_kind or '').strip().lower().split(';', 1)[0].strip()
    if _is_binary_declaration(kind) or _suffix(filename) in _BINARY_SUFFIXES:
        return _result('attachment', 'Attachment is retained; open the original to inspect it.')
    if kind and kind not in _TEXT_DECLARATIONS:
        return _result('unknown', 'Content type is unsupported; inspect the original.')
    # Python str can contain lone surrogates; do not rely on lossy encoding.
    try:
        if len(text.encode('utf-8', errors='strict')) > MAX_CONTENT_BYTES:
            return _result('unknown', 'Content exceeds the text review limit.')
    except UnicodeError:
        return _result('unknown', 'Text decoding is incomplete or invalid; inspect the original.')
    if text.startswith(('\ufffdPNG\r\n\x1a\n', '\x89PNG\r\n\x1a\n', 'GIF87a', 'GIF89a', '%PDF-', 'PK\x03\x04', 'PK\x05\x06', 'PK\x07\x08', '\x1f\ufffd\x08')):
        return _result('attachment', 'Attachment is retained; open the original to inspect it.')
    return _text_result(text)
