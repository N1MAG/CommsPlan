"""Explicit, worker-only BBS publication/archive plans. Originals never move."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack, nullcontext
from dataclasses import dataclass, replace
import hashlib
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import uuid

from freqinout.core.sqlite_utils import connect_sqlite, connect_sqlite_readonly

MAX_FILE_BYTES = 64 * 1024 * 1024


class BbsFileActionError(ValueError):
    pass


@dataclass(frozen=True)
class ArchiveCopy:
    live_root: str
    source: str
    destination: str
    identity: str
    sha256: str
    manifest_path: str
    manifest_digest: str
    artifact_id: str = ''


@dataclass(frozen=True)
class BbsFileActionPlan:
    action: str
    plan_id: str
    artifact_id: str = ''
    location_id: str = ''
    source_path: str = ''
    managed_root: str = ''
    state: str = ''
    copies: tuple[ArchiveCopy, ...] = ()
    details: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()
    lock_roots: tuple[str, ...] = ()
    helper_copies: tuple[ArchiveCopy, ...] = ()
    receipt_copies: tuple[ArchiveCopy, ...] = ()
    protected_sources: tuple[str, ...] = ()
    catalog_state: str = ''


@dataclass(frozen=True)
class BbsFileActionResult:
    changed: bool = False
    archived: int = 0
    detail: str = ''
    errors: tuple[str, ...] = ()


def managed_bbs_catalogue_present(conn):
    """Durable ownership, including paused/removed locations; empty legacy is distinct."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('bbs_locations', 'bbs_artifacts', 'bbs_location_artifacts', 'bbs_source_publication_decisions', 'bbs_automation_operations'):
        if table in tables and conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
            return True
    return bool('bbs_library_meta' in tables and conn.execute("SELECT 1 FROM bbs_library_meta WHERE key IN ('station_managed_root','station_default_location_id') AND value<>'' LIMIT 1").fetchone())


def archive_legacy_bbs_file(db_path, *, file_path, archive_dir, source_root, archive_context='live', expected_identity='', expected_hash=''):
    """Worker API. None means use managed review; catalogue errors never fall back."""
    from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name
    from freqinout.core.varac_bbs_vault import unique_bbs_archive_destination, BbsFileActionResult as LegacyResult
    path = Path(file_path)
    if is_fio_bbs_helper_file_name(path.name) or path.name.lower().endswith('.varac_gzip'):
        return LegacyResult(False, 'archive', str(path), detail='Helpers and native transfer files are managed separately.')
    # Hold the existing active catalogue's writer reservation through the
    # legacy move. A managed setup cannot be created between check and move.
    uri = Path(db_path).resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if managed_bbs_catalogue_present(conn):
            return None
        try:
            _ordinary(path)
            identity, digest = _identity(path), _digest(path)
            if (expected_identity and identity != expected_identity) or (expected_hash and digest != expected_hash):
                raise BbsFileActionError('File changed since review. Select it again before archiving.')
            archive, source_folder = Path(archive_dir).expanduser().absolute(), Path(source_root).expanduser().resolve()
            if (archive.is_symlink() or archive.resolve().is_relative_to(source_folder)
                    or not path.resolve().is_relative_to(source_folder)):
                raise BbsFileActionError('Archive must be outside the selected source folder.')
            context = Path(str(archive_context))
            if context.is_absolute() or '..' in context.parts or '\\' in str(context):
                raise BbsFileActionError('Invalid archive context.')
            destination = unique_bbs_archive_destination(path, archive_dir=archive,
                source_root=source_folder, archive_context=archive_context)
            copy = ArchiveCopy(str(source_folder), str(path), str(destination), identity, digest, '', '')
            journal_path = Path(db_path).parent / '.commsplan-bbs-actions' / (uuid.uuid4().hex + '.json')
            journal = dict(version=1, action='legacy_archive', state='publication_saved', archived=[])
            _archive_copy(copy, journal=journal, journal_path=journal_path)
            journal['state'] = 'complete'
            _write_journal(journal_path, journal)
            return LegacyResult(True, 'archive', str(path), str(destination), 'Archived legacy BBS file')
        except Exception as exc:
            return LegacyResult(False, 'archive', str(path), detail=str(exc))


def _digest(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _identity(path):
    from freqinout.core.bbs_intake import _version
    return _version(Path(path))


def _ordinary(path):
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
        raise BbsFileActionError('Only ordinary files up to 64 MiB can be managed here.')
    return info


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _token(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:24]


@contextmanager
def bbs_endpoint_lock(managed_root, live_root):
    """One cross-process writer per physical serving folder; workers never wait."""
    root, live = Path(managed_root).resolve(), Path(live_root).resolve()
    folder = root / 'runtime' / 'file-action-locks'
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / (_token(live) + '.lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b'\0')
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BbsFileActionError('This BBS folder is being updated. Refresh and try again.') from exc
        yield
    finally:
        os.close(fd)  # Keep the inode: another writer must lock the same file.


def _state(conn, artifact_id, location_id, *, archive_required=True, canonicalize=True):
    meta = dict(conn.execute("SELECT key,value FROM bbs_library_meta WHERE key='station_managed_root'"))
    artifact = conn.execute('SELECT artifact_id,source_path,source_kind FROM bbs_artifacts WHERE artifact_id=?', (artifact_id,)).fetchone()
    aliases = []
    if artifact:
        aliases = conn.execute('SELECT artifact_id,source_path,source_kind FROM bbs_artifacts WHERE source_path=? ORDER BY artifact_id', (artifact[1],)).fetchall()
    ids = [row[0] for row in aliases]
    mappings = []
    for key in ids:
        mappings += conn.execute('''SELECT la.artifact_id,la.location_id,l.name,la.publish_enabled,
            la.disabled_reason,la.expires_utc,la.retention_class FROM bbs_location_artifacts la
            JOIN bbs_locations l ON l.location_id=la.location_id WHERE la.artifact_id=? ORDER BY la.location_id''', (key,)).fetchall()
    location = conn.execute('SELECT location_id,name,source_dir,enabled FROM bbs_locations WHERE location_id=?', (location_id,)).fetchone()
    profiles = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='device_profiles'").fetchone():
        from freqinout.core.multi_radio_store import _resolve_device_profile_links_conn
        old = conn.row_factory
        conn.row_factory = sqlite3.Row
        raw = conn.execute('SELECT * FROM device_profiles ORDER BY id LIMIT 101').fetchall()
        conn.row_factory = old
        if len(raw) > 100:
            raise BbsFileActionError('Too many radio profiles for a bounded file action.')
        profiles = [_resolve_device_profile_links_conn(conn, dict(row)) for row in raw]
    endpoints = {}
    for profile in profiles:
        live = str(profile.get('varac_bbs_dir') or '').strip()
        if not live:
            continue
        from freqinout.core.varac_bbs_vault import _resolve_path
        live_path = _resolve_path(live)
        if live_path is None:
            continue
        key = str(live_path.resolve()) if canonicalize else str(live_path)
        archive = str(profile.get('varac_bbs_archive_dir') or '').strip() if archive_required else ''
        binding = (str(live_path), archive)
        if key in endpoints and endpoints[key] != binding:
            raise BbsFileActionError('Radios sharing a BBS folder have different path/archive bindings. Review their configuration first.')
        endpoints[key] = binding
    return meta, artifact, aliases, mappings, location, endpoints


def prepare_bbs_file_action(db_path, *, action, artifact_id='', location_id='', source_path='', plan_id=None, _conn=None):
    """Prepare under a read snapshot; hashes never hold the settings writer lock."""
    with (closing(connect_sqlite_readonly(db_path, timeout=2)) if _conn is None else nullcontext(_conn)) as conn:
        if _conn is None:
            conn.execute('BEGIN')
        plan = _prepare_bbs_file_action(db_path, action=action, artifact_id=artifact_id,
            location_id=location_id, source_path=source_path, plan_id=plan_id, _conn=conn)
        protected = {str(Path(copy.source).resolve()) for copy in (*plan.copies, *plan.helper_copies, *plan.receipt_copies)}
        if action == 'link':
            protected.add(str(Path(plan.source_path).resolve()))
        plan = replace(plan, protected_sources=tuple(sorted(protected)))
        return replace(plan, catalog_state=_catalog_snapshot(conn, plan))


def _catalog_snapshot(conn, plan):
    """SQL-only semantic fence: unrelated Settings saves do not stale a plan."""
    archive_required = plan.action == 'archive' or any(copy.destination for copy in (*plan.copies, *plan.receipt_copies))
    data = _state(conn, plan.artifact_id, plan.location_id, archive_required=archive_required, canonicalize=False)
    referenced = []
    for path in plan.protected_sources:
        referenced.extend(conn.execute('SELECT artifact_id,source_path,source_kind FROM bbs_artifacts WHERE source_path=? ORDER BY artifact_id', (path,)).fetchall())
    ids = sorted({row[0] for row in (*data[2], *referenced)})
    mappings = []
    for key in ids:
        mappings.extend(conn.execute('''SELECT artifact_id,location_id,publish_enabled,disabled_reason,
            expires_utc,retention_class,live_name,visibility_rule FROM bbs_location_artifacts
            WHERE artifact_id=? ORDER BY location_id''', (key,)).fetchall())
    location = conn.execute('SELECT * FROM bbs_locations WHERE location_id=?', (plan.location_id,)).fetchone() if plan.action == 'link' else None
    return _json((data, referenced, mappings, location))


def _prepare_bbs_file_action(db_path, *, action, artifact_id='', location_id='', source_path='', plan_id=None, _conn=None):
    """Read-only preview. No directory creation, schema assurance or DB writes."""
    from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name
    from freqinout.core.varac_bbs_vault import _manifest_path_for, read_publish_manifest, _resolve_path, _attributed_serving_entry
    plan_id = plan_id or uuid.uuid4().hex
    if len(plan_id) != 32 or any(char not in '0123456789abcdef' for char in plan_id):
        raise BbsFileActionError('Invalid file-action identity.')
    if action not in {'archive', 'link', 'remove_helper', 'recover'}:
        raise BbsFileActionError('Unknown BBS file action.')
    with (closing(connect_sqlite_readonly(db_path, timeout=2)) if _conn is None else nullcontext(_conn)) as conn:
        if _conn is None:
            conn.execute('BEGIN')
        meta, artifact, aliases, mappings, location, endpoints = _state(conn, artifact_id, location_id,
            archive_required=action == 'archive')
        if action == 'recover':
            return _prepare_recovery(conn, meta, artifact, aliases, mappings, endpoints,
                location_id=location_id, plan_id=plan_id)
        source = Path(source_path).expanduser().absolute() if source_path else None
        if action == 'link':
            if source is None or location is None or not location[3]:
                raise BbsFileActionError('Select an ordinary file in an enabled saved location.')
            _ordinary(source)
            folder = _resolve_path(location[2])
            if folder is None or source.parent.resolve() != folder.resolve():
                raise BbsFileActionError('This file is no longer in the selected location folder.')
            if is_fio_bbs_helper_file_name(source.name) or source.name.lower().endswith('.varac_gzip'):
                raise BbsFileActionError('Helpers and native transfer files are managed separately.')
            from freqinout.core.bbs_intake import _unsafe_file
            if _unsafe_file(source.name):
                raise BbsFileActionError('Temporary files cannot be linked to the BBS.')
            for live, _ in endpoints.values():
                if source.resolve().is_relative_to(Path(live).resolve()):
                    raise BbsFileActionError('A live serving copy cannot become a source original.')
            existing = conn.execute('''SELECT a.artifact_id,la.location_id,la.publish_enabled,la.disabled_reason
                FROM bbs_artifacts a LEFT JOIN bbs_location_artifacts la ON a.artifact_id=la.artifact_id
                WHERE a.source_path=? ORDER BY a.artifact_id,la.location_id''', (str(source.resolve()),)).fetchall()
            state = _json((location, existing, _identity(source), _digest(source)))
            return BbsFileActionPlan(action, plan_id, location_id=location_id, source_path=str(source), state=state,
                details=(f'Link {source.name} to {location[1]}.', f'Original stays at {source}.', 'No file is copied or moved.'))
        if artifact is None:
            raise BbsFileActionError('The catalogue file is unavailable. Refresh review.')
        source = _resolve_path(artifact[1])
        if source is None:
            raise BbsFileActionError('The catalogue has no original path. Review it in Publishing.')
        helper = is_fio_bbs_helper_file_name(source.name)
        if action == 'archive' and helper:
            raise BbsFileActionError('Stored helpers use Remove stored helper, not Archive.')
        if action == 'remove_helper' and not helper:
            raise BbsFileActionError('This file is not a stored helper.')
        if source.name.lower().endswith('.varac_gzip'):
            raise BbsFileActionError('Native transfer files are not archived here.')
        root = _resolve_path(meta.get('station_managed_root', ''))
        root = root.resolve() if root is not None else None
        details = [f'Remove publication from: {", ".join(sorted({r[2] for r in mappings})) or "no remaining locations"}.',
                   f'Original stays at {source}.', 'Automatic intake will not add this file again.']
        blocked, copies, receipts, helpers = [], [], [], []
        ids = {r[0] for r in aliases}
        helper_digest = None
        if action == 'remove_helper':
            details.append('Current generated visitor helpers remain available; stored source and history remain in place.')
            try:
                _ordinary(source)
                helper_digest = _digest(source)
            except (OSError, ValueError):
                pass
        if root is None and endpoints:
            blocked.append('Managed-root identity is missing; serving-copy ownership cannot be checked.')
        elif root is not None:
            for canonical, (live_text, archive_text) in sorted(endpoints.items()):
                live = Path(live_text)
                manifest = _manifest_path_for(root, live)
                if not manifest.exists():
                    if live.exists() and any(live.iterdir()):
                        blocked.append(f'No verified serving manifest for {live}. Review its files first.')
                    continue
                if manifest.stat().st_size > 512 * 1024:
                    raise BbsFileActionError('Serving manifest exceeds the review limit.')
                entries = read_publish_manifest(manifest)
                receipts.append((str(manifest), _digest(manifest)))
                archive = None
                if action == 'archive':
                    archive = _resolve_path(archive_text) if archive_text else root / 'archive'
                    if archive is None or archive.is_symlink():
                        raise BbsFileActionError('Archive folder is unavailable or a symbolic link.')
                    archive = archive.resolve()
                    if any(archive.is_relative_to(Path(path).resolve()) for path in endpoints):
                        raise BbsFileActionError('The archive must be outside every live BBS folder.')
                for entry in entries:
                    wanted = {'@artifact/' + key for key in ids}
                    if entry.prior_live_identity and not entry.prior_source_name:
                        candidate = live / entry.live_name
                        if candidate.is_file() and not candidate.is_symlink() and json.loads(_identity(candidate))[:4] == json.loads(entry.prior_live_identity)[:4]:
                            blocked.append(f'{candidate}: unfinished publication has no verified prior source. Review the BBS view first.')
                            continue
                    if entry.source_name not in wanted and entry.prior_source_name not in wanted:
                        continue
                    entry = _attributed_serving_entry(live / entry.live_name, entry)
                    if entry.source_name not in wanted:
                        continue
                    from freqinout.core.bbs_intake import _unsafe_file
                    if entry.live_name.lower().endswith('.varac_gzip') or (_unsafe_file(entry.live_name) and action != 'remove_helper'):
                        continue  # Transfer/helper/staging aliases never enter Archive.
                    path = live / entry.live_name
                    if not path.exists() and not path.is_symlink():
                        continue
                    _ordinary(path)
                    identity = _identity(path)
                    digest = _digest(path)
                    recovered = (entry.live_identity and entry.sha256 == digest and
                                 json.loads(identity)[:4] == json.loads(entry.live_identity)[:4])
                    if not entry.live_identity or (identity != entry.live_identity and not recovered):
                        blocked.append(f'{path}: serving file changed or publication is unfinished. Refresh the BBS view first.')
                        continue
                    # Never move any catalogue original, even if it was placed
                    # inside the configured live folder or hard-linked there.
                    if path.resolve() == source.resolve() or (source.exists() and os.path.samefile(path, source)):
                        blocked.append(f'{path}: this is an original, not a separate serving copy.')
                        continue
                    if conn.execute('SELECT 1 FROM bbs_artifacts WHERE source_path=? LIMIT 1', (str(path.resolve()),)).fetchone():
                        blocked.append(f'{path}: another catalogue record uses it as an original.')
                        continue
                    if entry.sha256 and digest != entry.sha256:
                        blocked.append(f'{path}: serving bytes no longer match the recorded copy.')
                        continue
                    if action == 'remove_helper':
                        if helper_digest != digest:
                            blocked.append(f'{path}: a matching stored original is required before retiring its helper copy.')
                        else:
                            helpers.append(ArchiveCopy(canonical, str(path), '', identity, digest, str(manifest), _digest(manifest), entry.source_name[10:]))
                        continue
                    destination = archive / 'served' / _token(canonical) / plan_id / path.name
                    if destination.exists() or destination.is_symlink():
                        blocked.append(f'Archive destination already exists: {destination}. Refresh the preview.')
                    copies.append(ArchiveCopy(canonical, str(path), str(destination), identity, digest, str(manifest), _digest(manifest), entry.source_name[10:]))
            details.extend(f'Archive serving copy: {copy.source}\nTo: {copy.destination}' for copy in copies)
            details.extend(f'Remove redundant stored-helper serving copy: {copy.source}\nMatching original remains at {source}.' for copy in helpers)
        if not copies:
            details.append('No verified serving copy needs moving. The original will not be copied merely to archive it.')
        source_identity = _identity(source) if source.exists() and not source.is_symlink() else str(source.is_symlink())
        state = _json((meta, artifact, aliases, mappings, sorted(endpoints.items()), receipts, source_identity))
        return BbsFileActionPlan(action, plan_id, artifact_id, location_id, str(source), str(root or ''), state,
                                 tuple(copies), tuple(details), tuple(blocked), tuple(sorted(endpoints)) if root else (), tuple(helpers))


def _write_journal(path, value):
    if any(parent.is_symlink() for parent in path.parents):
        raise BbsFileActionError('File-action journal path contains a symbolic link.')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_directory(path.parent)


def _sync_directory(path):
    """Order directory entries on supported POSIX storage; not a power-loss claim."""
    if os.name == 'nt':
        return False  # Python has no portable Windows directory-flush handle.
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno in {errno.EINVAL, errno.ENOTSUP, errno.EBADF}:
                return False
            raise
    finally:
        os.close(fd)
    return True


def _archive_copy(copy, *, journal, journal_path, allow_existing=False):
    """Claim a proven copy, archive without clobbering, restore on failure."""
    source, destination = Path(copy.source), Path(copy.destination)
    _ordinary(source)
    if _identity(source) != copy.identity or _digest(source) != copy.sha256:
        raise BbsFileActionError(f'Serving copy changed: {source}. Refresh the preview.')
    if any(parent.is_symlink() for parent in destination.parents):
        raise BbsFileActionError('Archive path contains a symbolic link.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    prior_claim = journal.get('claim')
    claim_dir = Path(copy.live_root) / ('.fio-vault-archive-' + uuid.uuid4().hex)
    claim_dir.mkdir(mode=0o700)
    _sync_directory(claim_dir.parent)
    claim = claim_dir / source.name
    journal['claim'] = {'source': str(source), 'claim': str(claim), 'destination': str(destination),
                        'sha256': copy.sha256, 'identity': copy.identity, 'kind': 'archive',
                        'manifest_path': copy.manifest_path, 'manifest_digest': copy.manifest_digest,
                        'artifact_id': copy.artifact_id}
    journal['claim']['live_source'] = (prior_claim or {}).get('live_source', str(source))
    _write_journal(journal_path, journal)  # Recoverable intent before renaming.
    temporary = destination.with_name(destination.name + '.partial-' + uuid.uuid4().hex)
    try:
        os.rename(source, claim)
        _sync_directory(claim_dir)
        _sync_directory(source.parent)
        # Rename changes ctime; inode/device/size/mtime plus bytes must agree.
        if json.loads(_identity(claim))[:4] != json.loads(copy.identity)[:4] or _digest(claim) != copy.sha256:
            raise BbsFileActionError('A replacement arrived while archiving; its bytes were retained.')
        existing = allow_existing and destination.exists()
        if existing:
            _ordinary(destination)
            if _digest(destination) != copy.sha256:
                raise BbsFileActionError('Existing archive bytes differ. Retained copy was not removed.')
        else:
            with claim.open('rb') as incoming, temporary.open('xb') as outgoing:
                while block := incoming.read(1024 * 1024):
                    outgoing.write(block)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            info = claim.stat()
            os.chmod(temporary, stat.S_IMODE(info.st_mode))
            os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
            if _digest(temporary) != copy.sha256 or _digest(claim) != copy.sha256:
                raise BbsFileActionError('Serving bytes changed while archiving; the file was retained.')
            os.link(temporary, destination)  # Exclusive final name, no overwrite.
        _sync_directory(destination.parent)  # Archive name precedes copy retirement.
        _ordinary(destination)
        if _digest(destination) != copy.sha256:
            raise BbsFileActionError('Archive bytes changed before retirement; the serving copy was retained.')
        claim.unlink()
        _sync_directory(claim_dir)
        if str(destination) not in journal['archived']:
            journal['archived'].append(str(destination))
        journal.pop('claim', None)
        _write_journal(journal_path, journal)
    except BaseException:
        completed_archive = False
        try:
            completed_archive = (destination.is_file() and not destination.is_symlink()
                and _digest(destination) == copy.sha256 and claim.exists()
                and json.loads(_identity(claim))[:4] == json.loads(copy.identity)[:4]
                and _digest(claim) == copy.sha256)
        except (OSError, ValueError):
            pass
        if claim.exists() and not completed_archive:
            try:
                os.link(claim, source, follow_symlinks=False)  # No clobber or symlink target traversal.
                _sync_directory(source.parent)
                claim.unlink()
                _sync_directory(claim_dir)
                if prior_claim:
                    journal['claim'] = prior_claim
                else:
                    journal.pop('claim', None)
            except OSError:
                pass  # Retain claim and durable path for explicit recovery.
        _write_journal(journal_path, journal)
        raise
    finally:
        temporary.unlink(missing_ok=True)
        try:
            claim_dir.rmdir()
        except OSError:
            pass
        if source.parent.name.startswith('.fio-vault-archive-'):
            try:
                source.parent.rmdir()
            except OSError:
                pass


def apply_bbs_file_action(db_path, plan, *, cancel_event=None):
    from freqinout.core import varac_bbs_library_store as library
    if plan.blocked:
        raise BbsFileActionError(' '.join(plan.blocked))
    if cancel_event is not None and cancel_event.is_set():
        raise BbsFileActionError('Action cancelled. Files are unchanged.')
    with ExitStack() as stack:
        for live in plan.lock_roots:
            stack.enter_context(bbs_endpoint_lock(plan.managed_root, live))
        fresh = prepare_bbs_file_action(db_path, action=plan.action, artifact_id=plan.artifact_id,
            location_id=plan.location_id, source_path=plan.source_path, plan_id=plan.plan_id)
        if fresh != plan:
            raise BbsFileActionError('The file, catalogue or configuration changed. Refresh and preview again.')
        if cancel_event is not None and cancel_event.is_set():
            raise BbsFileActionError('Action cancelled. Files are unchanged.')
        journal = {'version': 1, 'action': plan.action, 'artifact_id': plan.artifact_id, 'state': 'prepared', 'archived': []}
        journal_path = (Path(plan.source_path) if plan.action == 'recover' else
            Path(plan.managed_root) / 'runtime' / 'file-actions' / 'pending' / (plan.plan_id + '.json') if plan.managed_root else None)
        if plan.action == 'recover':
            journal = json.loads(journal_path.read_text(encoding='utf-8'))
        if journal_path is not None:
            _write_journal(journal_path, journal)
        with closing(connect_sqlite(db_path)) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if _catalog_snapshot(conn, plan) != plan.catalog_state:
                    raise BbsFileActionError('The catalogue or configuration changed during preparation. Refresh and preview again.')
                if cancel_event is not None and cancel_event.is_set():
                    raise BbsFileActionError('Action cancelled. Files are unchanged.')
                if plan.action == 'link':
                    # Bind this approval to the reviewed original, not whatever a
                    # mutable pathname might resolve to during the upsert. Hashing
                    # happened outside this short writer reservation; the publisher
                    # also checks this version and digest before serving bytes.
                    reviewed_version, reviewed_hash = json.loads(plan.state)[-2:]
                    def check_link_identity():
                        source = Path(plan.source_path)
                        _ordinary(source)
                        if (str(source.resolve()) not in plan.protected_sources
                                or _identity(source) != reviewed_version):
                            raise BbsFileActionError('The original changed during linking. Refresh and preview again.')
                    check_link_identity()
                    previous = conn.execute('SELECT metadata_json FROM bbs_artifacts WHERE source_path=? ORDER BY artifact_id LIMIT 1',
                        (plan.protected_sources[0],)).fetchone()
                    metadata = json.loads(previous[0] or '{}') if previous else {}
                    metadata['approved_source_version'] = reviewed_version
                    artifact = library.upsert_bbs_artifact_path(conn, source_path=plan.source_path, metadata=metadata)
                    check_link_identity()
                    stored = conn.execute('SELECT source_path FROM bbs_artifacts WHERE artifact_id=?', (artifact,)).fetchone()
                    if not stored or stored[0] not in plan.protected_sources:
                        raise BbsFileActionError('The original path changed during linking. Refresh and preview again.')
                    conn.execute('UPDATE bbs_artifacts SET content_hash=? WHERE artifact_id=?', (reviewed_hash, artifact))
                    library.set_bbs_location_artifact(conn, location_id=plan.location_id, artifact_id=artifact)
                elif plan.action != 'recover':
                    for artifact, *_ in conn.execute('SELECT artifact_id FROM bbs_artifacts WHERE source_path=?', (plan.source_path,)).fetchall():
                        library.remove_bbs_artifact_from_all_locations(conn, artifact_id=artifact)
                conn.commit()
            except BaseException:
                conn.rollback()
                if journal_path is not None and plan.action != 'recover':
                    try:
                        journal['state'] = 'not_applied'
                        _write_journal(journal_path, journal)
                        _complete_journal(journal_path)
                    except Exception:
                        pass  # No publication or source changed; retain the record.
                raise
        journal['state'] = 'publication_saved'
        if journal_path is not None:
            try:
                _write_journal(journal_path, journal)
            except Exception as exc:
                return BbsFileActionResult(True, 0, 'BBS publication removed. Serving copies were retained because the archive journal could not be updated.', (str(exc),))
        errors, archived = [], 0
        for copy in plan.copies:
            try:
                _archive_copy(copy, journal=journal, journal_path=journal_path, allow_existing=plan.action == 'recover')
                archived += 1
                _retire_copy_receipts(copy, plan.managed_root)
            except Exception as exc:
                errors.append(str(exc))
                if journal.get('claim'):
                    errors.append(f'A retained serving copy needs recovery. Its paths are recorded in {journal_path}.')
                    break  # Never overwrite the only durable recovery pointer.
        retired_helpers = 0
        if not journal.get('claim') or (plan.action == 'recover' and plan.helper_copies):
            for copy in plan.helper_copies:
                try:
                    original = journal.get('claim', {}).get('original') if plan.action == 'recover' else plan.source_path
                    _retire_helper_copy(copy, original=original, journal=journal, journal_path=journal_path)
                    retired_helpers += 1
                    _retire_copy_receipts(copy, plan.managed_root)
                except Exception as exc:
                    errors.append(str(exc))
                    if journal.get('claim'):
                        break
        for copy in plan.receipt_copies:
            try:
                _retire_copy_receipts(copy, plan.managed_root)
            except Exception as exc:
                errors.append(str(exc))
        if plan.action == 'recover' and not plan.copies and not plan.helper_copies and not errors:
            finished_claim = journal.pop('claim', {})
            destination = finished_claim.get('destination')
            if destination and destination not in journal['archived']:
                journal['archived'].append(destination)
        journal['state'] = 'needs_review' if errors else 'complete'
        journal['errors'] = errors
        if journal_path is not None:
            try:
                _write_journal(journal_path, journal)
                if journal['state'] == 'complete':
                    _complete_journal(journal_path)
            except Exception as exc:
                errors.append(str(exc))
        archived = len(journal['archived'])
        detail = ('File linked to the selected location. Original remains in place.' if plan.action == 'link' else
                  'Interrupted file action completed. Original and any new live arrival remain in place.' if plan.action == 'recover' else
                  f'Stored helper publication removed; {retired_helpers} redundant serving copies retired. Original and current generated helpers remain in place.' if plan.action == 'remove_helper' else
                  f'BBS publication removed; {archived} serving copies archived. Original and history remain in place.')
        if errors:
            detail += ' Some copies may remain visible in the live VarAC folder; refresh review and resolve the reported findings.'
        return BbsFileActionResult(True, archived, detail, tuple(errors))


def _prepare_recovery(conn, meta, artifact, aliases, mappings, endpoints, *, location_id, plan_id):
    """Only a durable, manifest-bound private claim can be recovered here."""
    root = Path(str(meta.get('station_managed_root') or '')).expanduser()
    if not str(meta.get('station_managed_root') or '').strip() or artifact is None:
        raise BbsFileActionError('Recovery needs the original managed catalogue binding.')
    if len(location_id) != 32 or any(c not in '0123456789abcdef' for c in location_id):
        raise BbsFileActionError('Invalid recovery identity.')
    root = root.resolve()
    path = root / 'runtime' / 'file-actions' / 'pending' / (location_id + '.json')
    if any(parent.is_symlink() for parent in path.parents):
        raise BbsFileActionError('Recovery record folder was replaced by a symbolic link.')
    _ordinary(path)
    if path.stat().st_size > 256 * 1024:
        raise BbsFileActionError('Recovery record exceeds the bounded review size.')
    raw = path.read_text(encoding='utf-8')
    journal = json.loads(raw)
    if journal.get('version') != 1 or journal.get('action') not in {'archive', 'remove_helper', 'retention'}:
        raise BbsFileActionError('Recovery record is not a managed file action.')
    if journal.get('state') not in {'publication_saved', 'needs_review'}:
        raise BbsFileActionError('Recovery record is not an interrupted committed action.')
    claim = journal.get('claim')
    if not isinstance(claim, dict) or journal.get('artifact_id') != artifact[0]:
        raise BbsFileActionError('Recovery record no longer matches this original.')
    if claim.get('kind') == 'archive':
        meta, artifact, aliases, mappings, _, endpoints = _state(conn, artifact[0], '', archive_required=True)
    for alias, *_ in aliases:
        if conn.execute('''SELECT 1 FROM bbs_location_artifacts WHERE artifact_id=? AND publish_enabled=1
            AND (expires_utc IS NULL OR expires_utc='' OR julianday(expires_utc)>julianday('now')) LIMIT 1''', (alias,)).fetchone():
            raise BbsFileActionError('The original was republished. Review the new publication before recovery.')
    source, live = Path(claim['claim']), Path(claim.get('live_source', claim['source']))
    bound_artifact = str(claim.get('artifact_id') or artifact[0])
    if bound_artifact not in {row[0] for row in aliases}:
        raise BbsFileActionError('Recovery copy belongs to another catalogue original.')
    canonical = str(live.parent.resolve())
    if canonical not in endpoints or source.parent.parent.resolve() != live.parent.resolve():
        raise BbsFileActionError('Retained copy is outside its configured serving folder.')
    folder_name = source.parent.name
    suffix = folder_name.removeprefix('.fio-vault-archive-')
    if (not folder_name.startswith('.fio-vault-archive-') or len(suffix) != 32
            or any(c not in '0123456789abcdef' for c in suffix) or source.name != live.name):
        raise BbsFileActionError('Retained copy is not in an owned recovery folder.')
    if source.parent.is_symlink():
        raise BbsFileActionError('Recovery folder was replaced by a symbolic link.')
    present = source.exists() or source.is_symlink()
    if present:
        _ordinary(source)
        identity, digest = _identity(source), _digest(source)
        if json.loads(identity)[:4] != json.loads(claim['identity'])[:4] or digest != claim['sha256']:
            raise BbsFileActionError('Retained recovery bytes changed. No file will be removed.')
    else:
        identity, digest = 'absent', str(claim['sha256'])
    original = Path(artifact[1])
    if source.resolve() == original.resolve() or (present and original.exists() and os.path.samefile(source, original)):
        raise BbsFileActionError('A source original cannot be recovered as a serving copy.')
    if conn.execute('SELECT 1 FROM bbs_artifacts WHERE source_path=? LIMIT 1', (str(source.resolve()),)).fetchone():
        raise BbsFileActionError('Another catalogue record owns this retained file as an original.')
    from freqinout.core.varac_bbs_vault import _manifest_path_for, read_publish_manifest, _resolve_path
    manifest = _manifest_path_for(root, endpoints[canonical][0])
    entries = read_publish_manifest(manifest)
    manifest_digest = _digest(manifest) if manifest.exists() else str(claim.get('manifest_digest', ''))
    recorded_binding = (claim.get('manifest_path') == str(manifest) and
                        len(str(claim.get('manifest_digest', ''))) == 64 and
                        all(c in '0123456789abcdef' for c in str(claim.get('manifest_digest', ''))))
    if not recorded_binding and not any(entry.source_name == '@artifact/' + artifact[0] and entry.live_name == live.name
               and entry.live_identity and json.loads(entry.live_identity)[:4] == json.loads(claim['identity'])[:4]
               and entry.sha256 == digest for entry in entries):
        raise BbsFileActionError('Recovery manifest no longer proves the retained copy.')
    # Intent is durable before rename. A crash in that small window leaves the
    # old copy at its ordinary live path; resume only its exact inode and bytes.
    if not present and live.exists() and not live.is_symlink():
        current = next((entry for entry in entries if entry.live_name == live.name), None)
        same_binding = current is None or current.source_name == '@artifact/' + artifact[0]
        if (same_binding and json.loads(_identity(live))[:4] == json.loads(claim['identity'])[:4]
                and _digest(live) == digest):
            if conn.execute('SELECT 1 FROM bbs_artifacts WHERE source_path=? LIMIT 1', (str(live.resolve()),)).fetchone():
                raise BbsFileActionError('The old live path is now a catalogue original; recovery was paused.')
            source, present = live, True
            identity = _identity(source)
    archive_text = endpoints[canonical][1]
    helpers, copies, receipts = [], [], []
    if claim.get('kind') == 'helper_retirement':
        if Path(claim.get('original', '')).resolve() != original.resolve() or not original.is_file() or original.is_symlink() or _digest(original) != digest:
            raise BbsFileActionError('The matching stored helper original is unavailable.')
        if present:
            helpers.append(ArchiveCopy(canonical, str(source), '', identity, digest, str(manifest), manifest_digest, bound_artifact))
        else:
            receipts.append(ArchiveCopy(canonical, str(live), '', claim['identity'], digest, str(manifest), manifest_digest, bound_artifact))
        details = ('Finish removing the redundant stored-helper serving copy.', f'Original remains at {original}.', f'Retained copy: {source}.')
    else:
        archive_root = (_resolve_path(archive_text) if archive_text else root / 'archive').resolve()
        if any(archive_root.is_relative_to(Path(p).resolve()) for p in endpoints):
            raise BbsFileActionError('Recovery archive must be outside live serving folders.')
        destination = Path(claim['destination'])
        expected = archive_root / 'served' / _token(canonical) / location_id / live.name
        if destination != expected or '..' in destination.parts or any(p.is_symlink() for p in destination.parents):
            raise BbsFileActionError('Recovery archive destination no longer matches the configured archive.')
        destination_exists = destination.exists() or destination.is_symlink()
        if destination_exists and (destination.is_symlink() or _digest(destination) != digest):
            raise BbsFileActionError('Existing archive has different bytes. Retained copy is preserved.')
        if not present and not destination_exists:
            raise BbsFileActionError('Neither retained copy nor verified archive is present. No recovery was inferred.')
        if present:
            copies.append(ArchiveCopy(canonical, str(source), str(destination), identity, digest, str(manifest), manifest_digest, bound_artifact))
        else:
            receipts.append(ArchiveCopy(canonical, str(live), str(destination), claim['identity'], digest, str(manifest), manifest_digest, bound_artifact))
        details = ('Finish the interrupted archive without changing publication.', f'Original remains at {original}.',
                   f'Retained serving copy: {source}\nArchive: {destination}', 'Any new file at the old live filename remains untouched.')
    state = _json((raw, artifact, aliases, mappings, sorted(endpoints.items()), identity, digest,
                   _digest(manifest) if manifest.exists() else 'absent'))
    return BbsFileActionPlan('recover', plan_id, artifact[0], location_id, str(path), str(root), state,
        tuple(copies), details, (), (canonical,), tuple(helpers), tuple(receipts))


def _retire_helper_copy(copy, *, original, journal, journal_path):
    source, original = Path(copy.source), Path(original)
    _ordinary(source)
    _ordinary(original)
    if (_identity(source) != copy.identity or _digest(source) != copy.sha256
            or _digest(original) != copy.sha256 or os.path.samefile(source, original)):
        raise BbsFileActionError('Stored helper changed; its serving copy was retained.')
    prior_claim = journal.get('claim')
    claim_dir = Path(copy.live_root) / ('.fio-vault-archive-' + uuid.uuid4().hex)
    claim_dir.mkdir(mode=0o700)
    _sync_directory(claim_dir.parent)
    claim = claim_dir / source.name
    journal['claim'] = dict(source=str(source), claim=str(claim), original=str(original),
                            sha256=copy.sha256, identity=copy.identity, kind='helper_retirement',
                            manifest_path=copy.manifest_path, manifest_digest=copy.manifest_digest,
                            artifact_id=copy.artifact_id,
                            live_source=(prior_claim or {}).get('live_source', str(source)))
    _write_journal(journal_path, journal)
    try:
        os.rename(source, claim)
        _sync_directory(claim_dir)
        _sync_directory(source.parent)
        if (json.loads(_identity(claim))[:4] != json.loads(copy.identity)[:4]
                or _digest(claim) != copy.sha256 or _digest(original) != copy.sha256):
            raise BbsFileActionError('Stored helper changed during retirement; bytes were retained.')
        claim.unlink()  # Only a redundant copy with a verified original.
        _sync_directory(claim_dir)
        journal.setdefault('retired_helpers', []).append(str(source))
        journal.pop('claim', None)
        _write_journal(journal_path, journal)
    except BaseException:
        if claim.exists():
            try:
                os.link(claim, source, follow_symlinks=False)
                _sync_directory(source.parent)
                claim.unlink()
                _sync_directory(claim_dir)
                if prior_claim:
                    journal['claim'] = prior_claim
                else:
                    journal.pop('claim', None)
            except OSError:
                pass
        _write_journal(journal_path, journal)
        raise
    finally:
        try:
            claim_dir.rmdir()
        except OSError:
            pass
        if source.parent.name.startswith('.fio-vault-archive-'):
            try:
                source.parent.rmdir()
            except OSError:
                pass


def _complete_journal(path):
    if path.parent.name != 'pending':
        return
    destination = path.parent.parent / 'history' / path.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.link(path, destination)
    _sync_directory(destination.parent)
    path.unlink()
    _sync_directory(path.parent)


def _retire_copy_receipts(copy, managed_root):
    """Remove only the old exact artifact/inode receipt, never a new arrival."""
    if not copy.artifact_id:
        return
    from freqinout.core.varac_bbs_vault import read_publish_manifest, _persist_serving_manifest, _manifest_path_for
    for path in {Path(copy.manifest_path), _manifest_path_for(managed_root)}:
        if not path.exists():
            continue
        entries = read_publish_manifest(path)
        retained = []
        for entry in entries:
            matching_name = entry.live_name == Path(copy.source).name
            current_match = (matching_name and entry.source_name == '@artifact/' + copy.artifact_id
                and entry.live_identity and json.loads(entry.live_identity)[:4] == json.loads(copy.identity)[:4]
                and (entry.sha256 == copy.sha256 or (not entry.sha256 and entry.live_identity == copy.identity)))
            prior_match = (matching_name and entry.prior_source_name == '@artifact/' + copy.artifact_id
                and entry.prior_live_identity and json.loads(entry.prior_live_identity)[:4] == json.loads(copy.identity)[:4]
                and entry.prior_sha256 == copy.sha256)
            if current_match:
                continue
            if prior_match:
                live = Path(copy.live_root) / entry.live_name
                successor_present = (live.is_file() and not live.is_symlink() and entry.live_identity
                    and json.loads(_identity(live))[:4] == json.loads(entry.live_identity)[:4]
                    and entry.sha256 and _digest(live) == entry.sha256)
                if not successor_present:
                    continue  # The consumed old copy was the only live file.
                from dataclasses import replace
                entry = replace(entry, prior_live_identity='', prior_source_name='', prior_sha256='',
                                prior_source_path='', prior_source_version='')
            retained.append(entry)
        if retained != entries:
            _persist_serving_manifest(path, retained)
            _sync_directory(path.parent)


def archive_retired_bbs_copy(db_path, *, entry, live_root, managed_root):
    """Publisher-held endpoint lock; archive inactive content, not view switches."""
    from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name
    from freqinout.core.varac_bbs_vault import _manifest_path_for, _resolve_path
    if not db_path or not entry.source_name.startswith('@artifact/') or is_fio_bbs_helper_file_name(entry.live_name):
        return False
    artifact_id = entry.source_name[len('@artifact/'):]
    live = Path(live_root)
    path = live / entry.live_name
    with closing(connect_sqlite_readonly(db_path, timeout=2)) as conn:
        conn.execute('BEGIN')
        meta, artifact, aliases, _, _, endpoints = _state(conn, artifact_id, '')
        if artifact is None:
            raise BbsFileActionError('Retired copy has no catalogue original; review its ownership first.')
        for alias, *_ in aliases:
            if conn.execute('''SELECT 1 FROM bbs_location_artifacts WHERE artifact_id=? AND publish_enabled=1
                AND (expires_utc IS NULL OR expires_utc='' OR julianday(expires_utc)>julianday('now')) LIMIT 1''', (alias,)).fetchone():
                return False  # A different visitor view still needs this content.
        source = _resolve_path(artifact[1])
        if source is None or path.resolve() == source.resolve() or (source.exists() and os.path.samefile(path, source)):
            raise BbsFileActionError('A catalogue original cannot be retired as a serving copy.')
        if conn.execute('SELECT 1 FROM bbs_artifacts WHERE source_path=? LIMIT 1', (str(path.resolve()),)).fetchone():
            raise BbsFileActionError('Serving path is also a catalogue original; archive was paused.')
        root = _resolve_path(meta.get('station_managed_root', '')) or Path(managed_root)
        if root.resolve() != Path(managed_root).resolve():
            raise BbsFileActionError('Retired serving copy has a different managed-root binding.')
        endpoint = endpoints.get(str(live.resolve()))
        if endpoint is None and endpoints:
            raise BbsFileActionError('Retired serving endpoint is no longer configured.')
        archive = _resolve_path(endpoint[1]) if endpoint and endpoint[1] else root / 'archive'
        if archive is None or archive.is_symlink() or any(archive.resolve().is_relative_to(Path(p).resolve()) for p in endpoints):
            raise BbsFileActionError('The archive must be outside the live BBS folders.')
        _ordinary(path)
        identity, digest = _identity(path), _digest(path)
        if not entry.live_identity or json.loads(identity)[:4] != json.loads(entry.live_identity)[:4] or not entry.sha256 or digest != entry.sha256:
            raise BbsFileActionError('Retired serving copy changed; no archive move was made.')
    plan_id = uuid.uuid4().hex
    manifest = _manifest_path_for(root, live)
    copy = ArchiveCopy(str(live.resolve()), str(path), str(archive.resolve() / 'served' / _token(live.resolve()) / plan_id / path.name),
                       identity, digest, str(manifest), _digest(manifest), artifact_id)
    journal = {'version': 1, 'action': 'retention', 'artifact_id': artifact_id, 'state': 'publication_saved', 'archived': []}
    journal_path = root / 'runtime' / 'file-actions' / 'pending' / (plan_id + '.json')
    _archive_copy(copy, journal=journal, journal_path=journal_path)
    journal['state'] = 'complete'
    _write_journal(journal_path, journal)
    _complete_journal(journal_path)
    return True
