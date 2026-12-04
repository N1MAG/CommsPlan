"""Selective discovery of JS8 settings without retaining receive history."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Callable

from freqinout.core.qt_ini_strings import QtIniFormatError, decode_qt_ini_key, decode_qt_ini_scalar


MAX_SCAN_BYTES = 64 * 1024 * 1024
MAX_SELECTED_VALUE_BYTES = 16 * 1024
MAX_RETAINED_BYTES = 1024 * 1024
MAX_PROFILES = 128
READ_CHUNK_BYTES = 64 * 1024
MAX_KEY_BYTES = 16 * 1024

_SELECTED_KEYS = frozenset({
    "Rig", "CATNetworkPort", "TCPEnabled", "TCPServer", "TCPServerPort",
    "TCPMaxConnections", "UDPEnabled", "UDPServerPort", "SaveDir", "MyCall", "MyGrid",
})
_SELECTED_KEY_BYTES = frozenset(key.encode("ascii") for key in _SELECTED_KEYS)
_LINE_BREAK = re.compile(rb"[\r\n]")
_VALUE_SYNTAX = re.compile(rb'["\\;]')
_RAW_SEPARATOR = re.compile(r"[/\\]")
_UTF8_BOM = b"\xef\xbb\xbf"
_INI_WHITESPACE = " \t\r\n\v\f"
_LEGACY_DIRECT = 0
_FULLY_QUALIFIED = 1
_SECTIONED = 2
_NATIVE_SECTION = 3


def scan_js8_settings(
    path: Path, *, cancelled: Callable[[], bool],
) -> tuple[tuple[str, dict[str, str]], ...]:
    """Read selected scalars from one stable, bounded snapshot of a regular file."""
    if cancelled():
        return ()
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_SCAN_BYTES:
            return ()
        # A path may replace the regular file with a FIFO between stat and open.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            identity = _file_version(before)
            if not stat.S_ISREG(opened.st_mode) or _file_version(opened) != identity:
                return ()

            scan = _SettingsScan(cancelled)
            remaining = opened.st_size
            preamble: bytes | None = b""
            while remaining:
                if cancelled():
                    return ()
                chunk = os.read(fd, min(READ_CHUNK_BYTES, remaining))
                if not chunk:
                    return ()
                remaining -= len(chunk)
                if preamble is not None:
                    chunk = preamble + chunk
                    preamble_bytes = len(_UTF8_BOM) * (2 if chunk.startswith(_UTF8_BOM) else 1)
                    if len(chunk) < preamble_bytes and remaining:
                        preamble = chunk
                        continue
                    chunk = chunk.removeprefix(_UTF8_BOM)
                    if chunk.startswith(_UTF8_BOM):
                        return ()
                    preamble = None
                scan.feed(chunk)
            profiles = scan.finish()
            if _file_version(os.fstat(fd)) != identity or _file_version(path.stat()) != identity or cancelled():
                return ()
            return profiles
        finally:
            os.close(fd)
    except (OSError, UnicodeError, QtIniFormatError, _ScanCancelled):
        return ()


def _file_version(record: os.stat_result) -> tuple[int, int, int, int, int]:
    return record.st_dev, record.st_ino, record.st_size, record.st_mtime_ns, record.st_ctime_ns


class _ScanCancelled(Exception):
    pass


class _SettingsScan:
    def __init__(self, cancelled: Callable[[], bool]) -> None:
        self.cancelled = cancelled
        self.section: tuple[str, ...] = ()
        self.profiles: dict[str, dict[str, str]] = {}
        # Use the larger of on-disk and decoded UTF-8 sizes for retained fields.
        self.fields: dict[tuple[str, str], tuple[int, int]] = {}
        self.retained = 0
        self.prefix = bytearray()
        self.value = bytearray()
        self.target: tuple[str, str, int] | None = None
        self.indent = 0
        self.previous_indent: int | None = None
        self.header = False
        self.header_closed = False
        self.comment = False
        self.in_value = False
        self.quoted = False
        self.escaped = False
        self.after_cr = False

    def feed(self, chunk: bytes) -> None:
        start = 0
        for match in _LINE_BREAK.finditer(chunk):
            if self.cancelled():
                raise _ScanCancelled
            end = match.start()
            newline = chunk[end]
            if end > start:
                self._fragment(chunk[start:end])
            if not (self.after_cr and start == end and newline == 10):
                self._line_end()
            self.after_cr = newline == 13
            start = end + 1
        if start < len(chunk):
            self.after_cr = False
            self._fragment(chunk[start:])

    def _fragment(self, fragment: bytes) -> None:
        if self.comment:
            return
        if self.in_value:
            self._value_fragment(fragment)
            return
        if self.header:
            self._header_fragment(fragment)
            return

        if not self.prefix:
            content = fragment.lstrip()
            self.indent += len(fragment) - len(content)
            if not content:
                return
            fragment = content
            if fragment.startswith(b";"):
                self.comment = True
                return
            if fragment.startswith(b"["):
                self._check_indent()
                self.header = True
                self._header_fragment(fragment[1:])
                return

        equal = fragment.find(b"=")
        comment = fragment.find(b";")
        if equal >= 0 and (comment < 0 or equal < comment):
            self._check_indent()
            self._append_prefix(fragment[:equal])
            self.target = self._selected_target()
            self.prefix.clear()
            self.in_value = True
            self._value_fragment(fragment[equal + 1:])
        else:
            self._append_prefix(fragment if comment < 0 else fragment[:comment])
            self.comment = comment >= 0

    def _check_indent(self) -> None:
        # ConfigParser and QSettings disagree about deeply indented records.
        if self.previous_indent is not None and self.indent > self.previous_indent:
            raise QtIniFormatError("Ambiguous indented JS8 INI statement.")

    def _header_fragment(self, fragment: bytes) -> None:
        if self.header_closed:
            self._value_fragment(fragment)
            return
        close = fragment.find(b"]")
        body = fragment if close < 0 else fragment[:close]
        self._value_fragment(body)
        if self.comment:
            raise QtIniFormatError("Unescaped semicolon inside JS8 INI section name.")
        self._append_prefix(body)
        if close >= 0:
            if self.escaped:
                raise QtIniFormatError("Ambiguous closing bracket in JS8 INI section.")
            self.header_closed = True
            self._value_fragment(fragment[close + 1:])

    def _append_prefix(self, part: bytes) -> None:
        if len(self.prefix) + len(part) > MAX_KEY_BYTES:
            raise QtIniFormatError("JS8 INI key or section exceeds the discovery limit.")
        self.prefix.extend(part)

    def _selected_target(self) -> tuple[str, str, int] | None:
        raw_key = bytes(self.prefix).strip()
        if not raw_key or b'"' in raw_key or raw_key.endswith(b"\\"):
            raise QtIniFormatError("Malformed or ambiguous JS8 INI key.")
        suffix = raw_key.rsplit(b"\\", 1)[-1].rsplit(b"/", 1)[-1]
        if suffix not in _SELECTED_KEY_BYTES and b"%" not in suffix:
            return None
        key = _decode_path(raw_key)
        field = key[-1]
        if field not in _SELECTED_KEYS:
            return None

        # Old ConfigParser profiles allow direct keys under MultiSettings/name.
        # Native QSettings writes the Configuration subgroup in the key.
        path = self.section + key[:-1]
        if path == ("Configuration",):
            rank = _NATIVE_SECTION if self.section else _FULLY_QUALIFIED
            return "", field, rank
        native_profile = len(path) == 3 and path[2] == "Configuration"
        legacy_profile = len(self.section) == 2 and len(key) == 1
        if (native_profile or legacy_profile) and path[0].casefold() == "multisettings":
            if not path[1].strip(_INI_WHITESPACE) or "\0" in path[1]:
                raise QtIniFormatError("Invalid native JS8 profile name.")
            rank = _LEGACY_DIRECT
            if native_profile:
                if len(self.section) == 1:
                    rank = _NATIVE_SECTION
                else:
                    rank = _SECTIONED if self.section else _FULLY_QUALIFIED
            return path[1], field, rank
        return None

    def _value_fragment(self, fragment: bytes) -> None:
        if not fragment:
            return
        position = int(self.escaped)
        self.escaped = False
        for match in _VALUE_SYNTAX.finditer(fragment, position):
            index = match.start()
            if index < position:
                continue
            char = fragment[index]
            if char == 92:  # backslash consumes the next byte, even across chunks
                position = index + 2
                self.escaped = position > len(fragment)
            elif char == 34:  # quotation marks can span physical lines
                self.quoted = not self.quoted
            elif not self.quoted:  # inline semicolon begins a comment
                fragment = fragment[:index]
                self.comment = True
                break
        if self.target is not None:
            if len(self.value) + len(fragment) > MAX_SELECTED_VALUE_BYTES:
                raise QtIniFormatError("Selected JS8 setting exceeds the discovery limit.")
            self.value.extend(fragment)

    def _line_end(self) -> None:
        if self.header and (self.quoted or self.escaped or not self.header_closed):
            raise QtIniFormatError("Malformed or multiline JS8 INI section.")
        if self.in_value and (self.escaped or self.quoted):
            if self.target is not None:
                raise QtIniFormatError("Multiline selected JS8 setting is unsupported.")
            self.escaped = False
            return

        if self.in_value:
            self._retain_value()
            self.previous_indent = self.indent
        elif self.header:
            name = self.prefix.strip()
            self.section = () if name.lower() == b"general" else _decode_path(name)
            self.previous_indent = None
        elif self.prefix:
            # A bare hash comment is a ConfigParser compatibility extension.
            # If it resembles a Qt logical continuation, its extent is ambiguous.
            if not self.prefix.startswith(b"#") or b'"' in self.prefix or b"\\" in self.prefix:
                raise QtIniFormatError("Malformed or ambiguous JS8 INI statement.")

        self.prefix.clear()
        self.value.clear()
        self.target = None
        self.indent = 0
        self.header = False
        self.header_closed = False
        self.comment = False
        self.in_value = False

    def _retain_value(self) -> None:
        if self.target is None:
            return
        name, field, rank = self.target
        value = decode_qt_ini_scalar(self.value.decode("utf-8"))
        if "\0" in value:
            raise QtIniFormatError("NUL in selected JS8 setting.")
        slot = name, field
        old_size, old_rank = self.fields.get(slot, (0, _LEGACY_DIRECT))
        if rank < old_rank:
            return
        if name not in self.profiles:
            if len(self.profiles) >= MAX_PROFILES:
                raise QtIniFormatError("Too many JS8 profiles.")
            self.retained += len((name or "Default").encode("utf-8"))
            self.profiles[name] = {}
        size = max(len(self.value), len(value.encode("utf-8"))) + len(field)
        self.retained += size - old_size
        if self.retained > MAX_RETAINED_BYTES:
            raise QtIniFormatError("Retained JS8 settings exceed the discovery limit.")
        self.fields[slot] = size, rank
        self.profiles[name][field] = value

    def finish(self) -> tuple[tuple[str, dict[str, str]], ...]:
        if self.quoted or self.escaped:
            raise QtIniFormatError("Unterminated JS8 INI value.")
        self._line_end()
        profiles = []
        for name in sorted(self.profiles, key=bool):  # Root profile first, then file order.
            if self.cancelled():
                raise _ScanCancelled
            settings = {key: value for key, value in self.profiles[name].items() if value.strip(_INI_WHITESPACE)}
            if settings:
                profiles.append((name or "Default", settings))
        return tuple(profiles)


def _decode_path(raw: bytes | bytearray) -> tuple[str, ...]:
    # Qt distinguishes a raw native backslash separator from an escaped literal
    # backslash, while a slash (including %2F) belongs to the hierarchy.
    return tuple(
        part
        for piece in _RAW_SEPARATOR.split(raw.strip().decode("utf-8"))
        for part in decode_qt_ini_key(piece).split("/")
    )
