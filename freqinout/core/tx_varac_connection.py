"""Worker-only, read-only VarAC connection evidence for one cluster member.

A reader belongs to one verified native process session. Recreate it when the
process identity changes or its freshness cannot be established. The first
poll normally establishes a boundary and returns unknown. Optional bounded
history recovery accepts positive matching connection events; empty history
never establishes idle.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import math
import sqlite3
import stat
import time


class ConnectionState(str, Enum):
    UNKNOWN = "unknown"
    OPEN = "open"
    CLOSED = "closed"


@dataclass(frozen=True)
class VaracConnectionEvidence:
    state: ConnectionState
    qso_guid: str = ""
    event_id: int = 0
    detail: str = ""
    diagnostic_code: str = ""


class VaracConnectionReader:
    """Observe new matching QSO events for a known VarAC instance.

    This reader does not establish whether VarAC is running or that its
    database writes are current. Callers must independently verify the native
    process, instance mapping and source freshness before granting authority.
    """

    _MAX_EVENTS = 256
    _MAX_ID_SPAN = 4096

    def __init__(self, path: str | Path, instance_id: int, instance_guid: str | None = None, *, recover_history: bool = False, process_started_at: float | None = None):
        if (type(instance_id) is not int or instance_id <= 0
                or (instance_guid is not None and (not isinstance(instance_guid, str) or not instance_guid.strip()))):
            raise ValueError("A positive instance ID and a valid GUID when supplied are required")
        self.path = Path(path).expanduser().absolute()
        self.instance_id = instance_id
        self.instance_guid = instance_guid.strip() if instance_guid is not None else None
        if process_started_at is not None and (type(process_started_at) not in (int, float)
                or not math.isfinite(process_started_at) or process_started_at <= 0):
            raise ValueError("A verified process start time must be finite and positive")
        self._process_started_at = process_started_at
        self._startup_boundary = None
        self._has_event_time = False
        self._recover_history = recover_history
        self._file_identity: tuple[int, int] | None = None
        self._cursor: int | None = None
        self._evidence = VaracConnectionEvidence(ConnectionState.UNKNOWN, detail="Awaiting connection evidence")
        self._peer = ""
        self._open_event: tuple[int, int, str, str, int] | None = None
        self._close_event: tuple[int, int, str, str, int] | None = None
        self._poisoned = False
        self._protected_qso_guid = ""
        self._protected_event = None
        self._archive_complete = not recover_history
        self._candidate_retry_after = 0.0
        self._replay_db = None
        self._replay_pending = False
        self._replay_version = None
        self._replay_position = 0

    @property
    def archive_complete(self) -> bool:
        """False means a failed archive read still needs bounded retry."""
        return self._archive_complete and not self._replay_pending and not self._poisoned

    @property
    def protected_qso_guid(self) -> str:
        """Positive unmatched OPEN retained through ambiguous observations."""
        return self._protected_qso_guid

    def _unknown(self, detail: str, diagnostic_code: str = "") -> VaracConnectionEvidence:
        self._evidence = VaracConnectionEvidence(ConnectionState.UNKNOWN, detail=detail, diagnostic_code=diagnostic_code)
        self._peer = ""
        self._open_event = None
        self._close_event = None
        return self._evidence

    def poll(self) -> VaracConnectionEvidence:
        """Read a bounded snapshot. All filesystem and database work is synchronous."""
        if self._replay_pending and time.monotonic() >= self._candidate_retry_after:
            return self._poll_recovery()
        rows = None
        positive_only = self._poisoned
        positive_candidate = None
        try:
            file = self.path.stat()
            if not stat.S_ISREG(file.st_mode):
                raise ValueError("VarAC database is not a regular file")
            identity = (file.st_dev, file.st_ino)
            if self._file_identity is not None and identity != self._file_identity:
                raise ValueError("VarAC database identity changed")
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                deadline = time.monotonic() + 0.2
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                instance = db.execute(
                    "SELECT guid, is_deleted FROM instance WHERE id = ?", (self.instance_id,),
                ).fetchone()
                guid = instance[0] if instance is not None else None
                if (not isinstance(guid, str) or not guid.strip() or instance[1] not in (0, False)
                        or (self.instance_guid is not None and guid != self.instance_guid)):
                    raise ValueError("VarAC instance identity is unavailable or changed")
                maximum = db.execute("SELECT COALESCE(MAX(id), 0) FROM datastream").fetchone()[0]
                if type(maximum) is not int or maximum < 0:
                    raise ValueError("Invalid VarAC event boundary")
                if self._startup_boundary is None:
                    self._startup_boundary = maximum
                    self._has_event_time = any(row[1] == "creation_time" for row in db.execute("PRAGMA table_info(datastream)"))
                if self._cursor is None:
                    rows = None
                    if self._recover_history:
                        # Recover positive same-instance state on CP restart.
                        # Empty/unmatched history remains UNKNOWN, never idle.
                        rows = list(reversed(db.execute(
                            "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream "
                            "WHERE id <= ? AND (instance_id = ? OR instance_id IS NULL) "
                            "AND (UPPER(entry) LIKE 'CONNECTED TO %' OR UPPER(entry) LIKE 'DISCONNECTED FROM %') "
                            f"{self._history_scope()} ORDER BY id DESC LIMIT ?", (maximum, self.instance_id, self._MAX_EVENTS + 1),
                        ).fetchall()))
                else:
                    if maximum < self._cursor:
                        raise ValueError("VarAC event history moved backwards")
                    if maximum - self._cursor > self._MAX_ID_SPAN:
                        positive_only = True
                    for observed in (self._open_event, self._close_event, self._protected_event):
                        if observed is not None:
                            current = db.execute(
                                "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream WHERE id = ?",
                                (observed[0],),
                            ).fetchone()
                            if current != observed:
                                raise ValueError("Previously observed VarAC connection event changed")
                    rows = list(reversed(db.execute(
                        "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream "
                        "WHERE id > ? AND id <= ? AND (instance_id = ? OR instance_id IS NULL) "
                        "AND (UPPER(entry) LIKE 'CONNECTED TO %' OR UPPER(entry) LIKE 'DISCONNECTED FROM %') "
                        f"{self._history_scope()} ORDER BY id DESC LIMIT ?",
                        (self._cursor, maximum, self.instance_id, self._MAX_EVENTS + 1),
                    ).fetchall()))
                if rows or not self._archive_complete and time.monotonic() >= self._candidate_retry_after:
                    # An older unmatched OPEN must not be hidden by many
                    # unrelated/NULL rows. Query positive evidence separately;
                    # a matching CLOSE removes only that QSO/peer candidate.
                    # This never establishes verified CLOSED, and shares the
                    # snapshot and 200ms SQLite progress-handler budget.
                    try:
                        positive_candidate = self._positive_candidate(db, maximum)
                        if positive_candidate is not None and positive_candidate[0] != positive_candidate[0].strip():
                            positive_candidate = None
                        self._archive_complete = True
                    except sqlite3.OperationalError as exc:
                        if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF != sqlite3.SQLITE_INTERRUPT:
                            raise
                        # Preserve the verified event boundary after a bounded
                        # candidate-query timeout. Retrying the entire archive
                        # every sample would turn startup uncertainty into CPU
                        # load. Later new events still add positive protection.
                        positive_only = True
                        self._archive_complete = False
                        self._candidate_retry_after = time.monotonic() + 5.0
                        positive_candidate = self._page_open_candidate(rows or ())
            after = self.path.stat()
            if (after.st_dev, after.st_ino) != identity:
                raise ValueError("VarAC database changed during observation")
            self._cursor = maximum
            self._file_identity = identity
            self.instance_guid = guid
            if rows is None:
                return self._unknown("Waiting for events after reader startup")
            if (positive_only or len(rows) > self._MAX_EVENTS) and self._recover_history and not self._poisoned:
                self._retain_positive_open(positive_candidate)
                self._replay_pending = True
                self._archive_complete = False
                return VaracConnectionEvidence(ConnectionState.UNKNOWN, detail="Reconciling VarAC connection history")
            if positive_only or len(rows) > self._MAX_EVENTS:
                self._poisoned = True
                self._retain_positive_open(positive_candidate)
                return self._unknown("VarAC connection history is incomplete or ambiguous")
            self._consume_events(rows)
            if self._replay_pending:
                return VaracConnectionEvidence(ConnectionState.UNKNOWN, detail="VarAC history retry pending")
            return self._evidence
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            self._archive_complete = False
            self._candidate_retry_after = time.monotonic() + 5.0
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT):
                return VaracConnectionEvidence(ConnectionState.UNKNOWN, detail="VarAC database read temporarily unavailable", diagnostic_code="database_unavailable")
            self._retain_positive_open(positive_candidate)
            self._poisoned = self._cursor is not None
            return self._unknown(str(exc) or "VarAC connection evidence is unavailable",
                                 "database_unavailable" if isinstance(exc, (OSError, sqlite3.Error)) else "")

    def _retain_positive_open(self, candidate) -> None:
        # Ambiguity cannot establish CLOSED. Preserve existing positive evidence
        # and add a separately verified unmatched OPEN, even outside the event
        # page. A missing candidate never clears an already protected QSO.
        if candidate is not None:
            self._protected_qso_guid = candidate[0]
            if len(candidate) == 5:
                self._protected_event = (candidate[1], candidate[2], candidate[0], candidate[3], candidate[4])


    def _page_open_candidate(self, rows):
        """Retain positive unmatched events already read if the archive query times out."""
        opens = {}
        for _event_id, instance_id, qso, entry, deleted in rows:
            if (type(instance_id) is not int or instance_id != self.instance_id or deleted not in (0, False)
                    or not isinstance(qso, str) or not qso or qso != qso.strip()):
                continue
            event = str(entry or "").strip().upper()
            if event.startswith("CONNECTED TO "):
                peer = event.removeprefix("CONNECTED TO ").partition(" ")[0]
                if peer:
                    opens[(qso, peer)] = (qso, _event_id, instance_id, entry, deleted)
            elif event.startswith("DISCONNECTED FROM "):
                peer = event.removeprefix("DISCONNECTED FROM ").partition(" ")[0]
                opens.pop((qso, peer), None)
        return next(reversed(opens.values())) if opens else None

    def _consume_events(self, rows):
        for event_id, instance_id, qso, entry, deleted in rows:
            if (type(instance_id) is not int or instance_id != self.instance_id
                    or deleted not in (0, False) or not isinstance(qso, str)
                    or not qso or qso != qso.strip()):
                raise ValueError("Unattributed or incomplete VarAC connection event")
            event = str(entry or "").strip().upper()
            if event.startswith("CONNECTED TO "):
                peer = event.removeprefix("CONNECTED TO ").partition(" ")[0]
                if not peer:
                    raise ValueError("VarAC connection peer is unavailable")
                if self._evidence.state is ConnectionState.OPEN:
                    if self._evidence.qso_guid != qso or self._peer != peer:
                        raise ValueError("Overlapping VarAC connections are ambiguous")
                    continue
                if self._evidence.state is ConnectionState.CLOSED and self._evidence.qso_guid == qso:
                    raise ValueError("Previously closed VarAC connection identity was reused")
                self._peer = peer
                self._protected_qso_guid = qso
                self._evidence = VaracConnectionEvidence(ConnectionState.OPEN, qso, event_id)
                self._open_event = (event_id, instance_id, qso, entry, deleted)
                self._close_event = None
            elif event.startswith("DISCONNECTED FROM "):
                peer = event.removeprefix("DISCONNECTED FROM ").partition(" ")[0]
                if self._evidence.state is ConnectionState.UNKNOWN:
                    # A link that predates this reader has no observed start.
                    continue
                if (self._evidence.state is ConnectionState.OPEN and self._evidence.qso_guid == qso
                        and self._peer == peer and event_id > self._evidence.event_id):
                    self._evidence = VaracConnectionEvidence(ConnectionState.CLOSED, qso, event_id)
                    self._protected_qso_guid = ""
                    if self._protected_event is not None and self._protected_event == self._open_event:
                        self._protected_event = None
                    self._peer = ""
                    self._close_event = (event_id, instance_id, qso, entry, deleted)
                else:
                    raise ValueError("VarAC disconnect does not match the observed connection")

    def _positive_candidate(self, db, maximum):
        return db.execute(f"""
                            SELECT d.qso_guid, d.id, d.instance_id, d.entry, d.is_deleted FROM datastream d
                            WHERE d.id <= ? AND d.instance_id = ? AND d.is_deleted = 0
                              {self._history_scope("d.")}
                              AND typeof(d.qso_guid) = 'text' AND length(d.qso_guid) > 0
                              AND d.qso_guid = trim(d.qso_guid)
                              AND upper(trim(d.entry)) LIKE 'CONNECTED TO %'
                              AND length(substr(trim(d.entry), 14, instr(substr(trim(d.entry), 14) || ' ', ' ') - 1)) > 0
                              AND NOT EXISTS (
                                SELECT 1 FROM datastream c
                                WHERE c.id > d.id AND c.id <= ? AND c.instance_id = d.instance_id
                                  {self._history_scope("c.")}
                                  AND c.qso_guid = d.qso_guid AND c.is_deleted = 0
                                  AND upper(trim(c.entry)) LIKE 'DISCONNECTED FROM %'
                                  AND upper(substr(trim(c.entry), 19,
                                    instr(substr(trim(c.entry), 19) || ' ', ' ') - 1)) =
                                    upper(substr(trim(d.entry), 14,
                                    instr(substr(trim(d.entry), 14) || ' ', ' ') - 1))
                              ) ORDER BY d.id DESC LIMIT 1
                        """, (maximum, self.instance_id, maximum)).fetchone()

    def close(self) -> None:
        """Release the autocommit witness; no read transaction survives a poll."""
        db = getattr(self, "_replay_db", None)
        self._replay_db = None
        self._replay_version = None
        if db is not None:
            db.close()

    def __del__(self):
        self.close()

    def _poll_recovery(self, *, max_pages=4) -> VaracConnectionEvidence:
        """Replay finite pages without treating volume as semantic ambiguity.

        The owner serializes polls. The witness is autocommit between polls;
        any intervening write invalidates partial coverage, even a mutation
        accompanying an append. Unrelated writers may delay verified closure.
        """
        deadline = time.monotonic() + 0.2
        retained = self._protected_qso_guid
        candidate = None
        try:
            file = self.path.stat()
            identity = (file.st_dev, file.st_ino)
            if not stat.S_ISREG(file.st_mode) or identity != self._file_identity:
                raise ValueError("VarAC database identity changed during reconciliation")
            if self._replay_db is None:
                self._replay_db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True,
                    timeout=0, isolation_level=None, check_same_thread=False)
                self._replay_db.execute("PRAGMA query_only=ON")
            db = self._replay_db
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            version = db.execute("PRAGMA data_version").fetchone()[0]
            db.execute("BEGIN")
            instance = db.execute("SELECT guid, is_deleted FROM instance WHERE id = ?", (self.instance_id,)).fetchone()
            if instance != (self.instance_guid, 0):
                raise ValueError("VarAC instance identity changed during reconciliation")
            maximum = db.execute("SELECT COALESCE(MAX(id), 0) FROM datastream").fetchone()[0]
            if type(maximum) is not int or maximum < self._cursor:
                raise ValueError("VarAC event history moved backwards")
            for observed in (self._open_event, self._close_event, self._protected_event):
                if observed is not None and db.execute(
                    "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream WHERE id = ?",
                    (observed[0],)).fetchone() != observed:
                    raise ValueError("Previously observed VarAC connection event changed")
            # Bounded newest-event observation cannot certify closure; it only
            # adds positive protection while the complete replay catches up.
            latest = db.execute(
                "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream "
                "WHERE id > ? AND id <= ? AND (instance_id = ? OR instance_id IS NULL) "
                "AND (UPPER(entry) LIKE 'CONNECTED TO %' OR UPPER(entry) LIKE 'DISCONNECTED FROM %') "
                f"{self._history_scope()} ORDER BY id DESC LIMIT ?",
                (max(0, maximum - self._MAX_ID_SPAN), maximum, self.instance_id, self._MAX_EVENTS)).fetchall()
            candidate = self._page_open_candidate(reversed(latest))
            self._retain_positive_open(candidate)
            if self._replay_version != version:
                self._replay_position = 0
                self._unknown("Reconciling VarAC connection history")
                self._replay_version = version
            for _ in range(max_pages):
                upper = min(maximum, self._replay_position + self._MAX_ID_SPAN)
                rows = db.execute(
                    "SELECT id, instance_id, qso_guid, entry, is_deleted FROM datastream "
                    "WHERE id > ? AND id <= ? AND (instance_id = ? OR instance_id IS NULL) "
                    "AND (UPPER(entry) LIKE 'CONNECTED TO %' OR UPPER(entry) LIKE 'DISCONNECTED FROM %') "
                    f"{self._history_scope()} ORDER BY id LIMIT ?",
                    (self._replay_position, upper, self.instance_id, self._MAX_EVENTS + 1)).fetchall()
                self._consume_events(rows[:self._MAX_EVENTS])
                self._replay_position = rows[self._MAX_EVENTS - 1][0] if len(rows) > self._MAX_EVENTS else upper
                if self._replay_position >= maximum or time.monotonic() >= deadline:
                    break
            db.execute("COMMIT")
            after = self.path.stat()
            if (after.st_dev, after.st_ino) != identity:
                raise ValueError("VarAC database changed during reconciliation")
            if db.execute("PRAGMA data_version").fetchone()[0] != version:
                self._replay_version = None
            elif self._replay_position >= maximum:
                self._cursor = maximum
                self._archive_complete = True
                self._replay_pending = False
                self.close()
                return self._evidence
            self._protected_qso_guid = self._protected_qso_guid or retained
            self._retain_positive_open(candidate)
            return VaracConnectionEvidence(ConnectionState.UNKNOWN, detail="Reconciling VarAC connection history")
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            self._protected_qso_guid = self._protected_qso_guid or retained
            self._retain_positive_open(candidate)
            self._archive_complete = False
            code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT):
                self._poisoned = True
                self._replay_pending = False
                self._unknown(str(exc) or "VarAC reconciliation failed")
            else:
                self._replay_version = None
                self._candidate_retry_after = time.monotonic() + 5.0
            self.close()
            return VaracConnectionEvidence(ConnectionState.UNKNOWN, detail=str(exc) or "VarAC reconciliation pending",
                                           diagnostic_code="database_unavailable" if isinstance(exc, (OSError, sqlite3.Error)) else "")
        finally:
            if self._replay_db is not None:
                self._replay_db.set_progress_handler(None, 0)
                if self._replay_db.in_transaction:
                    self._replay_db.rollback()

    def _history_scope(self, alias="") -> str:
        # Only positively dated startup history can predate the verified native
        # process. Missing/bad timestamps and every post-baseline event remain
        # eligible. Never use the local reader's start time as this boundary.
        if self._process_started_at is None or not self._has_event_time:
            return ""
        return (f"AND ({alias}id > {self._startup_boundary} OR "
                f"julianday({alias}creation_time) IS NULL OR "
                f"NOT (upper(trim({alias}creation_time)) GLOB '*Z' OR "
                f"trim({alias}creation_time) GLOB '*+??:??' OR trim({alias}creation_time) GLOB '*-??:??') OR "
                f"julianday({alias}creation_time) >= julianday({self._process_started_at!r}, 'unixepoch')) ")
