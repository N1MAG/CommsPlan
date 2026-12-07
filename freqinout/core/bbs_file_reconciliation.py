"""Bounded, worker-only, read-only comparison of BBS catalogue and physical files."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import sqlite3
from itertools import islice
from pathlib import Path

from freqinout.core.sqlite_utils import connect_sqlite_readonly
from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name


@dataclass(frozen=True)
class BbsFileReviewRow:
    location: str
    name: str
    status: str
    detail: str
    path: str
    artifact_id: str = ''
    location_id: str = ''
    action: str = ''


@dataclass(frozen=True)
class BbsFileReview:
    rows: tuple[BbsFileReviewRow, ...] = ()
    capped: bool = False
    cancelled: bool = False
    error: str = ''


def review_bbs_files(db_path, *, limit=2000, cancel_event=None, scope='', focus_path=''):
    """Inspect all, one ``location:id``, or one ``radio:id``; never infer delivery."""
    limit = max(1, min(int(limit), 10000))
    rows, capped, scan_budget = [], False, limit

    def cancelled():
        return bool(cancel_event is not None and cancel_event.is_set())

    def add(location, name, status, detail, path, *, artifact_id='', location_id='', action=''):
        nonlocal capped
        if len(rows) >= limit:
            capped = True
            return
        rows.append(BbsFileReviewRow(str(location), str(name), status, detail, str(path), artifact_id, location_id, action))

    def files(folder, label):
        nonlocal capped, scan_budget
        if scan_budget <= 0:
            capped = True
            return (), False
        try:
            sample = list(islice(folder.iterdir(), scan_budget + 1))
            complete = len(sample) <= scan_budget
            capped |= not complete
            sample = sample[:scan_budget]
            scan_budget -= len(sample)
            return sorted(sample, key=lambda item: item.name.casefold()), complete
        except OSError as exc:
            add(label, 'Folder', 'Unavailable', f'Folder could not be inspected: {exc}', folder)
            return (), False

    if cancelled():
        return BbsFileReview(cancelled=True)
    location_key = str(scope)[9:] if str(scope).startswith('location:') else ''
    radio_key = str(scope)[6:] if str(scope).startswith('radio:') else ''
    try:
        focus = Path(focus_path).expanduser().resolve() if focus_path else None
        with closing(connect_sqlite_readonly(db_path, timeout=2.0)) as conn, conn:
            conn.execute('BEGIN')
            locations = conn.execute('''SELECT location_id,name,source_dir,enabled FROM bbs_locations
                WHERE (?='' OR location_id=?) ORDER BY name COLLATE NOCASE LIMIT ?''',
                (location_key, location_key, limit + 1)).fetchall()
            mappings = conn.execute('''SELECT la.location_id,a.artifact_id,a.source_path,a.display_name,
                la.publish_enabled,la.disabled_reason,la.expires_utc,a.deleted,a.source_state,a.metadata_json
                FROM bbs_location_artifacts la JOIN bbs_artifacts a ON a.artifact_id=la.artifact_id
                WHERE (?='' OR la.location_id=?) AND (?='' OR a.source_path=?)
                ORDER BY la.location_id,a.display_name COLLATE NOCASE LIMIT ?''',
                (location_key, location_key, str(focus or ''), str(focus or ''), limit + 1)).fetchall()
            meta = dict(conn.execute("SELECT key,value FROM bbs_library_meta WHERE key IN ('station_managed_root','station_enabled')").fetchall())
            profiles, approvals = [], {}
            if not location_key and conn.execute("SELECT 1 FROM sqlite_master WHERE name='device_profiles'").fetchone():
                from freqinout.core.multi_radio_store import _resolve_device_profile_links_conn
                conn.row_factory = sqlite3.Row
                raw_profiles = conn.execute("SELECT * FROM device_profiles WHERE (?='' OR CAST(id AS TEXT)=?) ORDER BY id LIMIT ?",
                    (radio_key, radio_key, limit + 1)).fetchall()
                capped |= len(raw_profiles) > limit
                profiles = [_resolve_device_profile_links_conn(conn, dict(row)) for row in raw_profiles[:limit]]
                conn.row_factory = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='bbs_automation_operations'").fetchone():
                columns = {item[1] for item in conn.execute('PRAGMA table_info(bbs_automation_operations)')}
                if 'delivery_mode' in columns:
                    receipt_rows = conn.execute('''SELECT artifact_id,target_location_id,source_version
                        FROM bbs_automation_operations WHERE rowid IN (
                        SELECT MAX(rowid) FROM bbs_automation_operations WHERE delivery_mode='link'
                        GROUP BY artifact_id,target_location_id) LIMIT ?''', (limit + 1,)).fetchall()
                    capped |= len(receipt_rows) > limit
                    approvals = {(artifact,key):version for artifact,key,version in receipt_rows[:limit]}
        # Connection is closed before filesystem inspection.
        capped |= len(locations) > limit or len(mappings) > limit
        locations = locations[:limit]
        names = {key:name for key,name,_,_ in locations}
        enabled = {key:bool(active) for key,_,_,active in locations}
        mapped, active_artifacts = set(), set()
        focused_artifacts = {item[1] for item in mappings}
        station_enabled = str(meta.get('station_enabled', '1')).casefold() not in {'0','false','off','no'}
        from freqinout.core.varac_bbs_library_store import utc_now_iso
        from freqinout.core.bbs_intake import _version, _unsafe_file
        from freqinout.core.varac_bbs_vault import _manifest_path_for, read_publish_manifest, _resolve_path
        now = utc_now_iso()
        for key, artifact, source, name, active, reason, expiry, deleted, source_state, metadata in mappings[:limit]:
            if cancelled() or (len(rows) >= limit and not radio_key):
                break
            path = _resolve_path(source)
            if path is None:
                if not radio_key:
                    add(names.get(key,key), name, 'Unavailable', 'Catalogue record has no source path.', '')
                continue
            try:
                manual_approval = str(json.loads(metadata or '{}').get('approved_source_version') or '')
                mapped.add((key, str(path.resolve())))
                if path.name.casefold().endswith('.varac_gzip'):
                    status, detail = 'Transfer sidecar', 'Native transfer file; history and bytes are retained.'
                elif is_fio_bbs_helper_file_name(path.name):
                    status, detail = 'Retired helper', 'Stored helper copy; current visitor helpers are generated separately. File and history retained.'
                elif path.is_symlink() or _unsafe_file(path.name):
                    status, detail = 'Needs review', 'Symbolic link or temporary source; not an ordinary serving original.'
                elif not path.is_file():
                    status, detail = 'Missing source', 'Original is missing or its storage is offline. No file was removed by this review.'
                elif expiry and str(expiry) <= now:
                    status, detail = 'Not in BBS', 'Membership expired. Source remains in place.'
                elif not active or deleted:
                    status, detail = 'Not in BBS', 'Publication was removed or disabled. Source remains in place.'
                elif not station_enabled or not enabled.get(key, False):
                    status, detail = 'Not in BBS', 'Station BBS or this location is disabled. Source remains in place.'
                elif (artifact,key) in approvals and _version(path) != approvals[(artifact,key)]:
                    status, detail = 'Changed source', 'Original changed since this location approved it. Refresh received files to re-evaluate its rule.'
                elif (artifact,key) not in approvals and manual_approval and _version(path) != manual_approval:
                    status, detail = 'Changed source', 'Original changed since it was linked. It is withheld from serving until its changed content is reviewed and linked again.'
                elif source_state != 'present':
                    status, detail = 'Needs review', 'Catalogue source state needs reconciliation. The physical source exists.'
                else:
                    status, detail = 'In BBS', 'Active catalogue membership. Serving is prepared separately for the visitor view.'
                    active_artifacts.add(artifact)
                if not radio_key:
                    action = 'remove_helper' if status == 'Retired helper' else 'archive' if status not in {'Transfer sidecar', 'Needs review'} else ''
                    add(names.get(key,key), name or path.name, status, detail, path, artifact_id=artifact, location_id=key, action=action)
            except (OSError,ValueError) as exc:
                if not radio_key:
                    add(names.get(key,key), name or path.name, 'Unavailable', f'Source could not be inspected: {exc}', path)
        for key,name,source,_ in (() if radio_key else locations):
            if cancelled() or len(rows) >= limit:
                break
            folder = _resolve_path(source)
            if folder is None:
                add(name, 'Folder', 'Not configured', 'No physical folder configured; external originals can still be linked.', '')
                continue
            if focus is not None:
                if folder.resolve() != focus.parent:
                    continue
                children = (focus,) if focus.exists() or focus.is_symlink() else ()
            else:
                children, _ = files(folder, name)
            for child in children:
                if cancelled() or len(rows) >= limit:
                    break
                try:
                    if not child.is_symlink() and (key, str(child.resolve())) in mapped:
                        continue
                    if child.is_symlink():
                        status, detail = 'Needs review', 'Uncatalogued symbolic link; left untouched.'
                    elif not child.is_file():
                        continue
                    elif child.name.casefold().endswith('.varac_gzip'):
                        status, detail = 'Transfer sidecar', 'VarAC transfer file; left untouched.'
                    elif is_fio_bbs_helper_file_name(child.name):
                        status, detail = 'Retired helper', 'Physical helper copy is not a current generated helper. Left untouched.'
                    elif _unsafe_file(child.name):
                        status, detail = 'Temporary file', 'Temporary artifact; retained for review, not enrolled as BBS content.'
                    else:
                        status, detail = 'Not catalogued', 'Physical file has no catalogue mapping here. Review before importing or cleaning up.'
                    add(name, child.name, status, detail, child, location_id=key,
                        action='link' if status == 'Not catalogued' else '')
                except (OSError,ValueError) as exc:
                    add(name, child.name, 'Unavailable', str(exc), child)
        endpoints = {}
        for profile in profiles:
            raw = str(profile.get('varac_bbs_dir') or '').strip()
            live = _resolve_path(raw)
            if live is not None:
                radio = str(profile.get('name') or profile.get('display_name') or profile.get('id') or 'Radio')
                endpoints.setdefault(str(live.resolve()), (live, []))[1].append(radio)
        for live, radios in endpoints.values():
            if cancelled() or len(rows) >= limit:
                break
            label = 'Live BBS · ' + ', '.join(sorted(set(radios)))
            owned, manifest = {}, None
            root = str(meta.get('station_managed_root') or '')
            if not root:
                add(label, 'Serving manifest', 'Unknown', 'Managed-root identity unavailable; ownership cannot be inferred.', live)
            else:
                manifest = _manifest_path_for(root, live)
                try:
                    if not manifest.is_file():
                        add(label, 'Serving manifest', 'Unknown', 'No endpoint manifest; files are not assumed owned.', manifest)
                    elif manifest.stat().st_size > 512 * 1024:
                        capped = True
                        add(label, 'Serving manifest', 'Unknown', 'Manifest exceeds bounded review size; ownership was not guessed.', manifest)
                    else:
                        receipts = read_publish_manifest(manifest)
                        capped |= len(receipts) > limit
                        owned = {entry.live_name:entry for entry in receipts[:limit]}
                except (OSError,ValueError) as exc:
                    add(label, 'Serving manifest', 'Needs review', str(exc), manifest)
            if focus is not None:
                children = tuple(live / filename for filename,entry in owned.items()
                    if (entry.source_name.startswith('@artifact/') and entry.source_name[10:] in focused_artifacts)
                    or (live / filename).absolute() == focus)
                if focus.parent == live.resolve() and all(child.name != focus.name for child in children):
                    children += (focus,)
                complete = False  # Targeted inspection cannot infer other missing files.
            else:
                children, complete = files(live, label)
            seen = set()
            for child in children:
                if cancelled() or len(rows) >= limit:
                    complete = False
                    break
                try:
                    if not child.is_file() and not child.is_symlink():
                        continue
                    seen.add(child.name)
                    entry = owned.get(child.name)
                    identity = _version(child) if not child.is_symlink() else ''
                    if child.name.casefold().endswith('.varac_gzip'):
                        status, detail = 'Transfer sidecar', 'Native transfer file; left untouched.'
                    elif entry and identity == entry.live_identity:
                        if entry.source_name.startswith('@virtual/'):
                            status, detail = 'Current helper', 'Generated helper in the recorded visitor view.'
                        elif is_fio_bbs_helper_file_name(child.name):
                            status, detail = 'Retired helper', 'Stored-helper serving copy. Preview its separate removal; the stored original is preserved.'
                        elif entry.source_name.startswith('@artifact/') and entry.source_name[10:] not in active_artifacts and not capped:
                            status, detail = 'Stale serving copy', 'Owned copy has no active, unchanged catalogue membership in this snapshot. Refresh the BBS view; original remains intact.'
                        else:
                            status, detail = 'Serving copy', 'Manifest-owned copy for the recorded visitor view; this is not the original.'
                    elif entry and (identity == entry.prior_live_identity or (entry.live_identity and json.loads(identity or '[]')[:4] == json.loads(entry.live_identity)[:4])):
                        status, detail = 'Publication in progress', 'Prepared/previous identity recorded. Bytes require publisher verification; no ownership was guessed by this review.'
                    elif entry:
                        status, detail = 'Replaced serving file', 'Recorded name now has different ownership. File is retained for review.'
                    elif is_fio_bbs_helper_file_name(child.name):
                        status, detail = 'Retired helper', 'Unverified physical helper copy; retained rather than guessed or deleted.'
                    elif _unsafe_file(child.name):
                        status, detail = 'Temporary file', 'Serving/staging artifact; retained for review.'
                    else:
                        status, detail = 'Unmanaged live file', 'Ownership unverified. Physical files may be visible to VarAC; review before cleanup.'
                    artifact = entry.source_name[10:] if entry and entry.source_name.startswith('@artifact/') else ''
                    add(label, child.name, status, detail, child, artifact_id=artifact,
                        action='remove_helper' if artifact and status == 'Retired helper' else
                            'archive' if artifact and status in {'Serving copy', 'Stale serving copy'} else '')
                except (OSError,ValueError) as exc:
                    add(label, child.name, 'Unavailable', str(exc), child)
            if complete:
                for filename in sorted(owned.keys() - seen):
                    if cancelled() or len(rows) >= limit:
                        break
                    entry = owned[filename]
                    artifact = entry.source_name[10:] if entry.source_name.startswith('@artifact/') else ''
                    add(label, filename, 'Missing serving copy', 'Receipt exists but file is absent in a complete folder scan. Catalogue membership is separate.', live / filename,
                        artifact_id=artifact, action='archive' if artifact else '')
        # Pending records are separate from completed history, so normal review
        # never walks an ever-growing archive log or guesses by filename.
        root = str(meta.get('station_managed_root') or '').strip()
        if root and not cancelled() and len(rows) < limit:
            pending = Path(root).expanduser().resolve() / 'runtime' / 'file-actions' / 'pending'
            if pending.is_symlink():
                add('File actions', 'Recovery records', 'Needs review', 'Recovery folder is a symbolic link; no action was inferred.', pending)
            elif pending.is_dir():
                budget = max(0, min(100, scan_budget))
                sample = list(islice(pending.iterdir(), budget + 1))
                capped |= len(sample) > budget
                for record in sample[:budget]:
                    if cancelled() or len(rows) >= limit:
                        break
                    try:
                        if record.is_symlink() or not record.is_file() or record.stat().st_size > 256 * 1024:
                            continue
                        data = json.loads(record.read_text(encoding='utf-8'))
                        claim = data.get('claim')
                        if data.get('state') == 'complete' or not isinstance(claim, dict):
                            continue
                        artifact = str(data.get('artifact_id') or '')
                        if (location_key or focus is not None) and artifact not in focused_artifacts:
                            continue
                        live = Path(claim.get('live_source', claim.get('source', '')))
                        if radio_key and str(live.parent.resolve()) not in endpoints:
                            continue
                        add('Interrupted file action', live.name, 'Recovery required',
                            'CommsPlan retained a serving copy or its completed archive after an interrupted action. '
                            'Preview completion; linked originals and any new live arrival are preserved.',
                            claim.get('claim', ''), artifact_id=artifact, location_id=record.stem, action='recover')
                    except (OSError, ValueError, TypeError) as exc:
                        add('File actions', record.name, 'Needs review', f'Recovery record could not be read: {exc}', record)
        return BbsFileReview(tuple(rows), capped or len(rows) >= limit, cancelled())
    except Exception as exc:
        return BbsFileReview(tuple(rows), capped, cancelled(), f'BBS file review could not complete: {exc}')
