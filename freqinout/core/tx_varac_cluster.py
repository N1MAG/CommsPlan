"""Offline VarAC cluster-row lever for a caller-qualified local database.

A committed row and readback do not prove that VarAC has inhibited PTT. The
caller owns topology qualification, exclusive coordinator authority, durable
recovery records, timing, and operator-facing status. A prior record can be
reconciled only after the exact recorded row is observed clear.
"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Callable

from freqinout.core.tx_coordination import ProtectionReason

_REQUIRED = frozenset({'id', 'guid', 'name', 'comments', 'busy', 'busy_last_time',
                       'last_keepalive_time', 'creation_time', 'is_deleted',
                       'email_gateway_active', 'email_gateway_sender_node'})
_RADIO_METADATA = frozenset({'frequency', 'band', 'mode'})


class VaracClusterError(RuntimeError):
    pass


class _VaracAuthorityChanged(VaracClusterError):
    """The cluster transaction was stopped before commit."""


@dataclass(frozen=True)
class DatabaseBinding:
    path: Path
    device: int
    inode: int
    schema_signature: str
    radio_metadata: bool


class VaracRecoveryJournal:
    """Durable evidence for one domain. A record never grants write authority."""

    def __init__(self, path: Path, *, timeout: float = 0.25) -> None:
        self.path = Path(path).resolve()
        self.timeout = timeout

    def record(
        self, binding: DatabaseBinding, guid: str, marker: str, operation: str, state: str,
        *, cluster_connection: sqlite3.Connection | None = None,
    ) -> None:
        if self.path == binding.path or (
                self.path.exists() and self.path.samefile(binding.path)):
            raise VaracClusterError("VarAC recovery journal must be a separate database")
        with closing(sqlite3.connect(self.path, timeout=self.timeout)) as conn, conn:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("""CREATE TABLE IF NOT EXISTS varac_hold_recovery (
                path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                schema_signature TEXT NOT NULL, guid TEXT NOT NULL, marker TEXT NOT NULL,
                operation TEXT NOT NULL, state TEXT NOT NULL
            )""")
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT device,inode,schema_signature,guid,marker,state "
                "FROM varac_hold_recovery WHERE path=?", (str(binding.path),),
            ).fetchone()
            if old is not None and old[3:5] != (guid, marker) and old[5] != "released":
                if (cluster_connection is None or not cluster_connection.in_transaction
                        or old[:3] != (binding.device, binding.inode, binding.schema_signature)):
                    raise _VaracAuthorityChanged("Another VarAC hold has an unresolved recovery record")
                previous_guid, previous_marker = old[3:5]
                rows = cluster_connection.execute(
                    "SELECT name,comments,busy,is_deleted FROM instance WHERE guid=?", (previous_guid,),
                ).fetchall()
                if rows != [(f"CommsPlan {previous_guid}", previous_marker, 0, 0)]:
                    raise _VaracAuthorityChanged("Another VarAC hold has an unresolved recovery record")
            conn.execute("""INSERT OR REPLACE INTO varac_hold_recovery
                (path,device,inode,schema_signature,guid,marker,operation,state)
                VALUES (?,?,?,?,?,?,?,?)""",
                (str(binding.path), binding.device, binding.inode, binding.schema_signature,
                 guid, marker, operation, state),
            )


def _schema(conn: sqlite3.Connection) -> tuple[str, bool]:
    rows = conn.execute('PRAGMA table_info(instance)').fetchall()
    fields = frozenset(str(row[1]) for row in rows)
    if fields not in (_REQUIRED, _REQUIRED | _RADIO_METADATA):
        raise VaracClusterError('Unsupported VarAC instance schema')
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='instance'").fetchone()
    if not sql or not sql[0]:
        raise VaracClusterError('Missing VarAC instance schema')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='instance'").fetchone():
        raise VaracClusterError('Unqualified VarAC instance trigger')
    signature = hashlib.sha256(repr((sql[0], rows)).encode()).hexdigest()
    return signature, _RADIO_METADATA <= fields


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f')[:23] + '0000Z'


class VaracClusterLever:
    """One explicit, per-session member; never adopts a pre-existing row."""

    def __init__(self, db_path: str | Path, backup_path: str | Path, *, qualified: bool,
                 guid: str | None = None, timeout: float = 0.25,
                 journal: VaracRecoveryJournal | None = None,
                 max_native_members: int | None = None, prepare_on_acquire: bool = False):
        if not qualified:
            raise VaracClusterError('Explicit VarAC topology qualification required')
        if not math.isfinite(timeout) or not 0 < timeout <= 2:
            raise ValueError('timeout must be positive and at most two seconds')
        self.path = Path(db_path).resolve(strict=True)
        self.backup_path = Path(backup_path).resolve(strict=False)
        if self.path == self.backup_path:
            raise VaracClusterError('Backup must be separate from live database')
        self.guid = str(uuid.UUID(guid)) if guid else str(uuid.uuid4())
        self.marker = 'CommsPlan TX Coordination ' + str(uuid.uuid4())
        self.name = 'CommsPlan ' + self.guid
        self.timeout = timeout
        self._journal = journal
        self._max_native_members = max_native_members
        self._prepare_on_acquire = prepare_on_acquire
        self.binding: DatabaseBinding | None = None
        self.owned = False
        self._created = False
        self.unresolved = False

    def _identity(self) -> tuple[int, int]:
        st = self.path.stat()
        return st.st_dev, st.st_ino

    def _connect(self) -> sqlite3.Connection:
        # as_uri percent-encodes spaces and special characters, mode=rw never creates.
        return sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=self.timeout)

    def _validate(self, conn: sqlite3.Connection) -> None:
        if self.binding is None or self._identity() != (self.binding.device, self.binding.inode):
            raise VaracClusterError('VarAC database identity changed')
        try:
            schema = _schema(conn)
        except VaracClusterError as exc:
            raise VaracClusterError('VarAC database schema changed') from exc
        if schema != (self.binding.schema_signature, self.binding.radio_metadata):
            raise VaracClusterError('VarAC database schema changed')

    def prepare(self) -> DatabaseBinding:
        if self.binding is not None:
            raise VaracClusterError('Already prepared')
        identity = self._identity()
        with closing(self._connect()) as source:
            signature = _schema(source)
            if source.execute('SELECT 1 FROM instance WHERE guid=? LIMIT 1', (self.guid,)).fetchone():
                raise VaracClusterError('VarAC member GUID already exists')
            # Exclusive creation prevents overwriting a prior backup or following a symlink.
            fd = os.open(self.backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            try:
                with closing(sqlite3.connect(self.backup_path)) as backup:
                    deadline = time.monotonic() + self.timeout
                    def check_backup_progress(_status, _remaining, _total):
                        if time.monotonic() > deadline:
                            raise VaracClusterError('VarAC backup timed out')
                    source.backup(backup, pages=256, progress=check_backup_progress, sleep=0.01)
                    result = backup.execute('PRAGMA integrity_check').fetchone()
                    if not result or result[0] != 'ok' or _schema(backup) != signature:
                        raise VaracClusterError('VarAC backup verification failed')
                if self._identity() != identity or _schema(source) != signature:
                    raise VaracClusterError('VarAC database changed during backup')
            except Exception:
                self.backup_path.unlink(missing_ok=True)
                raise
        self.binding = DatabaseBinding(self.path, *identity, *signature)
        return self.binding

    def _change(self, operation: str, authorized: Callable[[], bool] | None) -> None:
        if self.unresolved:
            raise VaracClusterError('Unresolved prior write requires external reconciliation')
        if operation == 'acquire' and self.owned:
            raise VaracClusterError('Member already held')
        if operation != 'acquire' and not self.owned:
            raise VaracClusterError('No confirmed owned hold')
        commit_attempted = False
        try:
            with closing(self._connect()) as conn:
                self._validate(conn)
                conn.execute('BEGIN IMMEDIATE')
                self._validate(conn)
                if operation != "release" and self._max_native_members is not None:
                    self._check_native_peers(conn)
                rows = conn.execute(
                    'SELECT id,name,comments,busy,is_deleted FROM instance WHERE guid=?', (self.guid,),
                ).fetchall()
                if operation == 'acquire':
                    stamp = _stamp()
                    if rows:
                        if (not self._created or len(rows) != 1
                                or rows[0][1:] != (self.name, self.marker, 0, 0)):
                            raise VaracClusterError('VarAC member GUID collision')
                        conn.execute('UPDATE instance SET busy=1,busy_last_time=?,last_keepalive_time=? WHERE id=?',
                                     (stamp, stamp, rows[0][0]))
                    else:
                        if self._created:
                            raise VaracClusterError('Owned VarAC row is missing')
                        columns = ('guid,name,comments,busy,busy_last_time,last_keepalive_time,'
                                   'creation_time,is_deleted,email_gateway_active,email_gateway_sender_node')
                        values = '?,?,?,1,?,?,?,0,0,0'
                        if self.binding.radio_metadata:
                            columns += ',frequency,band,mode'
                            values += ",0,'','VARA'"
                        conn.execute(f'INSERT INTO instance ({columns}) VALUES ({values})',
                                     (self.guid, self.name, self.marker, stamp, stamp, stamp))
                    expected = 1
                else:
                    if len(rows) != 1 or rows[0][1:3] != (self.name, self.marker) or rows[0][4] != 0:
                        raise VaracClusterError('Owned VarAC row is missing or changed')
                    if operation == 'release' and rows[0][3] == 0:
                        if authorized is not None and not authorized():
                            raise _VaracAuthorityChanged("VarAC hold authority changed before commit")
                        self._validate(conn)
                        if self._journal is not None:
                            self._journal.record(self.binding, self.guid, self.marker, operation, "released")
                        self.owned = False
                        return
                    if rows[0][3] != 1:
                        raise VaracClusterError('Owned VarAC row is missing, changed or not busy')
                    expected = 0 if operation == 'release' else 1
                    stamp = _stamp()
                    conn.execute('UPDATE instance SET busy=?,busy_last_time=?,last_keepalive_time=? WHERE id=?',
                                 (expected, stamp, stamp, rows[0][0]))
                self._validate(conn)
                if authorized is not None and not authorized():
                    raise _VaracAuthorityChanged("VarAC hold authority changed before commit")
                if self._journal is not None:
                    self._journal.record(self.binding, self.guid, self.marker, operation, "pending",
                                         cluster_connection=conn)
                    if authorized is not None and not authorized():
                        conn.rollback()
                        self._journal.record(
                            self.binding, self.guid, self.marker, operation, "held" if self.owned else "released",
                        )
                        raise _VaracAuthorityChanged("VarAC hold authority changed before commit")
                commit_attempted = True
                conn.commit()
                self._validate(conn)
                rows = conn.execute('SELECT name,comments,busy,busy_last_time,last_keepalive_time,is_deleted FROM instance WHERE guid=?', (self.guid,)).fetchall()
                if rows != [(self.name, self.marker, expected, stamp, stamp, 0)]:
                    raise VaracClusterError('VarAC row readback did not match')
                if self._journal is not None:
                    self._journal.record(
                        self.binding, self.guid, self.marker, operation, "held" if expected else "released",
                    )
        except Exception as exc:
            if commit_attempted:
                self.unresolved = True
            if isinstance(exc, VaracClusterError):
                raise
            raise VaracClusterError(f'VarAC {operation} failed: {exc}') from exc
        if operation == 'acquire':
            self._created = True
        self.owned = operation != 'release'

    def _check_native_peers(self, conn: sqlite3.Connection) -> None:
        now = datetime.now(timezone.utc)
        native = 0
        for guid, name, comments, busy, stamp in conn.execute(
            "SELECT guid,name,comments,busy,last_keepalive_time FROM instance WHERE is_deleted=0",
        ):
            if guid == self.guid:
                continue
            try:
                age = (now - datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))).total_seconds()
            except (ValueError, TypeError):
                continue
            if age < -5:
                raise VaracClusterError("VarAC cluster clock is ahead of this station")
            if age >= 30:
                continue
            synthetic = (
                str(name or "").strip().casefold() == "arbiter"
                or str(comments or "").startswith("CommsPlan TX Coordination ")
            )
            if synthetic:
                if busy != 0:
                    raise _VaracAuthorityChanged("Another coordinator has a live VarAC hold")
            else:
                native += 1
                if busy != 0:
                    raise _VaracAuthorityChanged("A VarAC cluster member is busy")
        if native != self._max_native_members:
            raise _VaracAuthorityChanged("Fresh VarAC cluster members do not match the CommsPlan configuration")

    def acquire(self, *, authorized: Callable[[], bool] | None = None) -> None:
        if self._prepare_on_acquire and self.binding is None:
            self.prepare()
        self._change('acquire', authorized)

    def renew(self, *, authorized: Callable[[], bool] | None = None) -> None:
        self._change('renew', authorized)

    def release(self, *, authorized: Callable[[], bool] | None = None) -> None:
        self._change('release', authorized)


class VaracHoldState(str, Enum):
    IDLE = "idle"
    ROW_CONFIRMED = "row_confirmed"
    WAITING = "waiting"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class VaracHoldStatus:
    state: VaracHoldState
    detail: str = ""
    refresh_due: float | None = None


class VaracClusterHold:
    """Timed best-effort coordination for one qualified SQLite binding.

    A confirmed row means the request is in the database. This class has
    no evidence that native VarAC processed the row or inhibited key-up.
    """

    def __init__(
        self, lever: VaracClusterLever, *, refresh_interval: float,
        aging_limit: float, settle_interval: float = 0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (not math.isfinite(refresh_interval) or not math.isfinite(aging_limit)
                or not 0 < refresh_interval < aging_limit):
            raise ValueError("VarAC requires qualified renewal and aging bounds")
        self._lever = lever
        self._refresh = refresh_interval
        self._aging = aging_limit
        self._clock = clock
        self._confirmed_at: float | None = None
        self._settle_interval = settle_interval
        self._settle_until = 0.0
        self._failure = ""

    @property
    def release_pending(self) -> bool:
        return self._confirmed_at is not None or self._lever.unresolved

    @property
    def settled(self) -> bool:
        return self._confirmed_at is not None and self._clock() >= self._settle_until

    def reconcile(
        self, reasons: frozenset[ProtectionReason] | None, *,
        may_hold: Callable[[], bool], may_release: Callable[[], bool],
    ) -> VaracHoldStatus:
        now = self._clock()
        if self._confirmed_at is not None and now - self._confirmed_at >= self._aging:
            self._failure = "VarAC cluster lock may have aged out"
        if self._failure and not (
            reasons == frozenset() and self._lever.owned and not self._lever.unresolved
        ):
            return VaracHoldStatus(VaracHoldState.UNKNOWN, self._failure)
        if reasons is None:
            return VaracHoldStatus(VaracHoldState.UNKNOWN, "VarAC protection reasons are unavailable")
        try:
            if reasons:
                if not may_hold():
                    return VaracHoldStatus(VaracHoldState.WAITING, "VarAC hold authority is unavailable")
                if self._confirmed_at is None:
                    self._lever.acquire(authorized=may_hold)
                    self._confirmed_at = now
                    self._settle_until = self._clock() + self._settle_interval
                elif now >= self._confirmed_at + self._refresh:
                    self._lever.renew(authorized=may_hold)
                    self._confirmed_at = now
                return VaracHoldStatus(
                    VaracHoldState.ROW_CONFIRMED, refresh_due=self._confirmed_at + self._refresh,
                )
            if self._confirmed_at is not None:
                if not may_release():
                    return VaracHoldStatus(VaracHoldState.WAITING, "Waiting to release the VarAC row")
                self._lever.release(authorized=may_release)
                self._confirmed_at = None
                self._failure = ""
            return VaracHoldStatus(VaracHoldState.IDLE)
        except _VaracAuthorityChanged as exc:
            return VaracHoldStatus(VaracHoldState.WAITING, str(exc))
        except (OSError, sqlite3.Error, VaracClusterError) as exc:
            self._failure = str(exc)
            return VaracHoldStatus(VaracHoldState.UNKNOWN, self._failure)


class SharedVaracClusterHold:
    """Serialize one database owner and combine live requests from its radios."""

    def __init__(self, hold: VaracClusterHold, *, topology: tuple) -> None:
        self._hold = hold
        self.topology = topology
        self._lock = Lock()
        self._requests = {}
        # Registration is owned by the desktop lifecycle. Never make Qt wait
        # for the I/O lock while a peer checks native state.
        self._members = frozenset()

    def attach(self):
        member = _VaracClusterContribution(self)
        self._members |= {member}
        return member

    def detach(self, member) -> bool:
        self._members -= {member}
        return not self._members

    def reconcile(self, member, current_reasons, *, hold_ready, release_ready):
        with self._lock:
            members = self._members
            if member not in members:
                return VaracHoldStatus(VaracHoldState.UNKNOWN, "VarAC cluster binding changed")
            self._requests = {peer: request for peer, request in self._requests.items() if peer in members}
            self._requests[member] = current_reasons

            def current():
                return {peer: read() for peer, read in self._requests.items()}

            def union(requests):
                return frozenset(reason for request in requests.values() for reason in request or ())

            def clear(requests):
                return len(requests) == len(members) and all(request == frozenset() for request in requests.values())

            requests = current()
            reasons = requests[member]
            combined = union(requests)
            status = self._hold.reconcile(
                combined if combined or clear(requests) else None,
                may_hold=lambda: hold_ready() and self._members == members and bool(union(current())),
                may_release=lambda: release_ready() and self._members == members and clear(current()),
            )
            member.release_pending = self._hold.release_pending and (not combined or bool(reasons))
            member.settled = self._hold.settled
            if reasons == frozenset() and combined and status.state is VaracHoldState.ROW_CONFIRMED:
                return VaracHoldStatus(VaracHoldState.IDLE, "Another radio owns the cluster hold")
            return status


class _VaracClusterContribution:
    def __init__(self, owner: SharedVaracClusterHold) -> None:
        self.owner = owner
        self.release_pending = False
        self.settled = False

    def reconcile(self, current_reasons, *, hold_ready, release_ready):
        return self.owner.reconcile(self, current_reasons, hold_ready=hold_ready, release_ready=release_ready)
