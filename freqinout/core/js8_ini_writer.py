"""Targeted native JS8 settings edits; no deserialization of radio variants."""
from __future__ import annotations

import os
import hashlib
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from freqinout.core.qt_ini_strings import (
    QT_INI_WHITESPACE, QT_INI_VALUE_WHITESPACE, QtIniFormatError,
    decode_qt_ini_key, decode_qt_ini_scalar, encode_qt_ini_scalar,
)

MAX_JS8_WRITE_BYTES = 16 * 1024 * 1024
MAX_JS8_MANAGED_VALUE_CHARS = 16384


class JS8IniWriteRejected(OSError):
    """No replacement is owned by this operation; do not restore over the owner."""


@dataclass(frozen=True)
class JS8IniSnapshot:
    data: bytes
    identity: tuple | None
    mode: int


@dataclass(frozen=True)
class JS8IniEdit:
    path: Path
    changed: bool
    before_sha256: str
    before_existed: bool
    after_sha256: str
    after_identity: tuple | None


class JS8IniApplyFailure(OSError):
    def __init__(self, message: str, edit: JS8IniEdit):
        super().__init__(message)
        self.edit = edit


def _value_comment_at(value: str) -> int:
    quoted = escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            return index
    return len(value)


def _entries(text: str, owned: Mapping[str, str]) -> tuple[list[str], dict[str, int], int | None]:
    """Locate unambiguous owned physical lines, preserving everything else.

    Native Qt writes escaped newlines, not physical multiline strings. Refuse
    noncanonical multiline input rather than mistaking embedded text for keys.
    """
    if len(text.encode("utf-8")) > MAX_JS8_WRITE_BYTES:
        raise QtIniFormatError("JS8 settings exceed the safe write budget; review the profile first.")
    if text.startswith("\ufeff\ufeff"):
        raise QtIniFormatError("Multiple native INI byte-order marks are ambiguous.")
    if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) for key in owned):
        raise QtIniFormatError("Invalid managed JS8 key.")
    # Native line endings, never Unicode NEL/paragraph separators in a QString.
    parts = re.split(r"(\r\n|\r|\n)", text)
    lines = [parts[i] + parts[i + 1] for i in range(0, len(parts) - 1, 2)]
    if parts[-1]:
        lines.append(parts[-1])
    section = ""
    raw_section = ""
    found: dict[str, int] = {}
    insertion: int | None = None
    root_seen = False
    folded = {f"Configuration/{key}".casefold(): key for key in owned}
    for i, raw in enumerate(lines):
        line = raw[1:] if i == 0 and raw.startswith("\ufeff") else raw
        body = line.rstrip("\r\n")
        stripped = body.strip(QT_INI_WHITESPACE)
        if stripped.startswith("#") and "=" not in body and any(c in body for c in ('"', "\\")):
            raise QtIniFormatError("Ambiguous native hash-prefixed statement.")
        if not stripped or stripped.startswith(";") or (stripped.startswith("#") and "=" not in body):
            continue
        if stripped.startswith("["):
            match = re.fullmatch(r"\[([^\]]+)\]\s*(?:[;#].*)?", stripped)
            if not match:
                raise QtIniFormatError("Ambiguous native INI section.")
            suffix = stripped[stripped.index("]") + 1:].lstrip(QT_INI_WHITESPACE)
            if suffix.startswith("#") and any(c in suffix for c in ('"', "\\")):
                raise QtIniFormatError("Ambiguous native section suffix.")
            name = match[1].strip(QT_INI_WHITESPACE)
            if any(char in name for char in ('"', "\\", ";")):
                raise QtIniFormatError("Unsupported native section-name syntax.")
            raw_section = name
            section = decode_qt_ini_key(name)
            if section.casefold() == "configuration":
                if name != "Configuration" or root_seen:
                    raise QtIniFormatError("Aliased or duplicate JS8 Configuration section.")
                root_seen = True
                insertion = i + 1
            continue
        if "=" not in body:
            raise QtIniFormatError("Unsupported native INI statement.")
        key, value = body.split("=", 1)
        if '"' in key or key.rstrip(QT_INI_WHITESPACE).endswith("\\"):
            raise QtIniFormatError("Unsupported native key syntax.")
        # Validate lexical boundaries even for discarded opaque radio/history
        # data. Never interpret or reserialize those values.
        quoted = escaped = False
        for char in value:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif char == ";" and not quoted:
                escaped = False
                break
        if quoted or escaped:
            raise QtIniFormatError("Physical multiline/continued JS8 values cannot be edited safely.")
        native_key = decode_qt_ini_key(key.strip(QT_INI_WHITESPACE).replace("\\", "/"))
        group = "" if raw_section.casefold() == "general" else section
        full = f"{group}/{native_key}".lstrip("/")
        owned_key = folded.get(full.casefold())
        if owned_key is not None:
            if section != "Configuration" or key.strip(QT_INI_WHITESPACE) != owned_key or owned_key in found:
                raise QtIniFormatError("Aliased or duplicate managed JS8 key.")
            found[owned_key] = i
    return lines, found, insertion


def patch_js8_ini(text: str, values: Mapping[str, str]) -> str:
    lines, found, insertion = _entries(text, values)
    first_ending = re.search(r"\r\n|\r|\n", text)
    newline = first_ending[0] if first_ending else "\n"
    encoded = {}
    for key, value in values.items():
        if len(str(value)) > MAX_JS8_MANAGED_VALUE_CHARS:
            raise QtIniFormatError("Managed JS8 value exceeds its write budget.")
        encoded[key] = encode_qt_ini_scalar(str(value))
        if len(encoded[key]) > MAX_JS8_MANAGED_VALUE_CHARS:
            raise QtIniFormatError("Encoded managed JS8 value exceeds its write budget.")
    for key, i in found.items():
        old = lines[i]
        ending_match = re.search(r"\r\n$|\r$|\n$", old)
        ending = ending_match[0] if ending_match else ""
        prefix, raw_value = old[:len(old) - len(ending) if ending else len(old)].split("=", 1)
        comment_at = _value_comment_at(raw_value)
        old_scalar = raw_value[:comment_at]
        leading = old_scalar[:len(old_scalar) - len(old_scalar.lstrip(QT_INI_VALUE_WHITESPACE))]
        trailing = old_scalar[len(old_scalar.rstrip(QT_INI_VALUE_WHITESPACE)):]
        lines[i] = f"{prefix}={leading}{encoded[key]}{trailing}{raw_value[comment_at:]}{ending}"
    missing = [f"{key}={value}{newline}" for key, value in encoded.items() if key not in found]
    if missing:
        if insertion is None:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            lines.extend([f"[Configuration]{newline}", *missing])
        else:
            # The existing header may be the final unterminated line.
            if insertion and not lines[insertion - 1].endswith(("\n", "\r")):
                lines[insertion - 1] += newline
            lines[insertion:insertion] = missing
    rendered = "".join(lines)
    if len(rendered.encode("utf-8")) > MAX_JS8_WRITE_BYTES:
        raise QtIniFormatError("Rendered JS8 settings exceed the safe write budget.")
    return rendered


def verify_js8_text(text: str, values: Mapping[str, str]) -> bool:
    try:
        lines, found, _ = _entries(text, values)
        if set(found) != set(values):
            return False
        for key, i in found.items():
            raw_value = lines[i].split("=", 1)[1]
            scalar = raw_value[:_value_comment_at(raw_value)]
            if decode_qt_ini_scalar(scalar) != str(values[key]):
                return False
        return True
    except (QtIniFormatError, UnicodeError):
        return False


def assert_js8_profile_closed(path: Path) -> None:
    """Best-effort process guard on the configuration worker, never the GUI.

    A named peer radio does not block editing another named native profile.
    A recognized JS8 process whose identity cannot be read fails closed.
    """
    import psutil
    from freqinout.core.js8_storage import normalize_rig_name, rig_name_from_settings_path

    try:
        target_rig = rig_name_from_settings_path(path).casefold()
    except ValueError as exc:
        raise OSError("Cannot identify the native JS8 settings profile.") from exc
    for process in psutil.process_iter(attrs=["name"]):
        name = str(process.info.get("name") or "").casefold()
        if not name.startswith(("js8call", "subspace")):
            continue
        try:
            if hasattr(os, "getuid") and process.uids().real != os.getuid():
                continue
            args = process.cmdline()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            raise OSError("Cannot verify that the JS8 profile is closed.") from exc
        rigs = []
        for i, arg in enumerate(args):
            if arg.startswith("--rig-name="):
                rigs.append(normalize_rig_name(arg.split("=", 1)[1]).casefold())
            elif arg == "--rig-name":
                if i + 1 >= len(args):
                    raise OSError("Cannot identify a running JS8 profile.")
                rigs.append(normalize_rig_name(args[i + 1]).casefold())
        if len(rigs) > 1 or (rigs[0] if rigs else "") == target_rig:
            raise OSError("Close this JS8Call/Subspace profile before applying its settings.")


@contextmanager
def _native_settings_lock(path: Path):
    from PySide6.QtCore import QLockFile

    lock_path = Path(str(path) + ".lock")
    if lock_path.exists() or lock_path.is_symlink():
        raise OSError("JS8 settings are locked; no configuration was written.")
    lock = QLockFile(str(lock_path))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise OSError("JS8 settings are in use; no configuration was written.")
    try:
        yield
    finally:
        lock.unlock()


def _identity(path: Path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise OSError("JS8 settings target must be a regular file, not a link or device.")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_uid, st.st_gid


def _read_snapshot(path: Path) -> tuple[bytes, tuple | None, int]:
    before = _identity(path)
    if before is None:
        return b"", None, 0o600
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != before[:2]:
            raise OSError("JS8 settings changed during read.")
        if st.st_size > MAX_JS8_WRITE_BYTES:
            raise OSError("JS8 settings exceed the safe write budget; review the profile first.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_JS8_WRITE_BYTES + 1)
        if len(data) > MAX_JS8_WRITE_BYTES:
            raise OSError("JS8 settings exceed the safe write budget; review the profile first.")
        if _identity(path) != before:
            raise OSError("JS8 settings changed during read.")
        return data, before, stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def snapshot_js8_ini(path: Path) -> JS8IniSnapshot:
    """A bounded closed-profile snapshot taken before the recovery backup."""
    _identity(path)
    assert_js8_profile_closed(path)
    if not path.exists():
        return JS8IniSnapshot(b"", None, 0o600)
    with _native_settings_lock(path):
        return JS8IniSnapshot(*_read_snapshot(path))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_js8_values(path: Path, values: Mapping[str, str]) -> Path:
    return apply_reviewed_js8_values(path, values).path


def apply_reviewed_js8_values(
    path: Path, values: Mapping[str, str], expected: JS8IniSnapshot | None = None,
) -> JS8IniEdit:
    try:
        _identity(path)
        assert_js8_profile_closed(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _native_settings_lock(path):
            snapshot = JS8IniSnapshot(*_read_snapshot(path))
            if expected is not None and snapshot != expected:
                raise JS8IniWriteRejected("JS8 settings changed after backup; refresh the review.")
            try:
                rendered = patch_js8_ini(snapshot.data.decode("utf-8"), values).encode("utf-8")
            except (UnicodeError, QtIniFormatError) as exc:
                raise JS8IniWriteRejected(f"JS8 settings format was not safe to edit: {exc}") from exc
            if not verify_js8_text(rendered.decode("utf-8"), values):
                raise JS8IniWriteRejected("JS8 native scalar readback did not match the reviewed values.")
            if rendered == snapshot.data:
                return JS8IniEdit(path, False, _digest(snapshot.data), snapshot.identity is not None,
                                  _digest(snapshot.data), snapshot.identity)
            return _replace_owned_bytes(path, snapshot, rendered, snapshot.mode)
    except JS8IniApplyFailure:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise JS8IniWriteRejected(str(exc)) from exc


def _replace_owned_bytes(path: Path, before: JS8IniSnapshot, rendered: bytes, mode: int) -> JS8IniEdit:
    """Called with the native lock held; record only a proven owned replacement."""
    parent_stat = path.parent.stat()
    parent_identity = (parent_stat.st_dev, parent_stat.st_ino)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(rendered)
            stream.flush()
            if before.identity is not None and hasattr(os, "fchown"):
                staged = os.fstat(stream.fileno())
                if (staged.st_uid, staged.st_gid) != before.identity[5:7]:
                    os.fchown(stream.fileno(), before.identity[5], before.identity[6])
            os.chmod(temp, mode)
            os.fsync(stream.fileno())
            staged_identity = os.fstat(stream.fileno())
        assert_js8_profile_closed(path)
        if _identity(path) != before.identity:
            raise JS8IniWriteRejected("JS8 settings changed before apply; refresh the review.")
        current_parent = path.parent.stat()
        if (current_parent.st_dev, current_parent.st_ino) != parent_identity:
            raise JS8IniWriteRejected("JS8 settings directory changed before apply.")
        replacement_error = None
        try:
            os.replace(temp, path)
        except OSError as exc:
            replacement_error = exc
        after = JS8IniSnapshot(*_read_snapshot(path))
        if (after.identity is None or after.identity[:2] != (staged_identity.st_dev, staged_identity.st_ino)
                or after.data != rendered):
            raise JS8IniWriteRejected("JS8 replacement is not owned by this operation; current file was not restored.")
        edit = JS8IniEdit(path, True, _digest(before.data), before.identity is not None,
                          _digest(rendered), after.identity)
        if replacement_error is not None:
            raise JS8IniApplyFailure(str(replacement_error), edit)
        return edit
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def restore_js8_edit(edit: JS8IniEdit, backup_path: Path | None) -> None:
    """Restore only CP's unchanged, owned replacement, never a subsequent edit."""
    if not edit.changed:
        return
    assert_js8_profile_closed(edit.path)
    with _native_settings_lock(edit.path):
        current = JS8IniSnapshot(*_read_snapshot(edit.path))
        if current.identity != edit.after_identity or _digest(current.data) != edit.after_sha256:
            raise OSError("JS8 settings changed since CP apply; automatic restore was refused.")
        if edit.before_existed:
            if backup_path is None:
                raise OSError("The exact JS8 recovery backup is unavailable.")
            backup = JS8IniSnapshot(*_read_snapshot(backup_path))
            if backup.identity is None or _digest(backup.data) != edit.before_sha256:
                raise OSError("JS8 recovery backup does not match the reviewed original.")
            _replace_owned_bytes(edit.path, current, backup.data, backup.mode)
        else:
            assert_js8_profile_closed(edit.path)
            if _identity(edit.path) != current.identity:
                raise OSError("JS8 settings changed before restore; file was retained.")
            edit.path.unlink()
