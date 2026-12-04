"""Detached, read-only SOP context for the HF Daily workspace."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from urllib.parse import quote

from freqinout.core.sop_manager import SOPManager


@dataclass(frozen=True)
class DailyWorkspaceSOPSnapshot:
    nets_identity: tuple[str, int, int]
    profile_identity: tuple[str, int, int]
    profiles_json: str
    full_profiles_json: str
    conflicts_json: str
    conditions_json: str
    policies_json: str
    upcoming_json: str


def _encode(value):
    if isinstance(value, datetime):
        return {"__daily_sop_datetime__": value.isoformat()}
    raise TypeError(f"Unsupported snapshot value: {type(value).__name__}")


def decode_snapshot_json(value):
    def restore(obj):
        if set(obj) == {"__daily_sop_datetime__"}:
            return datetime.fromisoformat(obj["__daily_sop_datetime__"])
        return obj
    return json.loads(value, object_hook=restore)


def _identity(path):
    path = Path(path).resolve(strict=True)
    stat = path.stat()
    if not path.is_file():
        raise ValueError(f"Not a database file: {path}")
    return (str(path), stat.st_dev, stat.st_ino)


def _readonly(path):
    conn = sqlite3.connect(f"file:{quote(str(path), safe='/')}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


class _DetachedSettings:
    def __init__(self, values, path):
        self._data = json.loads(json.dumps(values))
        self._config_path = path

    def get(self, key, default=None):
        return self._data.get(key, default)

    def all(self):
        return json.loads(json.dumps(self._data))


class _ReadLease:
    """Borrow a pinned connection without allowing a nested close or commit."""
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, parameters=()):
        command = sql.lstrip().upper()
        if not (command.split(None, 1)[0] == 'SELECT' or command.startswith('PRAGMA TABLE_INFO(')):
            raise sqlite3.OperationalError('Only read statements are allowed')
        return self._conn.execute(sql, parameters)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _ReadOnlySOPManager(SOPManager):
    """Canonical read algorithms with both database connections fenced read-only."""
    def __init__(self, nets_path, primary_path, settings, *, nets_conn=None, primary_conn=None):
        self.db_path = Path(nets_path)
        self.settings = _DetachedSettings(settings, primary_path)
        self._active_hf_conflicts_cache = None
        self._active_hf_conflicts_cache_monotonic = 0.0
        self._active_hf_conflicts_cache_ttl_seconds = 3.0
        self._nets_conn = nets_conn
        self._primary_conn = primary_conn

    def _connect(self):
        return _ReadLease(self._nets_conn) if self._nets_conn is not None else _readonly(self.db_path)

    def _schedule_rows(self, *, source, group=None):
        if source not in {"daily", "net"}:
            raise ValueError("Unknown schedule source")
        table = "daily_schedule_tab" if source == "daily" else "net_schedule_tab"
        pinned = self._primary_conn if source == "daily" else self._nets_conn
        conn = _ReadLease(pinned) if pinned is not None else _readonly(self._settings_db_path() if source == "daily" else self.db_path)
        try:
            cols = {str(row[1]).lower() for row in conn.execute(f"PRAGMA table_info({table})")}
            if not cols or not {"day_utc", "start_utc", "end_utc"}.issubset(cols):
                return []
            group_col = "group_name" if "group_name" in cols else "group" if "group" in cols else None
            if group is not None and not group_col:
                return []
            name = "net_name" if source == "net" and "net_name" in cols else "group_name" if "group_name" in cols else None
            def expr(column, fallback):
                return f"COALESCE({column}, {fallback})" if column in cols else fallback
            columns = ["day_utc", "start_utc", "end_utc", expr("recurrence", "'Weekly'"),
                       expr("month_weeks", "''"), expr("biweekly_offset_weeks", "0"),
                       expr("band", "''"), expr("frequency", "''"),
                       f"COALESCE({name}, '')" if name else "''",
                       f"COALESCE({group_col}, '')" if group_col else "''"]
            sql = f"SELECT {', '.join(columns)} FROM {table}"
            params = ()
            if group is not None:
                sql += f" WHERE UPPER(COALESCE({group_col}, '')) = ?"
                params = (group,)
            result = []
            for row in conn.execute(sql, params):
                item = {"day_utc": str(row[0] or "ALL"), "start_utc": self._normalize_hhmm(row[1] or "00:00"),
                    "end_utc": self._normalize_hhmm(row[2] or "23:59"), "recurrence": self._normalize_recurrence(row[3]),
                    "month_weeks": self._normalize_month_weeks(row[4]), "biweekly_offset_weeks": int(row[5] or 0),
                    "band": str(row[6] or "").strip().upper(), "frequency": self._normalize_frequency(row[7]),
                    "name": str(row[8] or "").strip(), "source": source}
                if group is None:
                    item["group_name"] = str(row[9] or "").strip().upper()
                result.append(item)
            return result
        finally:
            conn.close()

    def _load_group_schedule_rows(self, *, operating_group, source):
        group = str(operating_group or "").strip().upper()
        return self._schedule_rows(source=source, group=group) if group else []

    def _load_all_schedule_rows(self, *, source):
        return self._schedule_rows(source=source)


def read_daily_workspace_sop_snapshot(nets_path, primary_settings_path, settings):
    nets_identity = _identity(nets_path)
    profile_identity = _identity(primary_settings_path)
    with closing(_readonly(nets_identity[0])) as nets_conn, closing(_readonly(profile_identity[0])) as primary_conn:
        connections = (nets_conn, primary_conn)
        versions = tuple(conn.execute("PRAGMA data_version").fetchone()[0] for conn in connections)
        try:
            # Establish both snapshots before running any SOP algorithm.
            for conn in connections:
                conn.execute("BEGIN")
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            manager = _ReadOnlySOPManager(nets_identity[0], profile_identity[0], settings,
                                          nets_conn=nets_conn, primary_conn=primary_conn)
            tables = {row[0] for row in nets_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"sop_profiles", "sop_actions", "sop_action_state", "sop_schedule_layer"}
            missing = required - tables
            if missing:
                raise sqlite3.DatabaseError(f"Missing SOP schema: {', '.join(sorted(missing))}")
            profiles = manager.list_profiles_with_category()
            full = {}
            for profile in profiles:
                ident = int(profile["id"])
                value = manager.get_profile(ident)
                if value is None:
                    raise RuntimeError(f"SOP profile {ident} changed while reading")
                full[ident] = value
            conflicts = manager.collect_active_hf_conflicts(force_refresh=True, include_details=True, include_suggestions=False)
            conditions = manager._condition_level_map()
            policies = manager.list_net_sop_conflict_policies(active_only=True)
            upcoming = manager.build_upcoming_actions(horizon_hours=24, only_active=True)
        finally:
            for conn in connections:
                if conn.in_transaction:
                    conn.rollback()
        after_versions = tuple(conn.execute("PRAGMA data_version").fetchone()[0] for conn in connections)
        if (after_versions != versions or _identity(nets_path) != nets_identity
                or _identity(primary_settings_path) != profile_identity):
            raise RuntimeError("Database changed while loading SOP context")
    dump = lambda value: json.dumps(value, default=_encode, sort_keys=True)
    return DailyWorkspaceSOPSnapshot(nets_identity, profile_identity, dump(profiles), dump(full), dump(conflicts),
                                     dump(conditions), dump(policies), dump(upcoming))
