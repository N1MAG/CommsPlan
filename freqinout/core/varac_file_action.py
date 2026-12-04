from __future__ import annotations

import shutil
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from freqinout.core.logger import log


@dataclass(frozen=True)
class VaracFileActionResult:
    action: str
    source: str
    destination: str
    reason: str = ""


def _split_name_and_suffix(path: Path) -> tuple[str, str]:
    name = path.name
    suffix = "".join(path.suffixes)
    if suffix and name.lower().endswith(suffix.lower()):
        stem = name[: -len(suffix)]
    else:
        stem = path.stem
    return stem, suffix


def unique_destination(dst: Path) -> Path:
    dst = Path(dst)
    if not dst.exists():
        return dst
    stem, suffix = _split_name_and_suffix(dst)
    parent = dst.parent
    counter = 2
    while True:
        candidate = parent / f"{stem}-{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def file_identity(info) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def verified_file_action_supported() -> bool:
    return os.name != "nt"


@contextmanager
def _verified_source(src, expected_identity, incoming_dir):
    """Pin an ordinary file and, where available, its directory for the action.

    Released filesystem APIs have no portable atomic compare-and-unlink. Recheck
    immediately before the unlink; never describe this as hostile-writer proof.
    """
    src = Path(src)
    root = Path(incoming_dir) if incoming_dir is not None else src.parent
    if src.parent.resolve() != root.resolve() or src.is_symlink():
        raise ValueError("file_not_contained_regular_file")
    before = src.lstat()
    expected = expected_identity if expected_identity is not None else file_identity(before)
    if not stat.S_ISREG(before.st_mode) or file_identity(before) != expected:
        raise ValueError("file_changed_before_action")
    parent_fd = None
    fd = None
    try:
        if os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd:
            parent_fd = os.open(src.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(src.name, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(src, flags)

        def recheck():
            current = os.stat(src.name, dir_fd=parent_fd, follow_symlinks=False) if parent_fd is not None else src.lstat()
            if (file_identity(current) != expected or file_identity(os.fstat(fd)) != expected
                    or src.is_symlink() or src.parent.resolve() != root.resolve()):
                raise ValueError("file_changed_before_action")
            if parent_fd is not None:
                parent = src.parent.stat()
                pinned = os.fstat(parent_fd)
                if (parent.st_dev, parent.st_ino) != (pinned.st_dev, pinned.st_ino):
                    raise ValueError("incoming_folder_changed")

        recheck()
        yield fd, parent_fd, recheck
    finally:
        if fd is not None:
            os.close(fd)
        if parent_fd is not None:
            os.close(parent_fd)


def delete_file(src: Path, *, expected_identity=None, incoming_dir=None) -> VaracFileActionResult:
    src = Path(src)
    if not verified_file_action_supported():
        return VaracFileActionResult(action="delete", source=str(src), destination="", reason="verified_file_action_unavailable")
    try:
        with _verified_source(src, expected_identity, incoming_dir) as (_fd, parent_fd, recheck):
            recheck()
            if parent_fd is not None:
                os.unlink(src.name, dir_fd=parent_fd)
            else:
                src.unlink()
        log.info("varac_file_action: deleted unauthorized file %s", src)
        return VaracFileActionResult(action="delete", source=str(src), destination="", reason="deleted")
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "file_action_unavailable"
        return VaracFileActionResult(action="delete", source=str(src), destination="", reason=reason)


def quarantine_file(src: Path, quarantine_dir: Path, *, expected_identity=None, incoming_dir=None) -> VaracFileActionResult:
    src = Path(src)
    quarantine_dir = Path(quarantine_dir)
    destination_fd = None
    reserved = None
    directory_fd = None
    # The pathname fallback cannot unlink an open verified handle on Windows.
    # Fail before creating duplicate quarantine copies; a Windows handle-based
    # implementation needs its own native qualification.
    if not verified_file_action_supported():
        return VaracFileActionResult(action="quarantine", source=str(src), destination="", reason="verified_file_action_unavailable")
    try:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        if quarantine_dir.is_symlink() or quarantine_dir.resolve() != quarantine_dir.absolute():
            raise ValueError("quarantine_folder_not_safe")
        with _verified_source(src, expected_identity, incoming_dir) as (source_fd, parent_fd, recheck):
            if os.open in os.supports_dir_fd:
                directory_fd = os.open(quarantine_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
            stem, suffix = _split_name_and_suffix(src)
            for index in range(1, 257):
                name = src.name if index == 1 else f"{stem}-{index}{suffix}"
                dst = quarantine_dir / name
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                    destination_fd = os.open(name, flags, 0o600, dir_fd=directory_fd) if directory_fd is not None else os.open(dst, flags, 0o600)
                    reserved = dst
                    break
                except FileExistsError:
                    continue
            if destination_fd is None:
                raise ValueError("quarantine_destination_busy")
            with os.fdopen(os.dup(source_fd), "rb") as reader, os.fdopen(os.dup(destination_fd), "wb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
            recheck()
            if parent_fd is not None:
                os.unlink(src.name, dir_fd=parent_fd)
            else:
                src.unlink()
        log.info("varac_file_action: quarantined unauthorized file %s -> %s", src, reserved)
        return VaracFileActionResult(action="quarantine", source=str(src), destination=str(reserved), reason="quarantined")
    except (OSError, ValueError) as exc:
        # An incomplete/quarantined copy may remain after an I/O failure; retain
        # the original and disclose review rather than risk deleting either.
        reason = str(exc) if isinstance(exc, ValueError) else "file_action_unavailable"
        return VaracFileActionResult(action="quarantine", source=str(src), destination=str(reserved or ""), reason=reason)
    finally:
        if destination_fd is not None:
            os.close(destination_fd)
        if directory_fd is not None:
            os.close(directory_fd)
