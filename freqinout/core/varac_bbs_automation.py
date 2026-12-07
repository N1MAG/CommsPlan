from __future__ import annotations

"""Background execution for station Managed BBS automation rules."""

import hashlib
import json
import os
import stat
import uuid
from contextlib import contextmanager
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from freqinout.core.message_file_scanner import FileRecord
from freqinout.core.sqlite_utils import connect_sqlite
from freqinout.core.varac_bbs_library_store import (
    ensure_bbs_library_schema,
    list_bbs_locations,
    load_station_bbs_sweeper_rules,
    upsert_bbs_artifact_path,
    set_bbs_location_artifact,
    bbs_source_publication_suppressed,
    _backup_v1_database,
)
from freqinout.core.varac_bbs_sweeper import (
    bbs_sweeper_rules_to_data,
    load_bbs_sweeper_rules,
    plan_bbs_sweeper_copies,
)
from freqinout.core.varac_bbs_vault import load_vault_locations
from freqinout.core.nbems_compose import safe_varac_bbs_filename


@dataclass(frozen=True)
class BbsAutomationRunResult:
    considered: int = 0
    planned: int = 0
    copied: int = 0
    linked: int = 0
    skipped: int = 0
    error: str = ""
    changed: int = 0
    more_work: bool = False


def _read_head(path: Path, limit: int = 32768) -> str:
    try:
        with path.open("rb") as stream:
            return stream.read(limit).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _sender_from_file(path: Path, text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for marker in (":hdr_fm:", ":hdr_ed:"):
        for index, line in enumerate(lines):
            if not line.lower().startswith(marker):
                continue
            for candidate in lines[index + 1 :]:
                match = re.search(r"\b[A-Z]{1,2}\d[A-Z0-9]{1,4}\b", candidate.upper())
                if match:
                    return match.group(0)
            break
    for token in re.split(r"[-_\s]+", path.stem):
        candidate = token.strip().upper()
        if re.fullmatch(r"[A-Z]{1,2}\d[A-Z0-9]{1,4}", candidate):
            return candidate
    return ""


def _fingerprint(record: FileRecord, target_id: str) -> str:
    try:
        resolved = record.path.expanduser().resolve()
        path = str(resolved)
        modified = str(int(resolved.stat().st_mtime_ns))
    except Exception:
        path = str(record.path)
        modified = f"{float(record.mtime or 0.0):.9f}"
    raw = f"{path}|{int(record.size or 0)}|{modified}|{target_id}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _source_family(record: FileRecord) -> str:
    origin = str(record.origin or "").strip().lower()
    if origin in {"bbs", "varac", "varac_bbs"}:
        return "varac_bbs"
    if origin in {"flmsg", "flamp"}:
        return origin
    return ""


# Operations are separate from legacy success-only receipts. A legacy receipt
# cannot establish ownership of any existing destination file.
BATCH_SIZE = 128


@contextmanager
def _automation_lock(db_path):
    path = Path(str(db_path) + ".bbs-automation.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as stream:
        if os.name == "nt":
            import msvcrt
            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def ensure_automation_schema(conn):
    ensure_bbs_library_schema(conn)
    marker = conn.execute("SELECT value FROM bbs_library_meta WHERE key='automation_schema_version'").fetchone()
    if marker:
        if str(marker[0]) not in {"1", "2"}:
            raise RuntimeError("BBS automation schema is newer than this application supports")
        if str(marker[0]) == "1":
            _backup_v1_database(conn, reason="bbs-source-links-v2")
            with conn:
                if 'delivery_mode' not in {row[1] for row in conn.execute('PRAGMA table_info(bbs_automation_operations)')}:
                    conn.execute("ALTER TABLE bbs_automation_operations ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'copy'")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_target_content ON bbs_automation_operations(target_location_id,content_hash)")
                conn.execute("UPDATE bbs_library_meta SET value='2' WHERE key='automation_schema_version'")
        return
    _backup_v1_database(conn, reason="bbs-automation-provenance-v1")
    conn.execute("PRAGMA synchronous=FULL")
    # sqlite3's context manager alone does not begin a DDL transaction.
    # The marker and both tables must become visible together after a crash.
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS bbs_automation_operations(
            fingerprint TEXT PRIMARY KEY, source_path TEXT NOT NULL,
            source_version TEXT NOT NULL, target_location_id TEXT NOT NULL,
            target_dir TEXT NOT NULL, destination_path TEXT NOT NULL,
            staging_path TEXT NOT NULL, staging_identity TEXT NOT NULL DEFAULT '',
            destination_version TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '',
            artifact_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
            detail TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL,
            delivery_mode TEXT NOT NULL DEFAULT 'copy',
            updated_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_source ON bbs_automation_operations(source_path, state)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_source_location ON bbs_automation_operations(source_path,target_location_id,artifact_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_artifact_location ON bbs_automation_operations(artifact_id,target_location_id,source_path)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_target_content ON bbs_automation_operations(target_location_id,content_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_state ON bbs_automation_operations(state)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bbs_automation_target_dir ON bbs_automation_operations(target_dir, state)")
        conn.execute("""CREATE TABLE IF NOT EXISTS bbs_automation_progress(
            name TEXT PRIMARY KEY, revision TEXT NOT NULL, cursor TEXT NOT NULL)""")
        conn.execute("INSERT INTO bbs_library_meta(key,value) VALUES('automation_schema_version','2')")


def _version(path):
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("BBS automation requires an ordinary file")
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns], separators=(",", ":"))


def _identity(path):
    info = Path(path).lstat()
    return json.dumps([info.st_dev, info.st_ino], separators=(",", ":"))


def _digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def _retained_details(detail):
    return "\n".join(line for line in str(detail or "").splitlines()
                       if line.startswith("Retained temporary file:"))


def _state(conn, fingerprint, state, detail=""):
    row = conn.execute("SELECT detail FROM bbs_automation_operations WHERE fingerprint=?", (fingerprint,)).fetchone()
    retained = _retained_details(row[0] if row else "")
    if retained and not str(detail).startswith("Retained temporary file:"):
        detail = retained + ("\n" + detail if detail else "")
    conn.execute("UPDATE bbs_automation_operations SET state=?, detail=?, updated_utc=CURRENT_TIMESTAMP WHERE fingerprint=?",
                 (state, detail, fingerprint))


def _operation_rows(conn, clause="", params=()):
    cur = conn.execute("SELECT * FROM bbs_automation_operations " + clause, params)
    names = [entry[0] for entry in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _current(conn, op):
    mapping = conn.execute("""SELECT la.publish_enabled, la.disabled_reason, a.source_state, a.deleted,
                                l.enabled, l.source_dir, la.expires_utc
        FROM bbs_location_artifacts la JOIN bbs_artifacts a ON a.artifact_id=la.artifact_id
        JOIN bbs_locations l ON l.location_id=la.location_id
        WHERE la.artifact_id=? AND la.location_id=?""",
        (op["artifact_id"], op["target_location_id"])).fetchone()
    if mapping and (str(mapping[1]) == "operator_disabled" or not mapping[0]):
        return "suppressed"
    if not mapping or not mapping[4]:
        return "unavailable"
    # A location's folder controls future imports; existing catalog membership
    # still refers to its actual artifact path after the folder is changed.
    if mapping[6]:
        expired = conn.execute("SELECT julianday(?)<=julianday('now')", (mapping[6],)).fetchone()[0]
        if expired:
            return "suppressed"
    try:
        from freqinout.core.bbs_intake import _version as link_version
        version = link_version if op.get('delivery_mode') == 'link' else _version
        if version(Path(op["source_path"])) != op["source_version"]:
            return "source_changed"
        if version(Path(op["destination_path"])) != op["destination_version"]:
            return "replaced"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unavailable"
    except ValueError:
        return "replaced"
    if mapping[2] != "present" or mapping[3]:
        return "unavailable"
    return "published"


def automation_published_targets(conn, paths):
    """Bounded worker-only projection; never call from row painting.

    Validate both ends and publication rather than trusting a past receipt.
    Missing/replaced/removed copies are excluded even before the next scan.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_automation_operations'").fetchone():
        return {}
    result = {}
    for raw_path in sorted({str(Path(path).expanduser().absolute()) for path in paths}):
        try:
            path = str(Path(raw_path).resolve())
            version = _version(path)
        except (OSError, ValueError):
            continue
        for op in _operation_rows(conn, "WHERE source_path=? AND source_version=? AND state IN ('published','unavailable','copied_unverified','suppressed')", (path, version)):
            if _current(conn, op) == "published":
                result.setdefault(raw_path, set()).add(op["target_location_id"])

    return result


def bbs_published_targets(conn, paths):
    """Current BBS actions for one loaded Inbox page, on its query worker."""
    result = automation_published_targets(conn, paths)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_artifacts'").fetchone():
        return result
    aliases = {}
    for path in paths:
        raw = str(Path(path).expanduser().absolute())
        aliases.setdefault(str(Path(raw).resolve()), set()).add(raw)
    normalized = sorted(aliases)
    for start in range(0, len(normalized), BATCH_SIZE):
        chunk = normalized[start:start+BATCH_SIZE]
        rows = conn.execute("""SELECT a.source_path, la.location_id, a.size, a.mtime_ns
            FROM bbs_artifacts a JOIN bbs_location_artifacts la ON la.artifact_id=a.artifact_id
            JOIN bbs_locations l ON l.location_id=la.location_id
            WHERE la.publish_enabled=1 AND l.enabled=1 AND a.deleted=0 AND a.source_state='present'
            AND (la.expires_utc IS NULL OR julianday(la.expires_utc)>julianday('now'))
            AND a.source_path IN (""" + ",".join("?" for _ in chunk) + ")", chunk).fetchall()
        for path, location_id, size, mtime in rows:
            try:
                info = Path(path).lstat()
                if stat.S_ISREG(info.st_mode) and (info.st_size, info.st_mtime_ns) == (size, mtime):
                    for raw in aliases[path]:
                        result.setdefault(raw, set()).add(location_id)
            except OSError:
                pass
    return result


def _revision(rules, targets, policies=()):
    return hashlib.sha256(json.dumps([bbs_sweeper_rules_to_data(rules), targets, policies], sort_keys=True).encode()).hexdigest()


def _target_folder_path(raw, *, require_write=False):
    if not str(raw or "").strip():
        return None
    try:
        path = Path(raw).expanduser()
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            return None
        if require_write and not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            return None
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _load_plan(conn, legacy_rules, legacy_locations, legacy_enabled):
    canonical = load_station_bbs_sweeper_rules(conn)
    rules = load_bbs_sweeper_rules(legacy_rules if canonical is None else canonical)
    row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_enabled'").fetchone()
    enabled = str(row[0]).lower() in {"1", "true", "yes", "on"} if row else (canonical is not None or legacy_enabled)
    all_locations = list_bbs_locations(conn, include_disabled=True)
    locations = [loc for loc in all_locations if loc.enabled]
    targets = {loc.location_id: str(path) for loc in locations
               if (path := _target_folder_path(loc.source_dir, require_write=True)) is not None}
    policies = [(loc.location_id, loc.name, loc.parent_location_id, loc.access_rule,
                 loc.retention_mode, loc.retention_days, loc.metadata) for loc in locations]
    # Preserve configured pre-catalog copying without importing/remapping
    # location policy. Such deliveries stay unverified until initialization
    # and the catalog independently establish publication for this exact path.
    if not all_locations and canonical is None:
        targets = {loc.id: str(path) for loc in load_vault_locations(legacy_locations)
                   if loc.enabled and (path := _target_folder_path(loc.source_dir, require_write=True)) is not None}
    availability = []
    for key, path in sorted(targets.items()):
        try:
            info = Path(path).lstat()
            availability.append((key, info.st_dev, info.st_ino, stat.S_ISDIR(info.st_mode)))
        except OSError:
            availability.append((key, None))
    return enabled, rules, targets, _revision(rules, targets, [policies, availability])


class _AutomationIntentChanged(RuntimeError):
    """Pause at a durable boundary and replan against current saved intent."""


def _finish_operation(conn, op, *, revision, plan_inputs):
    """Resume only operation-owned staging/destination inodes. Never adopt a collision."""
    enabled, _, _, current_revision = _load_plan(conn, *plan_inputs)
    if not enabled or current_revision != revision:
        raise _AutomationIntentChanged("Automation destinations or saved rules changed; replanning.")
    source = Path(op["source_path"])
    target = Path(op["target_dir"])
    dest = Path(op["destination_path"])
    stage = Path(op["staging_path"])
    parent_fd = None if os.name == "nt" else os.open(target, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    parent_stat = target.lstat() if parent_fd is None else os.fstat(parent_fd)
    def open_stage(flags, mode=0o600):
        return os.open(stage, flags, mode) if parent_fd is None else os.open(stage.name, flags, mode, dir_fd=parent_fd)
    try:
        def check_parent():
            current = target.lstat()
            if (current.st_dev, current.st_ino) != (parent_stat.st_dev, parent_stat.st_ino) or not stat.S_ISDIR(current.st_mode):
                raise RuntimeError("BBS target folder changed; review before retrying")
        check_parent()
        if _version(source) != op["source_version"]:
            raise RuntimeError("Received source changed before copy")
        if dest.exists() or dest.is_symlink():
            if not op["staging_identity"] or _identity(dest) != op["staging_identity"] or _digest(dest) != op["content_hash"]:
                _state(conn, op["fingerprint"], "replaced", "Destination is not the operation-owned copy; review it before retrying")
                conn.commit()
                return False
        else:
            if stage.exists() or stage.is_symlink():
                if not op["staging_identity"] or _identity(stage) != op["staging_identity"] or stage.is_symlink():
                    raise RuntimeError("Unrecognized staging file; retained for review")
                fd = open_stage(os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
            else:
                fd = open_stage(os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0))
                info = os.fstat(fd)
                op["staging_identity"] = json.dumps([info.st_dev, info.st_ino], separators=(",", ":"))
                conn.execute("UPDATE bbs_automation_operations SET staging_identity=? WHERE fingerprint=?", (op["staging_identity"], op["fingerprint"]))
                conn.commit()
            try:
                opened = os.fstat(fd)
                opened_identity = json.dumps([opened.st_dev, opened.st_ino], separators=(",", ":"))
                if opened_identity != op["staging_identity"] or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                    raise RuntimeError("Staging file changed; its contents were left untouched")
                os.ftruncate(fd, 0)
                digest = hashlib.sha256()
                with source.open("rb") as incoming, os.fdopen(fd, "wb", closefd=False) as outgoing:
                    for chunk in iter(lambda: incoming.read(256 * 1024), b""):
                        digest.update(chunk)
                        outgoing.write(chunk)
                    outgoing.flush()
                    source_info = source.stat()
                    os.utime(fd, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                    os.fsync(fd)
                if _version(source) != op["source_version"]:
                    raise RuntimeError("Received source changed during copy")
                op["content_hash"] = digest.hexdigest()
                copied_info = os.fstat(fd)
                op["destination_version"] = json.dumps([copied_info.st_dev, copied_info.st_ino, copied_info.st_size, copied_info.st_mtime_ns], separators=(",", ":"))
                conn.execute("UPDATE bbs_automation_operations SET content_hash=?,destination_version=? WHERE fingerprint=?", (op["content_hash"], op["destination_version"], op["fingerprint"]))
                conn.commit()
                check_parent()
                # link is an exclusive atomic publication: unlike rename/copy2 it
                # cannot overwrite an external writer's newly created file.
                if parent_fd is None:
                    os.link(stage, dest, follow_symlinks=False)
                else:
                    os.link(stage.name, dest.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                    os.fsync(parent_fd)
            finally:
                os.close(fd)
        check_parent()
        enabled, _, _, current_revision = _load_plan(conn, *plan_inputs)
        if not enabled or current_revision != revision:
            raise _AutomationIntentChanged("Automation destinations or saved rules changed during copy; replanning.")
        conn.execute("BEGIN IMMEDIATE")
        # Fence catalog changes once more under the write transaction.
        enabled, _, _, current_revision = _load_plan(conn, *plan_inputs)
        if not enabled or current_revision != revision:
            raise _AutomationIntentChanged("Automation destinations or saved rules changed before catalog commit; replanning.")
        artifact_id = upsert_bbs_artifact_path(conn, source_path=dest, source_kind="automation_copy", source_id=op["fingerprint"])
        # Record the positive provenance even when a concurrent removal wins.
        conn.execute("UPDATE bbs_automation_operations SET artifact_id=?,destination_version=? WHERE fingerprint=?",
                     (artifact_id, op["destination_version"], op["fingerprint"]))
        check_parent()
        if _identity(dest) != op["staging_identity"] or _version(dest) != op["destination_version"]:
            raise RuntimeError("Destination changed before catalog commit")
        catalogued = conn.execute("SELECT 1 FROM bbs_locations WHERE location_id=? AND enabled=1", (op["target_location_id"],)).fetchone()
        mapping = conn.execute("SELECT publish_enabled FROM bbs_location_artifacts WHERE location_id=? AND artifact_id=?", (op["target_location_id"], artifact_id)).fetchone()
        retained = _retained_details(op["detail"])
        suppressed = bbs_source_publication_suppressed(conn, op["source_path"], op["target_location_id"])
        if suppressed:
            if catalogued and mapping is None:
                set_bbs_location_artifact(conn, location_id=op["target_location_id"], artifact_id=artifact_id,
                                          live_name=dest.name, publish_enabled=False, automatic=True)
            _state(conn, op["fingerprint"], "suppressed", "Removed from BBS by operator or retention; source and copied file retained")
        elif not catalogued:
            detail = (retained + "\n" if retained else "") + "Initialize the station BBS catalog to establish publication"
            conn.execute("UPDATE bbs_automation_operations SET artifact_id=?, destination_version=?, state='copied_unverified', detail=?, updated_utc=CURRENT_TIMESTAMP WHERE fingerprint=?",
                         (artifact_id, op["destination_version"], detail, op["fingerprint"]))
        elif mapping and not mapping[0]:
            _state(conn, op["fingerprint"], "suppressed", "Removed from BBS by operator or retention")
        else:
            set_bbs_location_artifact(conn, location_id=op["target_location_id"], artifact_id=artifact_id, live_name=dest.name, automatic=True)
            bbs_source_publication_suppressed(conn, op["source_path"], op["target_location_id"])
            published = conn.execute("SELECT publish_enabled FROM bbs_location_artifacts WHERE location_id=? AND artifact_id=?",
                                     (op["target_location_id"], artifact_id)).fetchone()[0]
            _state(conn, op["fingerprint"], "published" if published else "suppressed", retained)
        conn.commit()
        # Cleanup is optional after durable catalog commit, and only our inode.
        try:
            if stage.exists() and _identity(stage) == op["staging_identity"]:
                if parent_fd is None:
                    stage.unlink()
                else:
                    os.unlink(stage.name, dir_fd=parent_fd)
        except OSError:
            # Never turn a committed publication into a failed copy just because
            # optional housekeeping was interrupted. Staging names are excluded
            # by the location scanner, including after restart.
            pass
        return True
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def apply_station_bbs_automation(db_path, records: Iterable[FileRecord], *,
        legacy_rules=(), legacy_locations=(), legacy_enabled=False, retry_missing=False, cancel_event=None,
        intake_scope=None, link_originals=True):
    if link_originals:
        from freqinout.core.bbs_intake import apply_linked_bbs_automation
        return apply_linked_bbs_automation(db_path, records, intake_scope=intake_scope,
            legacy_rules=legacy_rules, legacy_locations=legacy_locations, legacy_enabled=legacy_enabled,
            retry_missing=retry_missing, cancel_event=cancel_event)
    # Explicit historical executor for compatibility/recovery qualification.
    # The production scan path always uses source links.
    """Worker-only bounded replay and reconciliation of the received inventory.

    Advisory process lock dies with a crashed process; operations survive it.
    No database transaction is held while reading/copying file content.
    Historical success receipts remain untouched and are never guessed/adopted.
    """
    considered = planned = copied = skipped = changed = 0
    plan_inputs = (legacy_rules, legacy_locations, legacy_enabled)
    try:
        with _automation_lock(db_path), connect_sqlite(db_path) as conn:
            ensure_automation_schema(conn)
            conn.execute("PRAGMA synchronous=FULL")
            enabled, rules, targets, revision = _load_plan(conn, *plan_inputs)
            # Current state is reconciled even when the station/rule is disabled.
            progress = conn.execute("SELECT cursor FROM bbs_automation_progress WHERE name='reconcile'").fetchone()
            cursor = progress[0] if progress else ""
            ops = _operation_rows(conn, "WHERE fingerprint>? ORDER BY fingerprint LIMIT ?", (cursor, BATCH_SIZE))
            for op in ops:
                if op["state"] in {"pending", "paused", "failed", "source_missing"}:
                    source_state = op["state"]
                    try:
                        if _version(op["source_path"]) != op["source_version"]:
                            source_state = "source_changed"
                        elif source_state == "source_missing":
                            source_state = "failed"  # restored: explicit retry
                    except FileNotFoundError:
                        source_state = "source_missing"
                    except ValueError:
                        source_state = "source_changed"
                    except OSError:
                        pass
                    if source_state != op["state"]:
                        _state(conn, op["fingerprint"], source_state,
                               "Received source restored; choose Retry missing copies." if source_state == "failed" else "Received source version is no longer available.")
                        changed += 1
                if op["state"] in {"published", "copied_unverified", "unavailable"}:
                    current = _current(conn, op)
                    if op["state"] == "copied_unverified" and current == "unavailable":
                        continue
                    if current != op["state"]:
                        changed += 1
                        _state(conn, op["fingerprint"], current)
            conn.execute("INSERT OR REPLACE INTO bbs_automation_progress VALUES('reconcile', '', ?)", (ops[-1]["fingerprint"] if len(ops) == BATCH_SIZE else "",))
            conn.commit()
            if not enabled or not any(rule.ready_to_apply for rule in rules):
                return BbsAutomationRunResult(changed=changed)
            if not targets:
                # Disabled/incomplete destinations are owning-section readiness,
                # not an error to repeat on every background scan.
                return BbsAutomationRunResult(changed=changed)
            records = sorted((rec for rec in records if isinstance(rec, FileRecord)), key=lambda rec: str(rec.path))
            # Catalog output is not new received inventory. Exclude it before
            # revision/cursor calculation so our own copies cannot repeatedly
            # restart a long replay from its first batch.
            raw_roots = [loc.source_dir for loc in list_bbs_locations(conn, include_disabled=False) if loc.source_dir]
            if not raw_roots:
                raw_roots = [loc.source_dir for loc in load_vault_locations(legacy_locations) if loc.enabled and loc.source_dir]
            root_set = {Path(root) for root in targets.values()}
            for root in raw_roots:
                try:
                    raw_root = Path(root).expanduser().absolute()
                    # A mistyped file path is not an archive directory and
                    # must not hide that received file from other valid rules.
                    if raw_root.is_dir():
                        root_set.add(raw_root)
                except (OSError, RuntimeError, ValueError):
                    pass
            roots = tuple(root_set)
            records = [record for record in records if _source_family(record)
                       and not any(record.path.expanduser().absolute().is_relative_to(root) for root in roots)]
            inventory_revision = hashlib.sha256(json.dumps([revision, [(str(r.path), r.origin, r.size, r.mtime) for r in records]], sort_keys=True).encode()).hexdigest()
            row = conn.execute("SELECT revision,cursor FROM bbs_automation_progress WHERE name='inventory'").fetchone()
            offset = int(row[1]) if row and row[0] == inventory_revision else 0
            if retry_missing:
                offset = 0
            batch = records[offset:offset+BATCH_SIZE]
            processed = 0
            intent_changed = False
            for record in batch:
                # Full inventory replay and the durable cursor make shutdown
                # safe between records, including after projection checkpoint.
                if cancel_event is not None and cancel_event.is_set():
                    break
                processed += 1
                considered += 1
                family = _source_family(record)
                source = record.path.expanduser().absolute()
                if not family or not source.is_file() or source.is_symlink():
                    continue
                source = source.resolve()
                if any(source.is_relative_to(Path(root)) for root in targets.values()):
                    continue
                try:
                    version = _version(source)
                    text = _read_head(source)
                    if _version(source) != version:
                        continue  # Evaluate the new version on the next inventory revision.
                except (OSError, ValueError):
                    continue
                plans = plan_bbs_sweeper_copies(rules, [{"path": str(source), "source": family, "sender": _sender_from_file(source, text), "subject": source.name, "body": text}], available_location_ids=targets)
                budget_exhausted = False
                for plan in plans:
                    for target_id in plan.target_location_ids:
                        if planned >= BATCH_SIZE:
                            budget_exhausted = True
                            break
                        if target_id not in targets:
                            continue
                        target = Path(targets[target_id])
                        if not target.is_dir() or target.is_symlink():
                            continue
                        suppressed = bbs_source_publication_suppressed(conn, str(source), target_id)
                        conn.commit()  # Never hold the decision write lock while copying bytes.
                        if suppressed:
                            skipped += 1
                            continue
                        # Moving a location's intake folder must not duplicate
                        # its published copy or undo a deliberate removal.
                        prior = _operation_rows(conn, "WHERE source_path=? AND source_version=? AND target_location_id=? AND artifact_id<>''", (str(source), version, target_id))
                        if any(_current(conn, previous) in {"published", "suppressed"} for previous in prior):
                            skipped += 1
                            continue
                        fingerprint = hashlib.sha256((str(source) + "|" + version + "|" + target_id + "|" + str(target)).encode()).hexdigest()
                        rows = _operation_rows(conn, "WHERE fingerprint=?", (fingerprint,))
                        op = rows[0] if rows else None
                        if op and op["state"] == "published":
                            state = _current(conn, op)
                            _state(conn, fingerprint, state)
                            conn.commit()
                            op["state"] = state
                        if op and op["artifact_id"]:
                            mapping = conn.execute("SELECT publish_enabled FROM bbs_location_artifacts WHERE artifact_id=? AND location_id=?", (op["artifact_id"], target_id)).fetchone()
                            if mapping and not mapping[0]:
                                _state(conn, fingerprint, "suppressed")
                                conn.commit()
                                skipped += 1
                                continue
                        if op and op["state"] not in ({"pending", "paused", "failed", "missing"} if retry_missing else {"pending", "paused"}):
                            skipped += 1
                            continue
                        if not op:
                            legacy = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_automation_delivery'").fetchone()
                            if legacy and conn.execute("SELECT 1 FROM bbs_automation_delivery WHERE fingerprint=?", (_fingerprint(record, target_id),)).fetchone():
                                # Old receipts have no destination identity: never create duplicates.
                                skipped += 1
                                continue
                        if not op or op["state"] == "missing":
                            name = safe_varac_bbs_filename(source.name)
                            if not name:
                                continue
                            dest = target/name
                            if dest.exists() or dest.is_symlink():
                                if target_id in plan.copy_once_location_ids:
                                    skipped += 1
                                    continue
                                dest = target/f"{Path(name).stem}-{fingerprint[:12]}{Path(name).suffix}"
                            stage = target/(".cp-bbs-" + uuid.uuid4().hex + ".partial")
                            conn.execute("""INSERT INTO bbs_automation_operations(fingerprint,source_path,source_version,target_location_id,target_dir,destination_path,staging_path,revision)
                                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET
                                staging_path=excluded.staging_path, staging_identity='', state='pending', detail=''""",
                                (fingerprint, str(source), version, target_id, str(target), str(dest), str(stage), revision))
                            conn.commit()
                            op = _operation_rows(conn, "WHERE fingerprint=?", (fingerprint,))[0]
                        planned += 1
                        try:
                            if _finish_operation(conn, op, revision=revision, plan_inputs=plan_inputs):
                                copied += 1
                        except _AutomationIntentChanged as exc:
                            conn.rollback()
                            _state(conn, fingerprint, "paused", str(exc))
                            conn.commit()
                            intent_changed = True
                            break
                        except Exception as exc:
                            conn.rollback()
                            _state(conn, fingerprint, "failed", str(exc))
                            conn.commit()
                    if budget_exhausted or intent_changed:
                        break
                if budget_exhausted or intent_changed:
                    # Resume this source's remaining targets next scan. Its
                    # already committed targets are idempotent journal entries.
                    processed -= 1
                    break
            next_offset = offset + processed
            conn.execute("INSERT OR REPLACE INTO bbs_automation_progress VALUES('inventory',?,?)", (inventory_revision, str(next_offset)))
            conn.commit()
        return BbsAutomationRunResult(considered=considered, planned=planned, copied=copied, skipped=skipped,
            changed=changed + copied, more_work=intent_changed or next_offset < len(records) or len(ops) == BATCH_SIZE)
    except BlockingIOError:
        return BbsAutomationRunResult(error="BBS automation is already running; retry on the next scan")
    except Exception as exc:
        return BbsAutomationRunResult(considered=considered, planned=planned, copied=copied, skipped=skipped, error=str(exc), changed=changed + copied)


def automation_status(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bbs_automation_operations'").fetchone():
        return "No automatic placements recorded. Saved rules run during received-file scans."
    counts = dict(conn.execute("SELECT state,COUNT(*) FROM bbs_automation_operations GROUP BY state").fetchall())
    labels = {"copied_unverified": "awaiting catalog verification", "source_changed": "superseded source versions"}
    summary = "Recorded automatic placements: " + (" · ".join(f"{count} {labels.get(state, state.replace('_', ' '))}" for state, count in sorted(counts.items())) or "none")
    latest = conn.execute("SELECT detail FROM bbs_automation_operations WHERE state='failed' AND detail<>'' ORDER BY updated_utc DESC LIMIT 1").fetchone()
    if latest:
        summary += ". Latest failure: " + str(latest[0])
    retained = conn.execute("SELECT detail FROM bbs_automation_operations WHERE state<>'failed' AND detail LIKE 'Retained temporary file:%' ORDER BY updated_utc DESC LIMIT 1").fetchone()
    if retained:
        summary += ". Temporary file kept for your review: " + _retained_details(retained[0])
    return summary


def request_automation_retry(db_path):
    """Request a fresh source-link inventory; never resume historical copying."""
    with _automation_lock(db_path), connect_sqlite(db_path) as conn:
        ensure_automation_schema(conn)
        with conn:
            conn.execute("DELETE FROM bbs_automation_progress WHERE name='link-inventory'")
            count = conn.execute("SELECT COUNT(*) FROM bbs_automation_operations WHERE delivery_mode='link' AND state IN ('missing','failed')").fetchone()[0]
            conn.execute("UPDATE bbs_automation_operations SET state='paused', detail=detail || '\nHistorical copy retained; new files use source links.' WHERE delivery_mode='copy' AND state IN ('missing','failed','pending')")
        return count
