
"""Prepare and verify a CommsPlan source installation before first launch."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from contextlib import contextmanager


MIN_PYTHON = (3, 10)
MAX_PYTHON = (3, 13)
MIN_FREE_BYTES = 512 * 1024 * 1024
REQUIRED_PROJECT_FILES = (
    "requirements.txt",
    "pyproject.toml",
    "freqinout/__init__.py",
    "freqinout/main.py",
    "freqinout/version.py",
    "freqinout/core/macos_qt_runtime.py",
    "freqinout/data/macos_qt_runtime.json",
)
INSTALL_RECEIPT = ".freqinout-install-verified.json"
BACKUP_RENAME_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0)


class InstallationError(RuntimeError):
    """A safe, operator-actionable installation failure."""


@contextmanager
def _source_install_lock(root: Path):
    """Serialize environment replacement; OS locks release after interruption."""
    descriptor = os.open(root / ".commsplan-install.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise InstallationError("Another setup is using this checkout. Wait for it to finish before trying again.") from error
        else:
            import fcntl
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise InstallationError("Another setup is using this checkout. Wait for it to finish before trying again.") from error
        yield
    finally:
        # Closing releases the OS lock, including exceptional exits. Keep the
        # file itself so another waiter cannot acquire a different inode.
        os.close(descriptor)


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _venv_python(venv: Path) -> Path:
    if sys.platform.startswith("win"):
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _run(command: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> None:
    subprocess.check_call(command, env=env, cwd=cwd)


def _python_is_usable(python: Path) -> bool:
    if not python.is_file():
        return False
    try:
        completed = subprocess.run(
            [str(python), "-c", "import sys; raise SystemExit(0 if sys.prefix != sys.base_prefix else 1)"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _unique_sibling(path: Path, suffix: str) -> Path:
    candidate = path.with_name(f"{path.name}.{suffix}")
    index = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{suffix}-{index}")
        index += 1
    return candidate


def _ensure_virtual_environment(root: Path, *, rebuild: bool = False) -> tuple[Path, Path | None]:
    venv = root / ".venv"
    python = _venv_python(venv)
    quarantined: Path | None = None
    try:
        if (venv.exists() or venv.is_symlink()) and (rebuild or not _python_is_usable(python)):
            reason = "prior-qt" if rebuild else "incomplete"
            quarantined = _unique_sibling(venv, f"{reason}-{_timestamp()}")
            print(f"Preserving the prior virtual environment as: {quarantined.name}")
            venv.rename(quarantined)
        if not venv.exists():
            print("Creating a clean virtual environment...")
            _run([sys.executable, "-m", "venv", str(venv)])
        python = _venv_python(venv)
        if not _python_is_usable(python):
            raise InstallationError(f"The virtual environment was created, but {python} is not usable.")
    except BaseException:
        if rebuild and quarantined is not None and (quarantined.exists() or quarantined.is_symlink()):
            if venv.exists() or venv.is_symlink():
                venv.rename(_unique_sibling(venv, f"failed-qt-{_timestamp()}"))
            quarantined.rename(venv)
        raise
    return python, quarantined


def _ensure_pip(python: Path) -> None:
    check = subprocess.run(
        [str(python), "-m", "pip", "--version"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode == 0:
        return
    print("The virtual environment is missing pip. Repairing it...")
    _run([str(python), "-m", "ensurepip", "--upgrade"])
    repaired = subprocess.run(
        [str(python), "-m", "pip", "--version"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if repaired.returncode != 0:
        raise InstallationError(f"pip could not be repaired in {python.parent.parent}.")


def _default_profile_root() -> Path:
    configured = str(os.environ.get("FREQINOUT_CONFIG_DIR", "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    receipt = Path(__file__).resolve().parent / ".freqinout-install-verified.json"
    if receipt.exists() or receipt.is_symlink():
        try:
            root = json.loads(receipt.read_text()).get("profile_root")
            if not isinstance(root, str) or not Path(root).is_absolute():
                raise ValueError("profile_root must be an absolute path")
            return Path(root)
        except (OSError, ValueError, TypeError) as exc:
            raise InstallationError("Cannot read the remembered profile; set FREQINOUT_CONFIG_DIR explicitly.") from exc
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "FreqInOut"
    return Path.home() / ".freqinout"


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    try:
        import ctypes

        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return False
        ctypes.windll.kernel32.CloseHandle(process)
        return True
    except Exception:
        return True


def _active_fio_lock(profile_root: Path) -> bool:
    lock_path = profile_root / "freqinout.lock"
    if not lock_path.exists():
        return False
    try:
        first_line = lock_path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        pid = int(first_line.strip())
    except (OSError, ValueError, IndexError):
        raise InstallationError(
            f"The application lock file could not be validated: {lock_path}\n"
            "Close FIO/CommsPlan. If it is already closed, restart the computer before retrying."
        )
    return _pid_is_running(pid)


def _sqlite_quick_check(path: Path) -> None:
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        # Connection.__exit__ handles transactions, but does not close the file.
        # Close deterministically before Windows removes the validation copy.
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            rows = [str(row[0]) for row in conn.execute("PRAGMA quick_check")]
    except sqlite3.Error as exc:
        raise InstallationError(
            f"Database validation failed for {path}: {exc}\n"
            "The installer made no changes. Keep this database and contact CommsPlan support before upgrading."
        ) from exc
    if rows != ["ok"]:
        detail = "; ".join(rows[:5]) or "unknown integrity error"
        raise InstallationError(
            f"Database validation failed for {path}: {detail}\n"
            "The installer made no changes. Keep this database and contact CommsPlan support before upgrading."
        )


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _hash_file(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _existing_station_database(profile_root: Path) -> Path | None:
    path = profile_root / "config" / "freqinout.db"
    databases = list((profile_root / "config").glob("*.db"))
    if databases and (not path.is_file() or any(database.stat().st_size == 0 for database in databases)):
        raise InstallationError("The station contains a missing or empty database. Keep the profile and contact CommsPlan support before upgrading.")
    return path if path.is_file() else None


def _finalize_verified_profile_backup(temporary_dir: Path, final_dir: Path) -> Path:
    """Give a verified backup its preferred name without discarding valid data.

    Windows security/indexing software can briefly or persistently deny a
    same-directory rename even though FIO created and verified every file. The
    friendly name is presentation only: after bounded retries, retain the
    verified staging directory and let the installation receipt record its
    actual path. Other filesystem errors remain fatal.
    """

    last_error: PermissionError | None = None
    for attempt in range(len(BACKUP_RENAME_RETRY_DELAYS) + 1):
        try:
            temporary_dir.rename(final_dir)
            return final_dir
        except PermissionError as exc:
            last_error = exc
            if final_dir.is_dir() and not temporary_dir.exists():
                return final_dir
            if attempt < len(BACKUP_RENAME_RETRY_DELAYS):
                time.sleep(BACKUP_RENAME_RETRY_DELAYS[attempt])

    if (
        not temporary_dir.is_dir()
        or not (temporary_dir / "config").is_dir()
        or not (temporary_dir / "manifest.json").is_file()
    ):
        if last_error is not None:
            raise last_error
        raise InstallationError("The verified station backup is no longer available.")
    print(
        "Backup naming warning: the operating system kept the verified backup "
        "under its temporary folder name. Its contents and databases passed "
        "verification, so installation can continue."
    )
    return temporary_dir


def _create_verified_profile_backup(profile_root: Path, *, held_lock_pid: int | None = None) -> Path | None:
    if (profile_root / ".commsplan-copy-incomplete").exists():
        raise InstallationError("Profile copy is incomplete; use the original profile. Installation selection was not changed.")
    station_db = _existing_station_database(profile_root)
    if station_db is None:
        print(f"New installation detected. No existing FIO/CommsPlan station profile was found at {profile_root}.")
        return None
    active_lock = _active_fio_lock(profile_root)
    if held_lock_pid is not None:
        try:
            lock_pid = int((profile_root / "freqinout.lock").read_text(encoding="utf-8").splitlines()[0])
        except (OSError, ValueError, IndexError) as exc:
            raise InstallationError("The startup lock could not be verified before backup.") from exc
        if held_lock_pid != os.getpid() or lock_pid != held_lock_pid or not active_lock:
            raise InstallationError("The startup backup does not own the station lock.")
    elif active_lock:
        raise InstallationError(
            "FIO/CommsPlan is still running. Close FIO/CommsPlan and its companion radio applications, then rerun this installer."
        )

    config_dir = profile_root / "config"
    database_paths = tuple(sorted(config_dir.glob("*.db")))
    if not database_paths:
        raise InstallationError(f"An existing station was detected, but no databases were found in {config_dir}.")
    print(f"Existing station detected at: {profile_root}")
    print("Capturing station databases for isolated backup validation...")
    config_bytes = sum(path.stat().st_size for path in config_dir.rglob("*") if path.is_file())
    backup_free_bytes = shutil.disk_usage(profile_root).free
    backup_required_bytes = 2 * config_bytes + (64 * 1024 * 1024)
    if backup_free_bytes < backup_required_bytes:
        raise InstallationError(
            "There is not enough free space to create and verify the station backup. "
            f"Required: {backup_required_bytes // (1024 * 1024)} MB; "
            f"available: {backup_free_bytes // (1024 * 1024)} MB at {profile_root}."
        )

    backup_root = profile_root / "backups"
    if backup_root.is_symlink():
        raise InstallationError("Station backup directory is a symbolic link; use a reviewed backup procedure before upgrading.")
    created_backup_root = not backup_root.exists()
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = _timestamp()
    final_dir = backup_root / f"pre-install-{stamp}"
    index = 2
    while final_dir.exists():
        final_dir = backup_root / f"pre-install-{stamp}-{index}"
        index += 1
    temporary_dir = Path(tempfile.mkdtemp(prefix=".pre-install-", dir=backup_root))
    try:
        if config_dir.is_symlink() or any(path.is_symlink() for path in config_dir.rglob("*")):
            raise InstallationError("Station configuration contains symbolic links; use a reviewed backup procedure before upgrading.")
        source_hashes = _file_hashes(config_dir)
        copied_config = temporary_dir / "config"
        shutil.copytree(config_dir, copied_config)
        backup_hashes = _file_hashes(copied_config)
        if source_hashes != backup_hashes or source_hashes != _file_hashes(config_dir):
            raise InstallationError("The station changed during backup or the copied files did not match. Close all writers and retry.")
        # SQLite mode=ro may still interact with WAL/SHM. Validate a second
        # disposable copy, keeping both the source and the raw verified backup
        # byte-for-byte unchanged, including any pending journal data.
        with tempfile.TemporaryDirectory(prefix=".backup-validation-", dir=backup_root) as validation:
            validation_config = Path(validation) / "config"
            shutil.copytree(copied_config, validation_config)
            for path in sorted(validation_config.glob("*.db")):
                _sqlite_quick_check(path)
        if source_hashes != _file_hashes(config_dir) or backup_hashes != _file_hashes(copied_config):
            raise InstallationError("The station changed during backup validation. Close all writers and retry.")
        manifest = {
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "verification_status": "verified",
            "profile_root": str(profile_root),
            "source_config": str(config_dir),
            "files": source_hashes,
            "database_quick_check": {path.name: "ok" for path in database_paths},
        }
        (temporary_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
        final_dir = _finalize_verified_profile_backup(temporary_dir, final_dir)
    except Exception:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        if created_backup_root:
            try:
                backup_root.rmdir()  # Remove only our empty directory, never prior backups.
            except OSError:
                pass
        raise
    print(f"Verified pre-install station backup: {final_dir}")
    return final_dir


def _project_version(root: Path) -> str:
    source = (root / "freqinout" / "version.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', source, re.MULTILINE)
    if not match:
        raise InstallationError("CommsPlan version metadata is missing or invalid.")
    return match.group(1)


def _validate_project(root: Path) -> str:
    missing = [relative for relative in REQUIRED_PROJECT_FILES if not (root / relative).is_file()]
    if missing:
        raise InstallationError("The CommsPlan release is incomplete. Missing: " + ", ".join(missing))
    free_bytes = shutil.disk_usage(root).free
    if free_bytes < MIN_FREE_BYTES:
        raise InstallationError(
            f"At least 512 MB of free disk space is required; only {free_bytes // (1024 * 1024)} MB is available."
        )
    return _project_version(root)


def _verify_runtime(python: Path, root: Path) -> None:
    print("Running an isolated installation check...")
    with tempfile.TemporaryDirectory(prefix="freqinout-install-check-") as profile:
        env = os.environ.copy()
        env["FREQINOUT_CONFIG_DIR"] = profile
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        script = (
            "from freqinout.core import db_initializer; "
            "from freqinout.core.radio_catalog import load_radio_catalog; "
            "from freqinout.version import __version__; "
            "import bleak, freqinout.main, meshcore, meshtastic, PySide6; "
            "db_initializer.ensure_all_tables(); "
            "assert load_radio_catalog().get('entries'); "
            "print(__version__)"
        )
        _run([str(python), "-c", script], env=env, cwd=root)
    for launcher in ("start-freqinout.sh", "start-freqinout.cmd", "start-commsplan.sh", "start-commsplan.cmd"):
        if not (root / launcher).is_file():
            raise InstallationError(f"Required launcher is missing: {launcher}")
    if os.name != "nt":
        for launcher in ("start-freqinout.sh", "start-multi-rig.sh", "start-commsplan.sh"):
            (root / launcher).chmod((root / launcher).stat().st_mode | 0o111)


def _macos_runtime_is_current(python: Path, root: Path) -> bool:
    if not _python_is_usable(python):
        return False
    try:
        result = subprocess.run(
            [str(python), "-m", "freqinout.core.macos_qt_runtime"], cwd=root,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _write_install_receipt(root: Path, python: Path, version: str, backup: Path | None) -> None:
    receipt = {
        "verified_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": version,
        "python": str(python.resolve()),
        "requirements_sha256": _hash_file(root / "requirements.txt"),
        "profile_root": str(_default_profile_root()),
        "pre_install_backup": str(backup) if backup is not None else "",
    }
    destination = root / INSTALL_RECEIPT
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(destination)


def install() -> None:
    if not (MIN_PYTHON <= sys.version_info[:2] <= MAX_PYTHON):
        raise InstallationError(
            "CommsPlan requires Python 3.10 through 3.13; found "
            f"{sys.version_info.major}.{sys.version_info.minor}."
        )
    root = Path(__file__).resolve().parent
    if sys.platform == "darwin":
        with _source_install_lock(root):
            _install_from_root(root)
    else:
        _install_from_root(root)


def _install_from_root(root: Path) -> None:
    version = _validate_project(root)
    macos_wheels = []
    if sys.platform == "darwin":
        from freqinout.core.macos_qt_runtime import ensure_macos_host, prepare_wheelhouse
        wheelhouse = Path(os.environ.get("COMMSPLAN_QT_WHEELHOUSE") or root / ".qt-runtime" / "macos15")
        try:
            ensure_macos_host()
            macos_wheels = prepare_wheelhouse(wheelhouse, url=os.environ.get("COMMSPLAN_QT_RUNTIME_URL", ""))
        except (RuntimeError, OSError, ValueError) as error:
            raise InstallationError(str(error)) from error
    print(f"Preparing CommsPlan {version} from: {root}")
    backup = _create_verified_profile_backup(_default_profile_root())
    if sys.platform == "darwin":
        rebuild = not _macos_runtime_is_current(_venv_python(root / ".venv"), root)
        python, quarantined = _ensure_virtual_environment(root, rebuild=rebuild)
    else:
        python, quarantined = _ensure_virtual_environment(root)
    new_environment = (root / ".venv").stat()
    try:
        _ensure_pip(python)
        if macos_wheels:
            print("Installing the verified macOS 15 Qt runtime...")
            _run([str(python), "-m", "pip", "install", "--no-index", *(str(path) for path in macos_wheels)])
        requirements = root / "requirements.txt"
        print("Installing CommsPlan requirements...")
        _run([str(python), "-m", "pip", "install", "-r", str(requirements)])
        _verify_runtime(python, root)
        _write_install_receipt(root, python, version, backup)
    except BaseException:
        if macos_wheels and quarantined is not None:
            active = root / ".venv"
            try:
                current = active.stat()
                if (current.st_dev, current.st_ino) == (new_environment.st_dev, new_environment.st_ino):
                    retained = _unique_sibling(active, f"failed-qt-{_timestamp()}")
                    active.rename(retained)
                    quarantined.rename(active)
                    print(f"Prior Python environment restored. The failed setup was retained at: {retained}")
            except OSError:
                print(f"The prior Python environment remains available at: {quarantined}")
        raise
    if sys.platform.startswith("win"):
        run_hint = r".\start-commsplan.cmd"
    else:
        run_hint = "./start-commsplan.sh"
    if quarantined is not None:
        print(f"The prior environment was retained at: {quarantined}")
    print(f"Installation verified. Run: {run_hint}")


def main() -> None:
    try:
        install()
    except (InstallationError, OSError, subprocess.SubprocessError) as exc:
        print("", file=sys.stderr)
        print("Installation failed. Do not launch CommsPlan.", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
