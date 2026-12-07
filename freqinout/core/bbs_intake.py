"""Worker-only BBS intake policy and source-link publication registration."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from freqinout.core.message_file_scanner import FileRecord, is_fio_bbs_helper_file_name


def _path(value):
    if not str(value or '').strip():
        return None
    # Share the Wine/native path translation used by live BBS serving.
    from freqinout.core.varac_bbs_vault import _resolve_path
    path = _resolve_path(value)
    return path.absolute() if path is not None else None


def _version(path):
    info = path.lstat()
    if path.is_symlink() or not path.is_file():
        raise ValueError('Source is not an ordinary original file')
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns], separators=(',', ':'))


def _family(value):
    value = str(value or '').lower()
    return {'varac': 'varac_bbs', 'bbs': 'varac_bbs'}.get(value, value)


def _unsafe_file(name):
    name = name.casefold()
    return (is_fio_bbs_helper_file_name(name) or name.endswith(('.varac_gzip', '.partial', '.tmp'))
            or name.startswith(('.cp-bbs-', '.fio-vault-')))


@dataclass(frozen=True)
class BbsIntakeScope:
    receive_roots: tuple[tuple[str, str], ...] = ()
    excluded_roots: tuple[str, ...] = ()
    _receiving: tuple = field(init=False, repr=False, compare=False)
    _excluded: tuple = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, '_receiving', tuple((_family(family), _path(raw).resolve())
            for family,raw in self.receive_roots if _path(raw) is not None))
        object.__setattr__(self, '_excluded', tuple((_path(raw), _path(raw).resolve())
            for raw in self.excluded_roots if _path(raw) is not None))

    def eligible_family(self, source, *, additional_exclusions=()):
        lexical = _path(source)
        if lexical is None or lexical.is_symlink() or _unsafe_file(lexical.name):
            return ''
        canonical = lexical.resolve()
        extra = tuple((_path(raw), _path(raw).resolve()) for raw in additional_exclusions if _path(raw) is not None)
        for root, resolved in (*self._excluded, *extra):
            if lexical.is_relative_to(root) or canonical.is_relative_to(resolved):
                return ''
        # A nested known transmit folder cannot become intake because its
        # parent was selected as a broad FLMsg/FLAmp messages root.
        if any(part.casefold() in {'outgoing', 'outbox', 'sent', 'archive', 'archives', 'tx', 'transmit'} for part in lexical.parts):
            return ''
        matches = set()
        for family, root in self._receiving:
            if canonical.is_relative_to(root):
                matches.add(family)
        matches &= {'varac_bbs', 'flmsg', 'flamp'}
        return next(iter(matches)) if len(matches) == 1 else ''


def intake_scope_from_settings(values, *, profiles=()):
    """Build only in a worker; saved roots are independent of Inbox scan origins."""
    values = dict(values or {})
    receive, exclude = [], []
    paths = values.get('message_paths') or {}
    if isinstance(paths, dict):
        receive.extend((family, str(paths[family])) for family in ('varac', 'flmsg', 'flamp') if paths.get(family))
    for family, key in (('flmsg', 'flmsg_message_path'), ('flamp', 'flamp_message_path'), ('varac_bbs', 'varac_incoming_path')):
        if values.get(key): receive.append((family, str(values[key])))
    excluded_keys = ('varac_bbs_dir', 'varac_bbs_path', 'varac_bbs_archive_dir', 'varac_archive_path',
                     'varac_outgoing_path', 'varac_outgoing_dir', 'varac_outbox_dir', 'varac_bbs_vault_managed_root',
                     'flamp_transmit_path', 'flamp_tx_path')
    for record in (values, *profiles):
        exclude.extend(str(record[key]) for key in excluded_keys if record.get(key))
    for record in profiles:
        if not bool(record.get('enabled', True)): continue
        for family, key in (('flmsg', 'flmsg_message_path'), ('flamp', 'flamp_message_path'), ('varac_bbs', 'varac_incoming_path')):
            if record.get(key): receive.append((family, str(record[key])))
    for record in values.get('varac_bbs_vault_locations_v1') or ():
        if isinstance(record, dict) and record.get('source_dir'): exclude.append(str(record['source_dir']))
    return BbsIntakeScope(tuple(sorted(set(receive))), tuple(sorted(set(exclude))))


def apply_linked_bbs_automation(db_path, records, *, intake_scope=None, legacy_rules=(),
                                legacy_locations=(), legacy_enabled=False, retry_missing=False, cancel_event=None):
    from freqinout.core import varac_bbs_automation as automation
    from freqinout.core.sqlite_utils import connect_sqlite
    from freqinout.core.varac_bbs_library_store import (list_bbs_locations, load_station_bbs_sweeper_rules,
        upsert_bbs_artifact_path, set_bbs_location_artifact, bbs_source_publication_suppressed)
    from freqinout.core.varac_bbs_sweeper import load_bbs_sweeper_rules, plan_bbs_sweeper_copies, bbs_sweeper_rules_to_data

    considered = planned = linked = skipped = changed = 0
    try:
        with automation._automation_lock(db_path), connect_sqlite(db_path) as conn:
            automation.ensure_automation_schema(conn)
            # Observe historical results but never resume a pending managed-copy
            # operation. Their files and receipts remain available for review.
            cursor_row = conn.execute("SELECT cursor FROM bbs_automation_progress WHERE name='link-reconcile'").fetchone()
            cursor = cursor_row[0] if cursor_row else ''
            operations = automation._operation_rows(conn, 'WHERE fingerprint>? ORDER BY fingerprint LIMIT ?', (cursor, automation.BATCH_SIZE))
            for op in operations:
                if op['delivery_mode'] == 'copy' and op['state'] in {'pending','paused','failed','missing'}:
                    if op['state'] != 'paused':
                        automation._state(conn, op['fingerprint'], 'paused', 'Historical managed copy retained for review; new sweeper deliveries use source links.')
                        changed += 1
                elif op['artifact_id'] and op['state'] in {'published','unavailable','source_changed','missing','replaced'}:
                    current = automation._current(conn, op)
                    if current != op['state']:
                        automation._state(conn, op['fingerprint'], current)
                        changed += 1
            conn.execute("INSERT OR REPLACE INTO bbs_automation_progress VALUES('link-reconcile','',?)", (operations[-1]['fingerprint'] if len(operations)==automation.BATCH_SIZE else '',))
            conn.commit()
            canonical = load_station_bbs_sweeper_rules(conn)
            rules = load_bbs_sweeper_rules(legacy_rules if canonical is None else canonical)
            locations = list_bbs_locations(conn, include_disabled=True)
            targets = {loc.location_id:loc for loc in locations if loc.enabled}
            enabled_row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_enabled'").fetchone()
            enabled = str(enabled_row[0]).lower() in {'1','true','yes','on'} if enabled_row else canonical is not None or legacy_enabled
            if not enabled or not targets or not any(rule.ready_to_apply for rule in rules):
                return automation.BbsAutomationRunResult(changed=changed)
            if intake_scope is None:
                return automation.BbsAutomationRunResult(changed=changed, error='BBS source links need a saved intake-folder snapshot; refresh to retry.')
            exclusions = [loc.source_dir for loc in locations if loc.source_dir]
            exclusions.extend(str(r[0]) for r in conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_managed_root'"))
            # The initializer records the original live folder independently of
            # a later saved profile projection; never intake that serving copy.
            for loc in locations:
                value = loc.metadata.get('initialized_from_live_bbs')
                if value: exclusions.append(str(value))
            initial_station = conn.execute("SELECT key,value FROM bbs_library_meta WHERE key IN ('station_enabled','station_managed_root') ORDER BY key").fetchall()
            revision = hashlib.sha256(json.dumps([bbs_sweeper_rules_to_data(rules),
                [(loc.location_id,loc.enabled,loc.source_dir) for loc in locations],
                intake_scope.receive_roots,intake_scope.excluded_roots,exclusions],sort_keys=True).encode()).hexdigest()
            scoped_intake = BbsIntakeScope(intake_scope.receive_roots, tuple((*intake_scope.excluded_roots, *exclusions)))
            candidates = []
            for record in records:
                if cancel_event is not None and cancel_event.is_set(): break
                if not isinstance(record, FileRecord): continue
                family = scoped_intake.eligible_family(record.path)
                if family: candidates.append((str(record.path),record,family))
            candidates.sort(key=lambda item:item[0])
            inventory = hashlib.sha256(json.dumps([revision,[(path,rec.size,rec.mtime) for path,rec,_ in candidates]],sort_keys=True).encode()).hexdigest()
            row = conn.execute("SELECT revision,cursor FROM bbs_automation_progress WHERE name='link-inventory'").fetchone()
            offset = int(row[1]) if row and row[0]==inventory else 0
            batch = candidates[offset:offset+automation.BATCH_SIZE]
            processed = 0
            for _,record,family in batch:
                if cancel_event is not None and cancel_event.is_set(): break
                processed += 1; considered += 1
                source = record.path.expanduser().absolute().resolve()
                try: version = _version(source)
                except (OSError,ValueError): continue
                text = automation._read_head(source)
                plans = plan_bbs_sweeper_copies(rules,[{'path':str(source),'source':family,
                    'sender':automation._sender_from_file(source,text),'subject':source.name,'body':text}],available_location_ids=targets)
                digest = None
                for plan in plans:
                    for target_id in plan.target_location_ids:
                        planned += 1
                        if target_id not in targets: continue
                        if bbs_source_publication_suppressed(conn,str(source),target_id):
                            skipped += 1; conn.commit(); continue
                        prior = automation._operation_rows(conn, "WHERE source_path=? AND target_location_id=? AND artifact_id<>''", (str(source),target_id))
                        if any(automation._current(conn,op) in {'published','suppressed'} for op in prior):
                            skipped += 1; conn.commit(); continue
                        key = hashlib.sha256(('link|'+str(source)+'|'+version+'|'+target_id).encode()).hexdigest()
                        old = automation._operation_rows(conn,'WHERE fingerprint=?',(key,))
                        if old and automation._current(conn,old[0]) in {'published','suppressed'}:
                            skipped += 1; conn.commit(); continue
                        conn.commit()  # Source bytes are never read under a DB write lock.
                        if digest is None:
                            digest = automation._digest(source)
                        if _version(source) != version: continue
                        conn.execute('BEGIN IMMEDIATE')
                        if target_id in plan.copy_once_location_ids:
                            from freqinout.core.varac_bbs_library_store import _expire_bbs_mappings
                            _expire_bbs_mappings(conn, location_id=target_id)
                            occupied = conn.execute('''SELECT a.source_path FROM bbs_location_artifacts la
                                JOIN bbs_artifacts a ON a.artifact_id=la.artifact_id
                                WHERE la.location_id=? AND la.publish_enabled=1 AND a.deleted=0
                                AND a.source_state='present' AND a.source_path<>? LIMIT 2001''',
                                (target_id, str(source))).fetchall()
                            if len(occupied) > 2000:
                                raise ValueError('Too many active files to check filename occupancy safely. Refine the destination.')
                            if any(Path(path).name.casefold() == source.name.casefold() for (path,) in occupied if path):
                                conn.commit(); skipped += 1; continue
                        # Identical served aliases cannot become another publication
                        # merely because their path/name changed. Keep source files
                        # intact; destination receipts also preserve removal/expiry.
                        duplicate = conn.execute(
                            "SELECT source_path,source_version FROM bbs_automation_operations WHERE target_location_id=? AND content_hash=? AND source_path<>? AND artifact_id<>''",
                            (target_id,digest,str(source))).fetchall()
                        if duplicate:
                            # A genuine original may have been renamed. Its inode
                            # survives the move, unlike a separately served copy.
                            moved_original = any(
                                json.loads(old_version)[:2] == json.loads(version)[:2]
                                and not Path(old_path).exists()
                                and not bbs_source_publication_suppressed(conn,old_path,target_id)
                                for old_path,old_version in duplicate)
                            if not moved_original:
                                conn.commit(); skipped += 1; continue
                        # A changed saved policy is handled by the next snapshot;
                        # do not commit an old rule/location assignment.
                        current_rules=load_station_bbs_sweeper_rules(conn)
                        current_locations=list_bbs_locations(conn,include_disabled=True)
                        if (conn.execute("SELECT key,value FROM bbs_library_meta WHERE key IN ('station_enabled','station_managed_root') ORDER BY key").fetchall() != initial_station or current_rules != canonical or
                            current_locations != locations):
                            conn.rollback(); return automation.BbsAutomationRunResult(considered=considered,planned=planned,linked=linked,changed=changed,skipped=skipped,more_work=True)
                        if bbs_source_publication_suppressed(conn,str(source),target_id):
                            conn.commit(); skipped += 1; continue
                        previous_metadata = conn.execute("SELECT metadata_json FROM bbs_artifacts WHERE source_path=?", (str(source),)).fetchone()
                        metadata = json.loads(previous_metadata[0]) if previous_metadata else {}
                        metadata.update(approved_source_version=version, approved_sha256=digest)
                        artifact = upsert_bbs_artifact_path(conn,source_path=source,source_kind='automation_link',source_id=key,
                            metadata=metadata)
                        conn.execute('UPDATE bbs_artifacts SET content_hash=? WHERE artifact_id=?',(digest,artifact))
                        set_bbs_location_artifact(conn,location_id=target_id,artifact_id=artifact,automatic=True)
                        if _version(source) != version:
                            conn.rollback(); continue
                        conn.execute('''INSERT INTO bbs_automation_operations(fingerprint,source_path,source_version,target_location_id,
                            target_dir,destination_path,staging_path,destination_version,content_hash,artifact_id,state,detail,revision,delivery_mode)
                            VALUES(?,?,?,?,?,?,'',?,?,?,'published','Original file linked; no managed copy created',?,'link')
                            ON CONFLICT(fingerprint) DO UPDATE SET artifact_id=excluded.artifact_id,state=excluded.state,
                            destination_version=excluded.destination_version,content_hash=excluded.content_hash''',
                            (key,str(source),version,target_id,targets[target_id].source_dir,str(source),version,digest,artifact,revision))
                        conn.commit(); linked += 1; changed += 1
            next_offset=offset+processed
            more=next_offset<len(candidates)
            conn.execute("INSERT OR REPLACE INTO bbs_automation_progress VALUES('link-inventory',?,?)",(inventory,str(next_offset if more else 0)))
            conn.commit()
            return automation.BbsAutomationRunResult(considered=considered,planned=planned,linked=linked,skipped=skipped,changed=changed,more_work=more)
    except Exception as exc:
        return automation.BbsAutomationRunResult(considered=considered,planned=planned,linked=linked,skipped=skipped,changed=changed,error=str(exc))
