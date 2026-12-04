"""Transfer station-wide safety state from the legacy root on a worker."""

from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading

from PySide6.QtCore import QLockFile

from freqinout.core.startup_lock import try_acquire_single_instance_lock

_process_lock = threading.Lock()
_MARKER = ".station-safety-state-v1"


def _acquire(lock_path: Path, stack: ExitStack) -> None:
    lock = QLockFile(str(lock_path))
    lock.setStaleLockTime(0)
    if not try_acquire_single_instance_lock(lock):
        raise RuntimeError(f"Station safety state is in use: {lock_path.name}")
    stack.callback(lock.unlock)


def _database_snapshot(source: Path, target: Path) -> None:
    """Create a complete standalone SQLite snapshot, including committed WAL."""
    try:
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=.5)) as original:
            with closing(sqlite3.connect(target, timeout=.5)) as copy:
                original.backup(copy)
                if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("The legacy SWR safety journal failed its integrity check")
    except sqlite3.Error as exc:
        raise RuntimeError(f"Could not copy the legacy SWR safety journal: {exc}") from exc


def _logical_dump(path: Path) -> tuple[str, ...]:
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=.5)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("An SWR safety journal failed its integrity check")
            return tuple(db.iterdump())
    except sqlite3.Error as exc:
        raise RuntimeError(f"Could not inspect the SWR safety journal: {exc}") from exc


def _sync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_once(source: Path, target: Path, *, sqlite: bool = False) -> None:
    if source.is_symlink() or not source.is_file():
        raise RuntimeError(f"Station safety source is not a regular file: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise RuntimeError(f"Station safety destination is a symbolic link: {target}")
    if target.exists():
        same = (_logical_dump(source) == _logical_dump(target)) if sqlite else (
            source.read_bytes() == target.read_bytes()
        )
        if not same:
            raise RuntimeError(f"Both station safety locations contain different data: {target.name}")
        return

    fd, name = tempfile.mkstemp(prefix=".station-state-", dir=target.parent)
    os.close(fd)
    staged = Path(name)
    try:
        if sqlite:
            _database_snapshot(source, staged)
            with staged.open("rb") as completed:
                os.fsync(completed.fileno())
        else:
            with source.open("rb") as reader, staged.open("wb") as writer:
                while block := reader.read(65536):
                    writer.write(block)
                writer.flush()
                os.fsync(writer.fileno())
        # Link publication cannot replace an independently created destination.
        try:
            os.link(staged, target)
            _sync_directory(target.parent)
        except FileExistsError:
            _copy_once(source, target, sqlite=sqlite)
    finally:
        staged.unlink(missing_ok=True)


def _legacy_fingerprints(legacy: Path) -> dict[str, str | None]:
    journal = legacy / "swr-protection.sqlite"
    if journal.is_symlink():
        raise RuntimeError("Legacy SWR journal is a symbolic link")
    swr = None
    if journal.exists():
        content = "\n".join(_logical_dump(journal)).encode()
        swr = hashlib.sha256(content).hexdigest()
    recovery = legacy / "varac-ptt-recovery"
    if recovery.is_symlink():
        raise RuntimeError("Legacy VarAC recovery directory is a symbolic link")
    states = []
    if recovery.exists():
        if not recovery.is_dir():
            raise RuntimeError("Legacy VarAC recovery path is not a directory")
        for state in sorted(recovery.glob("flrig-*.state")):
            if state.is_symlink() or not state.is_file():
                raise RuntimeError(f"Invalid VarAC recovery marker: {state.name}")
            states.append([state.name, hashlib.sha256(state.read_bytes()).hexdigest()])
    return {"swr": swr, "varac": hashlib.sha256(json.dumps(states).encode()).hexdigest()}


def verify_legacy_state(legacy: Path, target: Path, *, section: str | None = None) -> None:
    """Reject legacy safety changes made after a completed handoff."""
    marker = Path(target) / _MARKER
    if marker.is_symlink() or not marker.is_file():
        raise RuntimeError("Station safety migration has not completed")
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8"))
        current = _legacy_fingerprints(Path(legacy))
        fields = (section,) if section else ("swr", "varac")
        if any(recorded[field] != current[field] for field in fields):
            raise RuntimeError(
                "Legacy station safety state changed after migration. "
                "Close older CommsPlan versions and review the station safety records."
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Station safety migration record is invalid") from exc


def acquire_legacy_owner(legacy: Path, filename: str) -> QLockFile | None:
    """Keep an existing legacy authority locked against older CP versions."""
    legacy = Path(legacy)
    if not legacy.exists():
        return None
    if legacy.is_symlink() or not legacy.is_dir():
        raise RuntimeError("Legacy station safety directory is unavailable")
    lock = QLockFile(str(legacy / filename))
    lock.setStaleLockTime(0)
    if not try_acquire_single_instance_lock(lock):
        raise RuntimeError(f"Legacy station safety state is in use: {filename}")
    return lock


def prepare_station_safety_state(legacy: Path, target: Path) -> None:
    """Copy known safety state once, leaving the legacy profile untouched.

    Call on a worker before using the station journal, coordination authority,
    or VarAC recovery files. Fail closed if either station is active or the
    destination conflicts. The marker is published last so a retry can finish
    an interrupted copy.
    """
    legacy, target = Path(legacy), Path(target)
    if legacy == target:
        return
    with _process_lock:
        target.mkdir(parents=True, exist_ok=True)
        marker = target / _MARKER
        if marker.is_symlink():
            raise RuntimeError("Station safety migration marker is a symbolic link")
        if marker.is_file():
            verify_legacy_state(legacy, target)
            return
        with ExitStack() as stack:
            _acquire(target / ".station-safety-migration.lock", stack)
            if marker.is_file():
                verify_legacy_state(legacy, target)
                return
            if legacy.exists():
                if legacy.is_symlink() or not legacy.is_dir():
                    raise RuntimeError("Legacy station safety directory is unavailable")
                _acquire(legacy / "tx-coordination.lock", stack)
                _acquire(legacy / "swr-protection.sqlite.lock", stack)
                recovery = legacy / "varac-ptt-recovery"
                if recovery.is_symlink():
                    raise RuntimeError("Legacy VarAC recovery directory is a symbolic link")
                if recovery.exists() and not recovery.is_dir():
                    raise RuntimeError("Legacy VarAC recovery path is not a directory")
                states = sorted(recovery.glob("flrig-*.state")) if recovery.exists() else []
                for state in states:
                    if not re.fullmatch(r"flrig-[0-9]+\.state", state.name):
                        raise RuntimeError(f"Invalid VarAC recovery marker: {state.name}")
                locks = set(state.with_suffix(".lock") for state in states)
                if recovery.exists():
                    locks.update(recovery.glob("flrig-*.lock"))
                if locks:
                    if os.name != "posix":
                        raise RuntimeError("Legacy VarAC recovery requires POSIX file locking")
                    import fcntl
                    for lock_path in sorted(locks):
                        if not re.fullmatch(r"flrig-[0-9]+\.lock", lock_path.name):
                            raise RuntimeError(f"Invalid VarAC recovery lock: {lock_path.name}")
                        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                        stack.callback(os.close, fd)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError as exc:
                            raise RuntimeError(f"VarAC recovery is active: {lock_path.name}") from exc
                    for state in states:
                        _copy_once(state, target / "varac-ptt-recovery" / state.name)
                swr = legacy / "swr-protection.sqlite"
                if not swr.exists() and any(Path(str(swr) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                    raise RuntimeError("Legacy SWR database has an orphaned journal")
                if swr.exists() or swr.is_symlink():
                    _copy_once(swr, target / swr.name, sqlite=True)
            fd, name = tempfile.mkstemp(prefix=".station-state-complete-", dir=target)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(json.dumps(_legacy_fingerprints(legacy), sort_keys=True).encode("utf-8"))
                    output.flush()
                    os.fsync(output.fileno())
                os.link(name, marker)
                _sync_directory(target)
            except FileExistsError:
                pass
            finally:
                Path(name).unlink(missing_ok=True)
