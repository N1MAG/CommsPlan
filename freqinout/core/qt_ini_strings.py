"""Small, Qt-independent codec for native INI scalar strings, not QVariants.

Only explicitly owned/discovered text fields use this codec. Opaque radio
variants and unrelated native INI bytes must never be round-tripped through it.
"""
from __future__ import annotations

import re

QT_INI_WHITESPACE = " \t\r\n\v\f"
QT_INI_VALUE_WHITESPACE = " \t\r\n"


class QtIniFormatError(ValueError):
    """A native setting cannot safely be interpreted as a scalar string."""


def encode_qt_ini_scalar(value: str) -> str:
    """ASCII-only quoted QString, readable by both Qt5 and Qt6.

    Escape UTF-16 units outside printable ASCII and following hex characters,
    so greedy ``\\x`` escapes cannot swallow them. Ordinary settings remain
    readable; ``@@`` preserves literal variant prefixes.
    """
    text = str(value)
    if "\0" in text:
        raise QtIniFormatError("NUL is not valid in a managed JS8 setting.")
    if text.startswith("@"):
        text = "@" + text
    try:
        units = text.encode("utf-16-be")
    except UnicodeError as exc:
        raise QtIniFormatError("Invalid Unicode in a managed JS8 setting.") from exc
    output = ['"']
    last_hex = False
    short = {10: "\\n", 13: "\\r", 9: "\\t", 34: '\\"', 92: "\\\\"}
    for i in range(0, len(units), 2):
        unit = int.from_bytes(units[i:i + 2], "big")
        char = chr(unit)
        if unit in short:
            output.append(short[unit])
            last_hex = False
        elif 32 <= unit <= 126 and not (last_hex and char in "0123456789abcdefABCDEF"):
            output.append(char)
            last_hex = False
        else:
            output.append(f"\\x{unit:04x}")
            last_hex = True
    encoded = "".join(output) + '"'
    if len(encoded) > 65536:
        raise QtIniFormatError("Native INI scalar exceeds its encoding budget.")
    return encoded


def decode_qt_ini_key(value: str) -> str:
    """Decode native %-escaped key/group names without interpreting values."""
    value = re.sub(
        r"%U([0-9a-fA-F]{4})|%([0-9a-fA-F]{2})",
        lambda m: chr(int(m[1] or m[2], 16)), value,
    )
    try:
        return value.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
    except UnicodeError as exc:
        raise QtIniFormatError("Invalid native INI key encoding.") from exc


def decode_qt_ini_scalar(value: str) -> str:
    """Read one Qt scalar; reject lists, variants and incomplete escapes.

    This deliberately accepts only the native string forms needed by settings
    discovery/readback. It is not a replacement for Qt's full QVariant reader.
    """
    raw = value.strip(QT_INI_VALUE_WHITESPACE)
    if len(raw) > 65536:
        raise QtIniFormatError("Native INI scalar exceeds its decoding budget.")
    output: list[str] = []
    quoted = raw.startswith('"')
    i = 1 if quoted else 0
    closed = not quoted
    trailing_literal_space = 0
    escapes = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "0": "\0"}
    while i < len(raw):
        char = raw[i]
        i += 1
        if char == '"':
            if not quoted:
                raise QtIniFormatError("Ambiguous native INI string concatenation.")
            tail = raw[i:].lstrip(QT_INI_VALUE_WHITESPACE)
            if tail and not tail.startswith(";"):
                raise QtIniFormatError("Ambiguous native INI string concatenation.")
            closed = True
            break
        elif char == "," and not quoted:
            raise QtIniFormatError("A list is not a scalar JS8 setting.")
        elif char == ";" and not quoted:
            if trailing_literal_space:
                del output[-trailing_literal_space:]
            break
        elif char == "\\":
            trailing_literal_space = 0
            if i == len(raw):
                raise QtIniFormatError("Incomplete native INI escape.")
            escaped = raw[i]
            i += 1
            if escaped == "x":
                start = i
                while i < len(raw) and raw[i] in "0123456789abcdefABCDEF":
                    i += 1
                if i == start:
                    raise QtIniFormatError("Invalid hexadecimal native INI escape.")
                output.append(chr(int(raw[max(start, i - 4):i], 16)))
            elif escaped in escapes:
                output.append(escapes[escaped])
            elif escaped in ('"', "\\", "'", "?"):
                output.append(escaped)
            else:
                raise QtIniFormatError("Unsupported native INI escape.")
        else:
            output.append(char)
            trailing_literal_space = (
                trailing_literal_space + 1 if not quoted and char in QT_INI_VALUE_WHITESPACE else 0
            )
    if not closed:
        raise QtIniFormatError("Unclosed native INI quotation.")
    text = "".join(output)
    try:
        # Qt stores supplementary Unicode as a pair of UTF-16 escapes.
        text = text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
    except UnicodeError as exc:
        raise QtIniFormatError("Invalid native INI UTF-16 sequence.") from exc
    if text.startswith("@@"):
        return text[1:]
    if text.startswith(("@Variant(", "@ByteArray(", "@Invalid(", "@Rect(", "@Point(", "@Size(", "@DateTime(", "@String(")):
        raise QtIniFormatError("A native QVariant is not a scalar JS8 setting.")
    return text
