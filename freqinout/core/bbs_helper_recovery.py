"""Bounded recovery of a previously validated generated instruction projection.

No source scanning, cursor consumption, report mutation, or inferred session end.
A changed input or expired guard returns control to the ordinary vault worker.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

MAX_PROJECTION_BYTES = 2 * 1024 * 1024
MAX_HELPERS = 200
MAX_GUARD_SECONDS = 30


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)


def _read(path):
    if path.is_symlink() or path.stat().st_size > MAX_PROJECTION_BYTES:
        raise ValueError('Unverified helper projection')
    return path.read_text(encoding='utf-8')


def _write(path, value):
    text = _json(value)
    if path.exists() and _read(path) == text:
        return
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record_helper_projection(manifest_path, virtual_files):
    """Desired text is not an ownership receipt and cannot authorize overwrite."""
    files = [dict(name=entry.name, content=entry.content) for entry in virtual_files]
    if len(files) > MAX_HELPERS or len(_json(files).encode()) > MAX_PROJECTION_BYTES:
        files = []  # Full worker remains responsible for an oversized view.
    _write(Path(manifest_path).with_suffix('.projection.json'), files)


def _context(settings):
    from freqinout.core import varac_bbs_vault as vault
    state = vault.load_vault_runtime_state(settings.get('varac_bbs_vault_runtime_state_v1', {}))
    live = vault._resolve_path(settings.get('varac_bbs_dir'))
    if live is None or state.last_error or not state.last_publish_manifest_path:
        return None
    root = vault.compute_default_managed_root(live)
    catalog = vault._explicit_catalog_db_path(settings)
    if catalog:
        _, metadata = vault._station_catalog_vault_configuration(catalog, [], read_only=True)
        root = str(metadata.get('station_managed_root') or root)
    manifest = vault._manifest_path_for(root, live)
    if Path(state.last_publish_manifest_path).resolve() != manifest.resolve():
        return None
    signature = vault.build_varac_bbs_vault_activity_signature(settings, read_only=True)
    # The live directory is the only input allowed to change during recovery.
    live_info = live.stat()
    evidence = _evidence(signature, live_info)
    stable = [evidence, vault.vault_runtime_state_to_data(state)]
    for path in (str(catalog or ''), str(catalog or '') + '-wal'):
        if path and path != '-wal':
            try:
                info = Path(path).stat()
                stable.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
            except OSError:
                stable.append((path, None))
    projection = _read(manifest.with_suffix('.projection.json'))
    digest = hashlib.sha256(_json(stable).encode() + projection.encode()).hexdigest()
    return state, live, Path(root), manifest, projection, evidence, digest


def _evidence(signature, live_info):
    return hashlib.sha256(_json([signature[0], tuple(signature[1][1:]),
                                (live_info.st_dev, live_info.st_ino)]).encode()).hexdigest()


def capture_guard_evidence(settings):
    try:
        from freqinout.core import varac_bbs_vault as vault
        live = vault._resolve_path(settings.get('varac_bbs_dir'))
        if live is None:
            return None
        return _evidence(vault.build_varac_bbs_vault_activity_signature(settings, read_only=True), live.stat())
    except Exception:
        return None


def record_recovery_guard(settings, *, expected_evidence=None):
    try:
        context = _context(settings)
        if context is None:
            return
        state, live, root, manifest, projection, evidence, digest = context
        if expected_evidence is None or expected_evidence != evidence:
            return
        deadline = time.time() + MAX_GUARD_SECONDS
        # Timed publication eligibility must never be prolonged by a helper pass.
        from freqinout.core import varac_bbs_vault as vault
        catalog = vault._explicit_catalog_db_path(settings)
        if catalog:
            from freqinout.core.sqlite_utils import connect_sqlite_readonly
            with connect_sqlite_readonly(catalog) as conn:
                row = conn.execute("SELECT MIN(expires_utc) FROM bbs_location_artifacts WHERE publish_enabled=1 AND retention_class<>'keep' AND expires_utc IS NOT NULL AND expires_utc<>''").fetchone()
            if row and row[0]:
                from freqinout.core.varac_bbs_library_store import _parse_utc
                expiry = _parse_utc(row[0])
                if expiry is not None:
                    deadline = min(deadline, expiry.timestamp())
        _write(manifest.with_suffix('.guard.json'), dict(digest=digest, deadline=deadline))
    except Exception:
        return  # A guard is an optimization, never a serving prerequisite.


def repair_current_helpers(settings):
    from freqinout.core import varac_bbs_vault as vault
    try:
        if not settings or not settings.get('varac_bbs_vault_enabled', False):
            return None
        context = _context(settings)
        if context is None:
            return None
        state, live, root, manifest, projection, evidence, digest = context
        guard = json.loads(_read(manifest.with_suffix('.guard.json')))
        if guard.get('digest') != digest or time.time() >= float(guard.get('deadline', 0)):
            return None
        files = json.loads(projection)
        if not files or len(files) > MAX_HELPERS:
            return None
        expected = vault.read_publish_manifest(manifest.with_suffix('.expected.json'))
        expected = {entry.live_name: entry for entry in expected if entry.source_name.startswith('@virtual/')}
        if set(expected) != {item['name'] for item in files}:
            return None
        from freqinout.core.bbs_file_management import bbs_endpoint_lock
        from freqinout.core.bbs_intake import _version
        changed = False
        with bbs_endpoint_lock(root, live):
            # Recheck after lock admission, without advancing logs or DB cursors.
            current = _context(settings)
            if current is None or current[-1] != digest or time.time() >= float(guard.get('deadline', 0)):
                return None
            previous = vault.read_publish_manifest(manifest)
            receipts = {entry.live_name: entry for entry in previous}
            names = None
            for item in files:
                name, content = item['name'], item['content']
                if not vault._safe_live_name(name) or not isinstance(content, str):
                    return None
                entry = expected[name]
                if entry.source_name != '@virtual/' + name:
                    return None
                target = live / name
                receipt = receipts.get(name)
                if receipt and vault._owned_live_file(target, receipt):
                    continue
                if target.exists() or target.is_symlink():
                    continue  # Never overwrite native, changed, or aliased data.
                if names is None:
                    names = set()
                    for index, child in enumerate(live.iterdir()):
                        if index >= 10000:
                            return None
                        names.add(child.name.casefold())
                folded = name.casefold()
                sidecars = {folded + suffix for suffix in ('.varac_gzip', '.part', '.partial', '.tmp')}
                if folded in names or sidecars.intersection(names):
                    continue
                encoded = content.encode('utf-8')
                sha = hashlib.sha256(encoded).hexdigest()
                if entry.sha256 and entry.sha256 != sha:
                    return None
                temporary = live / ('.fio-vault-' + uuid.uuid4().hex + '.tmp')
                try:
                    temporary.write_bytes(encoded)
                    intended = replace(entry, sha256=sha, live_identity=_version(temporary))
                    # Retain every report receipt and record crash-safe ownership
                    # before atomic no-clobber creation of this exact helper.
                    receipts[name] = intended
                    vault._persist_serving_manifest(manifest, list(receipts.values()))
                    try:
                        os.link(temporary, target)
                    except FileExistsError:
                        continue
                    receipts[name] = replace(intended, live_identity=_version(target))
                    names.add(name.casefold())
                    changed = True
                finally:
                    temporary.unlink(missing_ok=True)
            if changed:
                vault._persist_serving_manifest(manifest, list(receipts.values()))
        return vault.VaracBbsVaultRunResult(
            enabled=True, scanned_events=0, processed_events=0, published=changed,
            active_location_id=state.current_location_id, current_session_callsign=state.current_session_callsign,
            summary=str(settings.get('varac_bbs_vault_last_summary', '') or ''),
            state_changed=False, publish_changed=changed, active_session=bool(state.current_session_callsign))
    except Exception:
        return None
