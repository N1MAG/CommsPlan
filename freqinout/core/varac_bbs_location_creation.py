"""Explicit, worker-owned location saves. No filesystem work during preview.

The journal never treats an existing directory as ours without an inode receipt.
A crash in the mkdir/receipt gap deliberately requires operator review.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from freqinout.core.sqlite_utils import connect_sqlite
from freqinout.core import varac_bbs_library_store as library


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def location_revision(location):
    return hashlib.sha256(_json(asdict(location)).encode()).hexdigest() if location is not None else ""


def suggested_folder_name(name):
    return re.sub(r"[^\w.-]+", "-", str(name).strip().lower(), flags=re.UNICODE).strip(".-_")[:100]


def _child_name(value):
    name = str(value)
    if (not name or name in {".", ".."} or name != name.strip(" .")
            or any(ch in name for ch in '/\\:<>"|?*') or any(ord(ch) < 32 for ch in name)
            or len(name.encode("utf-8")) > 200 or name.split(".")[0].upper() in
            {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}):
        raise ValueError("Choose a single folder name without path separators or reserved names.")
    return name


def _path(value):
    raw = str(value).strip()
    if not raw:
        raise ValueError("Choose an existing parent folder first.")
    path = Path(raw).expanduser()
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Use a full folder path without parent-directory (..) segments.")
    return path


def _identity(info):
    return _json([info.st_dev, info.st_ino])


@contextmanager
def _directory(path):
    """Open each component without following aliases; keep the directory pinned."""
    path = _path(path)
    fd = None
    try:
        if os.name == "nt":
            for part in [path, *path.parents]:
                if part.is_symlink():
                    raise ValueError("Symbolic-link folders cannot be used for this operation.")
            info = path.stat()
        else:
            fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
            for part in path.parts[1:]:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=fd)
                os.close(fd)
                fd = next_fd
            info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("The selected path is not a folder.")
        yield fd, _identity(info)
    finally:
        if fd is not None:
            os.close(fd)


def observe_location_parent(path):
    """Read a default-parent identity on the catalog worker, never during typing."""
    try:
        canonical = _path(path).resolve(strict=True)
        with _directory(canonical) as (_, identity):
            return dict(path=str(canonical), configured_path=str(path), identity=identity)
    except (OSError, RuntimeError, ValueError) as exc:
        return dict(path=str(path or ''), identity='', error=str(exc))


@contextmanager
def _lock(db_path):
    fd = os.open(str(db_path) + ".bbs-locations.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def ensure_location_creation_schema(conn):
    library.ensure_bbs_library_schema(conn)
    marker = conn.execute("SELECT value FROM bbs_library_meta WHERE key='location_creation_schema_version'").fetchone()
    if marker:
        if marker[0] != "1":
            raise RuntimeError("This location operation format requires a newer CommsPlan.")
        return
    library._backup_v1_database(conn, reason="bbs-location-creation-v1")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS bbs_location_operations(
            operation_id TEXT PRIMARY KEY, request_json TEXT NOT NULL,
            parent_path TEXT NOT NULL, parent_identity TEXT NOT NULL,
            folder_path TEXT NOT NULL, folder_identity TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '',
            staging_name TEXT NOT NULL DEFAULT '',
            updated_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("INSERT INTO bbs_library_meta VALUES('location_creation_schema_version','1')")


def pending_location_operations(conn, *, offset=0):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_location_operations'").fetchone():
        return ()
    return tuple(dict(operation_id=row[0], request=json.loads(row[1]), folder=row[2], detail=row[3], state=row[4])
                 for row in conn.execute("SELECT operation_id,request_json,folder_path,detail,state FROM bbs_location_operations ORDER BY CASE WHEN state='committed' THEN 1 ELSE 0 END, updated_utc DESC, operation_id LIMIT 50 OFFSET ?", (max(0, int(offset)),)))


def location_operation_count(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_location_operations'").fetchone():
        return 0
    return int(conn.execute('SELECT COUNT(*) FROM bbs_location_operations').fetchone()[0])


def _validate_catalog(conn, request):
    from freqinout.core.bbs_named_access_policy import check_location_assignment
    check_location_assignment(conn, request['values'])
    rows = {row.location_id: row for row in library.list_bbs_locations(conn, include_disabled=True)}
    location_id = request['values']['location_id']
    existing = rows.get(location_id)
    if location_revision(existing) != request.get('expected_revision', ''):
        raise ValueError("This location changed elsewhere. Refresh and review before saving.")
    seen = {location_id}
    parent = request['values'].get('parent_location_id', '')
    while parent:
        if parent in seen or parent not in rows:
            raise ValueError("The parent location is missing or would create a cycle. Refresh and choose again.")
        seen.add(parent)
        parent = rows[parent].parent_location_id
    root = request.get('expected_managed_root')
    if root is not None:
        row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_managed_root'").fetchone()
        if str(row[0] if row else '') != root:
            raise ValueError("The managed-library folder changed. Refresh and review the folder choice.")


def _check_directory_path(path, expected):
    with _directory(path) as (_, identity):
        if identity != expected:
            raise ValueError("The folder was replaced. Its contents were left untouched; review before retrying.")


def _check_parent_alias(request, parent_path):
    alias = request.get('expected_parent_alias')
    if alias and _path(alias).resolve(strict=True) != parent_path:
        raise ValueError('The configured parent folder now points elsewhere. Refresh and review before saving.')


def _reject_duplicate_folder(conn, values, folder):
    for location in library.list_bbs_locations(conn, include_disabled=True):
        if location.source_dir == str(folder) and location.name == values['name']:
            raise ValueError(f"This folder is already saved as {location.name}. Select the existing location instead of adding it again.")


def _move_directory_exclusive(parent_fd, stage, folder):
    """Publish an owned private directory without replacing any final name."""
    if os.name == 'nt':
        os.rename(stage, folder)  # Windows rename refuses an existing destination.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    name, flags = ('renameatx_np', 0x4) if sys.platform == 'darwin' else ('renameat2', 1)
    function = getattr(libc, name, None)
    if function is None:
        raise RuntimeError('Exclusive folder publication is unavailable on this system; choose an existing folder instead.')
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(parent_fd, os.fsencode(stage.name), parent_fd, os.fsencode(folder.name), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(folder))
    os.fsync(parent_fd)


@dataclass(frozen=True)
class LocationSaveResult:
    location_id: str
    name: str
    folder: str
    created: bool = False
    resumed: bool = False


def save_location(db_path, request):
    """Save a captured request; only explicit new-location Saves create folders."""
    request = json.loads(_json(request))
    values = dict(request['values'])
    mode = request.get('mode', 'catalog')
    operation_id = str(request.get('operation_id', ''))
    if not values.get('location_id') or not str(values.get('name', '')).strip():
        raise ValueError("Location name and identity are required.")
    if mode not in {'catalog', 'create', 'existing'}:
        raise ValueError("Choose Create folder or Use existing folder.")
    values['access_rule'] = library._normalize_access_rule(values.get('access_rule', 'Public'))
    values['retention_mode'] = library._normalize_retention_mode(values.get('retention_mode', 'global_default'))
    values.setdefault('parent_location_id', '')
    values.setdefault('retention_days', 0)
    values.setdefault('metadata', {})
    from freqinout.core.bbs_access_policy import validate_location_access
    validate_location_access(values['access_rule'], values['metadata'])
    if mode == 'create':
        parent_path = _path(request.get('parent_folder', ''))
        folder = parent_path / _child_name(request.get('child_name', ''))
        values['source_dir'] = str(folder)
    elif mode == 'existing':
        folder = _path(values.get('source_dir', ''))
        parent_path = folder.parent
        values['source_dir'] = str(folder)
    request['values'] = values
    try:
        with _lock(db_path), connect_sqlite(db_path) as conn:
            library.ensure_bbs_library_schema(conn)
            if mode == 'catalog':
                if not request.get('expected_revision'):
                    raise ValueError('Select an existing location to edit, or choose a folder for a new location.')
                conn.execute('BEGIN IMMEDIATE')
                with conn:
                    _validate_catalog(conn, request)
                    from freqinout.core.bbs_named_access_policy import apply_location_assignment
                    apply_location_assignment(conn, values)
                    if request.get('duration_review') is not None:
                        from freqinout.core.bbs_retention import apply_duration_review
                        apply_duration_review(conn, values, request['duration_review'])
                    library.upsert_bbs_location(conn, **values)
                return LocationSaveResult(values['location_id'], values['name'], values.get('source_dir', ''))
            if not operation_id or request.get('expected_revision'):
                raise ValueError("Folder creation is available only for a new location.")
            ensure_location_creation_schema(conn)
            conn.execute('PRAGMA synchronous=FULL')
            row = conn.execute("SELECT request_json,parent_path,parent_identity,folder_path,folder_identity,state,staging_name FROM bbs_location_operations WHERE operation_id=?", (operation_id,)).fetchone()
            resumed = bool(row)
            if row:
                if row[0] != _json(request):
                    raise ValueError("This unfinished operation has different options. Resume its saved options or cancel and start a new location.")
                if row[5] == 'committed':
                    current = next((loc for loc in library.list_bbs_locations(conn, include_disabled=True) if loc.location_id == values['location_id']), None)
                    if current is None or asdict(current) != asdict(library.BbsLocationRecord(**values)):
                        raise ValueError("The completed location changed. Refresh before editing it.")
                    return LocationSaveResult(values['location_id'], values['name'], row[3], mode == 'create', True)
            _validate_catalog(conn, request)
            _check_parent_alias(request, parent_path)
            with _directory(parent_path) as (parent_fd, parent_identity):
                if request.get('expected_parent_identity') and parent_identity != request['expected_parent_identity']:
                    raise ValueError("The previously reviewed parent folder was replaced. Refresh and review it before saving.")
                if mode == 'existing':
                    _reject_duplicate_folder(conn, values, folder)
                if row and (str(parent_path) != row[1] or parent_identity != row[2] or str(folder) != row[3]):
                    raise ValueError("The parent folder changed. Nothing was created; review the unfinished operation.")
                if not row:
                    if mode == 'create' and (folder.exists() or folder.is_symlink()):
                        raise ValueError("That folder already exists. Choose Use existing folder explicitly or a different folder name.")
                    stage_name = '.cp-bbs-location-' + uuid.uuid4().hex + '.pending'
                    conn.execute("INSERT INTO bbs_location_operations(operation_id,request_json,parent_path,parent_identity,folder_path,staging_name) VALUES(?,?,?,?,?,?)",
                                 (operation_id, _json(request), str(parent_path), parent_identity, str(folder), stage_name))
                    conn.commit()
                owned = row[4] if row else ''
                stage_name = row[6] if row else stage_name
                stage = parent_path / stage_name
                try:
                    if mode == 'create':
                        if owned and (folder.exists() or folder.is_symlink()):
                            _check_directory_path(folder, owned)
                        else:
                            if not owned:
                                if stage.exists() or stage.is_symlink():
                                    raise ValueError(f"Unrecognized staging folder retained at {stage}; it was not adopted.")
                                if parent_fd is None:
                                    stage.mkdir(mode=0o700)
                                else:
                                    os.mkdir(stage_name, mode=0o700, dir_fd=parent_fd)
                                    os.fsync(parent_fd)
                                if parent_fd is None:
                                    with _directory(stage) as (_, identity):
                                        owned = identity
                                else:
                                    child_fd = os.open(stage_name, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
                                    try:
                                        owned = _identity(os.fstat(child_fd))
                                    finally:
                                        os.close(child_fd)
                                conn.execute("UPDATE bbs_location_operations SET folder_identity=?,updated_utc=CURRENT_TIMESTAMP WHERE operation_id=?", (owned, operation_id))
                                conn.commit()
                            _check_directory_path(parent_path, parent_identity)
                            _check_directory_path(stage, owned)
                            _move_directory_exclusive(parent_fd, stage, folder)
                            _check_directory_path(folder, owned)
                    else:
                        with _directory(folder) as (_, identity):
                            if owned and identity != owned:
                                raise ValueError("The selected existing folder was replaced. Review before retrying.")
                            owned = identity
                            conn.execute("UPDATE bbs_location_operations SET folder_identity=? WHERE operation_id=?", (owned, operation_id))
                            conn.commit()
                    _check_parent_alias(request, parent_path)
                    _check_directory_path(parent_path, parent_identity)
                    _check_directory_path(folder, owned)
                    conn.execute('BEGIN IMMEDIATE')
                    _validate_catalog(conn, request)
                    if mode == 'existing':
                        _reject_duplicate_folder(conn, values, folder)
                    from freqinout.core.bbs_named_access_policy import apply_location_assignment
                    apply_location_assignment(conn, values)
                    library.upsert_bbs_location(conn, **values)
                    _check_parent_alias(request, parent_path)
                    _check_directory_path(parent_path, parent_identity)
                    _check_directory_path(folder, owned)
                    conn.execute("UPDATE bbs_location_operations SET state='committed',detail='',updated_utc=CURRENT_TIMESTAMP WHERE operation_id=?", (operation_id,))
                    conn.commit()
                    return LocationSaveResult(values['location_id'], values['name'], str(folder), mode == 'create', resumed)
                except Exception as exc:
                    conn.rollback()
                    detail = str(exc)
                    # Never remove a directory through a check-then-rmdir race.
                    # Retain even an empty owned folder; explicit retry can reuse
                    # its receipt. An unrecognized replacement is never adopted.
                    if mode == 'create' and owned:
                        detail += f" Folder retained at {folder if folder.exists() else stage}; no content was removed. Resume this operation after reviewing it."
                    elif mode == 'create' and (folder.exists() or folder.is_symlink()):
                        detail += f" Unrecognized folder retained at {folder}; choose Use existing folder only after reviewing it."
                    try:
                        conn.execute("UPDATE bbs_location_operations SET state='failed',detail=?,folder_identity=?,updated_utc=CURRENT_TIMESTAMP WHERE operation_id=?", (detail, owned, operation_id))
                        conn.commit()
                    except Exception:
                        pass  # durable pre-I/O reservation remains available
                    raise RuntimeError(detail) from exc
    except BlockingIOError as exc:
        raise RuntimeError("Another location Save is running. Your form is retained; try again when it finishes.") from exc
