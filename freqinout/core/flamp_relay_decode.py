"""Bounded, read-only decoding of a single AMP-2 FLAmp relay transfer.

Framing and CRC follow https://www.w1hkj.org/files/flamp/Amp-2.V3.0.Specification.html
and https://github.com/w1hkj/flamp/blob/master/src/include/crc16.h.
"""
from __future__ import annotations

import base64
import binascii
import lzma
import re
from dataclasses import dataclass

MAX_RELAY_BYTES = 8 * 1024 * 1024
_MAX_INPUT = MAX_RELAY_BYTES
_MAX_OUTPUT = 4 * 1024 * 1024
_MAX_BLOCKS = 65536
_HEADER = re.compile(rb'<(PROG|FILE|ID|SIZE|DESC|DATA|CNTL)\s+(\d{1,8})\s+([0-9A-Fa-f]{4})\s*>')
_MARKER = re.compile(rb'<(?:PROG|FILE|ID|SIZE|DESC|DATA|CNTL)(?:\s|>|$)', re.I)
_SNIFF = re.compile(rb'(?m)^<(?:PROG|FILE|ID|SIZE|DESC|DATA|CNTL)\s+\d{1,8}\s+[0-9A-Fa-f]{4}\s*>')
_ID = re.compile(rb'^\{([0-9A-Fa-f]{4})(?::([^}]+))?\}')

@dataclass(frozen=True)
class FlampRelayMessage:
    payload: bytes | None
    sender: str = ''
    error: str = ''
    transfer_id: str = ''


def _crc_entry(value: int) -> int:
    for _ in range(8):
        value = (value >> 1) ^ (0xa001 if value & 1 else 0)
    return value


_CRC_TABLE = tuple(_crc_entry(value) for value in range(256))


def _crc(data: bytes) -> int:
    value = 0xffff
    for byte in data:
        value = (value >> 8) ^ _CRC_TABLE[(value ^ byte) & 0xff]
    return value


def _decode_content(content: bytes) -> bytes:
    if content.startswith(b'[b64:start]'):
        if not content.endswith(b'[b64:end]'):
            raise ValueError('Incomplete base64 envelope')
        try:
            raw = base64.b64decode(re.sub(rb'\s+', b'', content[11:-9]), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('Invalid base64 envelope') from exc
        if not raw.startswith(b'\x01LZMA'):
            raise ValueError('Unsupported base64 compression format')
        if len(raw) < 14:
            raise ValueError('Incomplete LZMA header')
        expected = int.from_bytes(raw[5:9], 'big')
        prop = raw[9]
        dictionary = int.from_bytes(raw[10:14], 'little')
        if expected > _MAX_OUTPUT or dictionary > 64 * 1024 * 1024 or prop >= 225:
            raise ValueError('LZMA limits exceeded')
        lc, remainder = prop % 9, prop // 9
        lp, pb = remainder % 5, remainder // 5
        try:
            decoder = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[{
                'id': lzma.FILTER_LZMA1, 'dict_size': dictionary, 'lc': lc, 'lp': lp, 'pb': pb,
            }])
            result = decoder.decompress(raw[14:], max_length=expected + 1)
        except (lzma.LZMAError, ValueError) as exc:
            raise ValueError('Invalid LZMA stream') from exc
        if len(result) != expected or decoder.unused_data:
            raise ValueError('Incomplete or oversized LZMA stream')
        return result
    if re.match(rb'\[b\d+:start\]', content):
        raise ValueError('Unsupported base encoding')
    if len(content) > _MAX_OUTPUT:
        raise ValueError('Payload exceeds size limit')
    return content


def looks_like_flamp_relay(data: bytes) -> bool:
    """Recognize a relay from an already bounded prefix without decoding it."""
    prefix = data[:65536]
    if prefix.lstrip().startswith((b"<flmsg>", b"-----BEGIN PGP SIGNED MESSAGE-----")):
        return False
    return bool(_SNIFF.search(prefix) or re.search(rb'(?im)^FLAMP Relay\s*$', prefix[:256]))


def decode_flamp_relay(data: bytes) -> FlampRelayMessage | None:
    if not looks_like_flamp_relay(data):
        return None
    transfer_id = ''
    sender = ''
    def fail(message: str) -> FlampRelayMessage:
        return FlampRelayMessage(None, sender, message, transfer_id)
    if len(data) > _MAX_INPUT:
        return fail('Relay exceeds size limit')
    pos = 0
    blocks: dict[int, bytes] = {}
    size = None
    file_seen = False
    while True:
        marker = _MARKER.search(data, pos)
        if not marker:
            break
        header = _HEADER.match(data, marker.start())
        if not header:
            return fail('Incomplete or malformed AMP header')
        kind = header[1].decode('ascii')
        length = int(header[2])
        if length > _MAX_INPUT or header.end() + length > len(data):
            return fail('Incomplete or oversized AMP block')
        content = data[header.end():header.end() + length]
        if _crc(content) != int(header[3], 16):
            return fail('AMP block checksum mismatch')
        ident = _ID.match(content)
        if not ident:
            return fail('Invalid AMP transfer identity')
        ident_text = ident[1].decode('ascii').upper()
        if transfer_id and ident_text != transfer_id:
            return fail('Multiple or mismatched AMP transfer identities')
        transfer_id = ident_text
        number = ident[2]
        value = content[ident.end():]
        if kind == 'DATA':
            if not number or len(number) > 5 or not number.isdigit():
                return fail('Invalid AMP block number')
            index = int(number)
            if not 1 <= index <= _MAX_BLOCKS:
                return fail('AMP block number exceeds limit')
            if index in blocks and blocks[index] != value:
                return fail('Conflicting duplicate AMP block')
            blocks[index] = value
        elif kind == 'SIZE':
            try:
                values = tuple(int(v) for v in value.split())
                if len(values) != 3:
                    raise ValueError
                total, count, block_size = values
                if not (0 < total <= _MAX_INPUT and 0 < count <= _MAX_BLOCKS and 0 < block_size <= _MAX_INPUT):
                    raise ValueError
                if count != (total + block_size - 1) // block_size:
                    raise ValueError
                if size is not None and size != values:
                    return fail('Conflicting AMP size blocks')
                size = values
            except ValueError:
                return fail('Invalid AMP size block')
        elif kind == 'FILE':
            file_seen = True
        elif kind == 'ID':
            sender_match = re.match(rb'\s*([A-Z0-9/\-]{1,20})(?=\s|$)', value, re.I)
            if sender_match:
                sender = sender_match[1].decode('ascii').upper()
        pos = header.end() + length
    if not file_seen or size is None:
        return fail('Incomplete AMP transfer metadata')
    total, count, block_size = size
    if set(blocks) != set(range(1, count + 1)):
        return fail('Incomplete AMP data blocks')
    if any(len(blocks[i]) != (block_size if i < count else total - block_size * (count - 1)) for i in blocks):
        return fail('AMP data block length mismatch')
    try:
        payload = _decode_content(b''.join(blocks[i] for i in range(1, count + 1)))
    except ValueError as exc:
        return fail(str(exc))
    return FlampRelayMessage(payload, sender, '', transfer_id)
