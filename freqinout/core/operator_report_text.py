"""Conservative, pure presentation of retained report text and exact copies."""
from __future__ import annotations

from freqinout.core.report_computation_cache import cached_report_computation

import hashlib
import json
import re

from freqinout.core.gpg_tools import extract_clearsigned_text
from freqinout.core.intelligence_content import classify_retained_text

_FIELD = re.compile(r':([A-Za-z][A-Za-z0-9_]*):(\d+) ')
_FORM = re.compile(r'<([A-Za-z][A-Za-z0-9_]*)>')
_ACK = re.compile(r'^(?:received|thanks|thank you|i got this|acknowledged|ack)[.!\s]*$', re.I)
_ORIGINAL = re.compile(r'^\s*-{5}Original Message-{5}\s*$', re.I)
_INLINE = re.compile(r'\|\s*-{5,}\s*\|\|')


def _take_bytes(value, start, count):
    """Consume a declared UTF-8 field without splitting a character."""
    data = value[start:].encode('utf-8')
    if count > len(data):
        raise ValueError('FLMsg field is incomplete')
    try:
        part = data[:count].decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('FLMsg field is incomplete') from None
    return part, start + len(part)


def _flmsg(value, *, counted_header_newline=False):
    """Return readable fields and a complete identity payload; reject ambiguity."""
    header = re.match(r'\s*<flmsg>[^\n]*\n', value, re.I)
    if not header:
        raise ValueError('Incomplete FLMsg envelope')
    pos = header.end()
    # These are transport headers only; content fields are never discarded.
    while True:
        field = _FIELD.match(value, pos)
        if not field or field.group(1).lower() not in ('hdr_fm', 'hdr_ed', 'hdr_to'):
            break
        pos = field.end()
        if value[pos:pos + 1] == '\n':
            pos += 1
        part, pos = _take_bytes(value, pos, int(field.group(2)))
        if value[pos:pos + 1] == '\n':
            pos += 1
        elif not (counted_header_newline and part.endswith('\n')):
            raise ValueError('Incomplete FLMsg header')
    form = _FORM.match(value, pos)
    if not form or value[form.end():form.end() + 1] != '\n':
        raise ValueError('Incomplete FLMsg form')
    form_name = form.group(1)
    pos = form.end() + 1
    fields = []
    while value[pos:].strip():
        field = _FIELD.match(value, pos)
        if not field:
            raise ValueError('Unrecognized or incomplete FLMsg field')
        name = field.group(1)
        part, pos = _take_bytes(value, field.end(), int(field.group(2)))
        fields.append((name, part))
        if value[pos:pos + 1] == '\n':
            pos += 1
        elif not part.endswith('\n') and value[pos:].strip():
            raise ValueError('Incomplete FLMsg field boundary')
    if not fields:
        raise ValueError('FLMsg has no payload fields')
    identity = '<' + form_name + '>\n' + '\n'.join(':' + name + ': ' + part for name, part in fields)
    if form_name.lower() == 'blankform' and len(fields) == 1 and fields[0][0].lower() == 'mg':
        display = fields[0][1]
        quote_safe = True
    else:
        display = identity.replace('\\n', '\n') if form_name.lower() == 'customform' else identity
        quote_safe = False
    return display, (form_name, fields), quote_safe


def _reply_parts(text):
    lines = text.split('\n')
    for index, line in enumerate(lines):
        if _ORIGINAL.fullmatch(line):
            return '\n'.join(lines[:index]).strip(), '\n'.join(lines[index + 1:]).strip(), True
        if line.lstrip().startswith('>'):
            rest = lines[index:]
            if all(not item.strip() or item.lstrip().startswith('>') for item in rest):
                quoted = '\n'.join(re.sub(r'^\s*> ?', '', item) for item in rest).strip()
                return '\n'.join(lines[:index]).strip(), quoted, True
            break
    return text, '', False


@cached_report_computation
def report_text(raw: str, *, counted_header_newline=False) -> dict:
    """Read complete text, without verifying signatures or inferring a match.

    The copy key includes every decoded semantic field, and identifies exact
    whitespace-normalized payloads only. Empty key means no safe copy identity.
    """
    empty = {'text': '', 'copy_key': '', 'authored_text': '', 'quote_only': False,
             'quoted_text': '', 'limitations': ()}
    if not isinstance(raw, str):
        return {**empty, 'limitations': ('Content is not retained text.',)}
    classified = classify_retained_text(raw)
    if not classified['text_eligible']:
        return {**empty, 'limitations': (classified['reason'],)}
    value = raw.replace('\r\n', '\n').replace('\r', '\n').lstrip()
    limitations = []
    signed_trailing = False
    if value.startswith('-----BEGIN PGP SIGNED MESSAGE-----'):
        clear = extract_clearsigned_text(value)
        if clear is None:
            return {**empty, 'limitations': ('Clear-signed message is incomplete; inspect the original.',)}
        lines = value.partition('\n\n')[2].split('\n')
        begin = lines.index('-----BEGIN PGP SIGNATURE-----')
        end = lines.index('-----END PGP SIGNATURE-----', begin + 1)
        trailing = '\n'.join(lines[end + 1:]).strip()
        signed_trailing = bool(trailing)
        value = clear.lstrip()
        if signed_trailing:
            value = value.rstrip('\n') + '\n' + trailing
            limitations.append('Material after the signature is retained and is not covered by that signature.')
        limitations.append('Clear-signed text extracted; signature was not verified.')
    if signed_trailing:
        # Do not parse a signed form as if appended text belonged to its field;
        # retain every byte of cleartext and trailing material for review.
        text = identity = value
        quote_safe = False
    elif value.lstrip().lower().startswith('<flmsg>'):
        try:
            text, identity, quote_safe = _flmsg(value, counted_header_newline=counted_header_newline)
        except ValueError as error:
            return {**empty, 'limitations': (str(error) + '; inspect the original.',)}
    else:
        text = identity = value
        quote_safe = True
    text = text.strip()
    if isinstance(identity, tuple):
        form_name, fields = identity
        normalized = json.dumps(['flmsg', form_name, [[name, '\n'.join(' '.join(line.split()) for line in part.split('\n'))] for name, part in fields]],
                                ensure_ascii=False, separators=(',', ':'))
    else:
        normalized = json.dumps(['text', '\n'.join(' '.join(line.split()) for line in identity.strip().split('\n'))], ensure_ascii=False, separators=(',', ':'))
    if not normalized or not text:
        return {**empty, 'limitations': ('No complete report text was retained.',)}
    authored, quoted, recognized = _reply_parts(text) if quote_safe else (text, '', False)
    if recognized and not quoted:
        authored, recognized = text, False
    if not recognized and (_INLINE.search(text) or (quote_safe and any(
            line.lstrip().startswith('>') or _ORIGINAL.fullmatch(line) for line in text.split('\n')))):
        limitations.append('Possible inline reply boundary is ambiguous; full text retained.')
    quote_only = bool(recognized and quoted and (not authored or _ACK.fullmatch(authored)))
    if quote_only:
        authored = ''
    return {'text': text, 'copy_key': hashlib.sha256(normalized.encode('utf-8')).hexdigest(),
            'authored_text': authored, 'quote_only': quote_only, 'quoted_text': quoted,
            'limitations': tuple(limitations)}
