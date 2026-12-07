"""Detached, transaction-coherent reads/actions for the Local Nets workspace.

No Qt/settings/radio ownership lives here. Existing stores and recurrence rules
remain authoritative; connection leases keep their reads on one SQLite snapshot.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from freqinout.core.local_net_models import LocalNetSchedule, LocalNetOccurrence, LocalNetSummary
from freqinout.core.local_net_recurrence import project_occurrences
from freqinout.core.local_net_service import resource_statuses, LocalNetResourceStatus
from freqinout.core.local_net_store import LocalNetStore, MAX_LOCAL_NET_SCHEDULES
from freqinout.core.resource_catalog_store import ResourceCatalogStore
from freqinout.core.resource_catalog_models import CatalogSource, FrequencyResource, NetDirectoryEntry, NetDirectorySession
from freqinout.core.sqlite_utils import connect_sqlite_readonly, connect_sqlite_runtime_write, table_exists


@dataclass(frozen=True)
class LocalWorkspaceQuery:
    search: str = ''
    group: str | None = None
    service: str | None = None
    enabled: bool | None = None
    needs_review: bool = False
    focus_key: str = ''


@dataclass(frozen=True)
class LocalWorkspaceRow:
    schedule: LocalNetSchedule
    occurrence: LocalNetOccurrence | None
    frequency: FrequencyResource | None
    resource_status: LocalNetResourceStatus
    candidates: tuple[LocalNetOccurrence, ...]


@dataclass(frozen=True)
class LocalWorkspaceSnapshot:
    rows: tuple[LocalWorkspaceRow, ...]
    all_schedules: tuple[LocalNetSchedule, ...]
    summary: LocalNetSummary
    attention: int
    captured_utc: datetime
    profile_identity: tuple[str, int, int]
    query: LocalWorkspaceQuery


def profile_identity(path: str | Path) -> tuple[str, int, int]:
    value = Path(path).resolve()
    info = value.stat()
    return str(value), info.st_dev, info.st_ino


class _ConnectionLease:
    def __init__(self, connection):
        self.connection = connection

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def close(self):
        pass  # The owning snapshot/action closes the connection once.


class _LocalConnectionStore(LocalNetStore):
    def __init__(self, path, connection, *, writable=False):
        super().__init__(path)
        self._connection = connection
        self._lease = _ConnectionLease(connection)
        self._writable = writable

    def _read(self):
        return self._lease if table_exists(self._connection, 'local_net_schedules') else None

    @contextmanager
    def _write(self):
        if not self._writable:
            raise RuntimeError('Workspace snapshots cannot write Local Nets')
        yield self._connection


class _CatalogConnectionStore(ResourceCatalogStore):
    def __init__(self, path, connection, *, writable=False):
        super().__init__(path)
        self._connection = connection
        self._lease = _ConnectionLease(connection)
        self._writable = writable

    def _read_connection(self):
        return self._lease

    @contextmanager
    def _write(self):
        if not self._writable:
            raise RuntimeError('Workspace snapshots cannot write catalog resources')
        yield self._connection


def prepare_local_net_workspace(path: str | Path, query: LocalWorkspaceQuery,
                                now_utc: datetime | None = None) -> LocalWorkspaceSnapshot:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    identity = profile_identity(path)
    conn = connect_sqlite_readonly(path, row_factory=sqlite3.Row)
    try:
        conn.execute('BEGIN')
        if not table_exists(conn, 'local_net_schedules'):
            raise RuntimeError('Local Net data is not initialized; retry after startup completes.')
        store, catalog = _LocalConnectionStore(path, conn), _CatalogConnectionStore(path, conn)
        all_schedules = store.list_schedules(limit=MAX_LOCAL_NET_SCHEDULES)
        statuses = resource_statuses(catalog, all_schedules)
        focus = next((r for r in all_schedules if r.local_net_schedule_key == query.focus_key), None)
        if query.focus_key and focus is None:
            raise ValueError('The requested Local Net is no longer available. Refresh to review current reminders.')
        if focus is not None:
            query = LocalWorkspaceQuery(search=focus.name, focus_key=query.focus_key)
        rows = store.list_schedules(search=query.search,
            operating_group_key=None if query.group == '__unassigned__' else query.group,
            service=query.service, enabled=query.enabled,
            limit=MAX_LOCAL_NET_SCHEDULES if query.group == '__unassigned__' or query.needs_review else 200)
        if query.group == '__unassigned__':
            rows = tuple(r for r in rows if not r.operating_group_key)
        if query.needs_review:
            rows = tuple(r for r in rows if statuses[r.local_net_schedule_key].state
                         in {'missing', 'retired', 'update_available'})
        rows = rows[:200]
        if focus is not None and not any(r.local_net_schedule_key == query.focus_key for r in rows):
            rows = (*rows[:199], focus)
        summary = store.summary(now, horizon_days=30)
        frequencies = catalog.frequencies_by_keys(r.frequency_resource_key for r in rows if r.frequency_resource_key)
        projected = {r.local_net_schedule_key: project_occurrences(r, now - timedelta(minutes=r.reminder_minutes),
            horizon_days=2, limit=10) for r in rows if r.enabled}
        occurrence_state = store._occurrence_state(o.occurrence_key for values in projected.values() for o in values)
        rendered = tuple(LocalWorkspaceRow(r, summary.by_schedule.get(r.local_net_schedule_key),
            frequencies.get(r.frequency_resource_key or ''), statuses[r.local_net_schedule_key],
            tuple(o for o in projected.get(r.local_net_schedule_key, ())
                  if occurrence_state.get(o.occurrence_key, ('', None))[0] != 'dismissed')) for r in rows)
        attention = sum(s.state in {'missing', 'retired', 'update_available'} for s in statuses.values())
        if profile_identity(path) != identity:
            raise RuntimeError('The profile changed while loading reminders. Refresh to use the current profile.')
        return LocalWorkspaceSnapshot(rendered, all_schedules, summary, attention, now, identity, query)
    finally:
        conn.close()


def schedule_revision(schedule: LocalNetSchedule) -> tuple:
    from dataclasses import fields
    return tuple(getattr(schedule, f.name) for f in fields(schedule)
                 if f.name not in {'next_occurrence_utc', 'created_utc', 'updated_utc'})


@dataclass(frozen=True)
class PreparedLocalEditor:
    """Bounded catalog context, prepared before showing the editable form."""
    schedule: LocalNetSchedule | None
    profile_identity: tuple[str, int, int]
    sessions: tuple[NetDirectorySession, ...]
    entries: tuple[NetDirectoryEntry, ...]
    frequencies: tuple[FrequencyResource, ...]
    group_links: tuple[tuple[str, tuple[tuple[str, str | None], ...]], ...]
    sources: tuple[CatalogSource, ...] = ()

    def get_session(self, key):
        return next((row for row in self.sessions if row.net_session_key == key), None)

    def get_net_entry(self, key):
        return next((row for row in self.entries if row.net_entry_key == key), None)

    def get_frequency(self, key):
        return next((row for row in self.frequencies if row.frequency_resource_key == key), None)

    def net_entry_group_links(self, key):
        return next((links for entry, links in self.group_links if entry == key), ())

    def get_source(self, key):
        return next((row for row in self.sources if row.source_key == key), None)


def prepare_local_net_editor(path: str | Path, schedule_key: str = '',
                             expected: LocalNetSchedule | None = None,
                             frequency_key: str = '', session_key: str = '') -> PreparedLocalEditor:
    identity = profile_identity(path)
    conn = connect_sqlite_readonly(path, row_factory=sqlite3.Row)
    try:
        conn.execute('BEGIN')
        if not table_exists(conn, 'local_net_schedules'):
            raise RuntimeError('Local Net data is not initialized; retry after startup completes.')
        store, catalog = _LocalConnectionStore(path, conn), _CatalogConnectionStore(path, conn)
        schedule = store.get_schedule(schedule_key) if schedule_key else None
        if schedule_key and schedule is None:
            raise ValueError('This Local Net is no longer available. Its draft has not been discarded.')
        if expected is not None and (schedule is None or schedule_revision(schedule) != schedule_revision(expected)):
            raise ValueError('This Local Net changed. Refresh and review it before editing.')
        sessions = list(catalog.list_sessions(active=True, limit=200))
        for key in (session_key, schedule.net_session_key if schedule else ''):
            if key and not any(row.net_session_key == key for row in sessions):
                row = catalog.get_session(key)
                if row is not None:
                    sessions.append(row)
        from freqinout.core.bundled_net_discovery import matching_bundled_entries
        bundle, reference_entries = matching_bundled_entries(conn)
        reference_keys = {row.net_entry_key for row in reference_entries}
        for entry_key, values in bundle.sessions_by_entry.items():
            if entry_key in reference_keys:
                existing_keys = {row.net_session_key for row in sessions}
                sessions.extend(row for row in values if row.net_session_key not in existing_keys)
        entry_map = {row.net_entry_key: row for row in reference_entries}
        entry_map.update(catalog.net_entries_by_keys(row.net_entry_key for row in sessions))
        entries = tuple(entry_map.values())
        keys = [row.frequency_resource_key for row in sessions if row.frequency_resource_key]
        keys.extend(key for key in (frequency_key, schedule.frequency_resource_key if schedule else '') if key)
        frequencies = tuple(catalog.frequencies_by_keys(keys).values())
        present = {row.frequency_resource_key for row in frequencies}
        frequencies += tuple(row for row in bundle.frequencies if row.frequency_resource_key in keys and row.frequency_resource_key not in present)
        links = tuple((row.net_entry_key, catalog.net_entry_group_links(row.net_entry_key)) for row in entries)
        from freqinout.core.frequency_discovery import _sources
        sources = dict(bundle.sources)
        sources.update(_sources(conn, [row.source_key for row in entries]))
        if profile_identity(path) != identity:
            raise RuntimeError('The profile changed while preparing the editor. Try again.')
        return PreparedLocalEditor(schedule, identity, tuple(sessions), entries, frequencies, links, tuple(sources.values()))
    finally:
        conn.close()


def save_local_net_draft(path: str | Path, identity: tuple[str, int, int],
                         draft: LocalNetSchedule, expected: LocalNetSchedule | None,
                         reference_context: PreparedLocalEditor | None = None) -> LocalNetSchedule:
    """Explicit Save; never upsert over an unrelated or changed reminder."""
    if profile_identity(path) != identity:
        raise RuntimeError('The profile changed. This draft remains open; reopen against the current profile.')
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=rw", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            if profile_identity(path) != identity:
                raise RuntimeError('The profile changed before Save began. No changes were committed.')
            store = _LocalConnectionStore(path, conn, writable=True)
            current = store.get_schedule(draft.local_net_schedule_key)
            if expected is None:
                if current is not None:
                    raise ValueError('This reminder identity already exists. No changes were saved.')
            elif (draft.local_net_schedule_key != expected.local_net_schedule_key or current is None
                  or schedule_revision(current) != schedule_revision(expected)):
                raise ValueError('This reminder changed while you were editing. Your draft remains open.')
            if draft.net_session_key and draft.net_session_key.startswith("discovery-session:"):
                if reference_context is None or reference_context.profile_identity != identity:
                    raise ValueError('Review the published meeting before saving this reminder.')
                from freqinout.core.bundled_net_discovery import materialize_bundled_meetings
                catalog = _CatalogConnectionStore(path, conn, writable=True)
                current_session = catalog.get_session(draft.net_session_key)
                if current_session is None:
                    materialize_bundled_meetings(catalog, reference_context, (draft.net_session_key,))
                elif expected is None or expected.net_session_key != draft.net_session_key:
                    reviewed = reference_context.get_session(draft.net_session_key)
                    if reviewed is None or reviewed.version_hash != current_session.version_hash:
                        raise ValueError('The selected meeting changed. Review it again before saving.')
            saved = store.save_schedule(draft)
            if profile_identity(path) != identity:
                raise RuntimeError('The profile changed before Save completed. No changes were committed.')
        return saved
    finally:
        conn.close()


def create_local_net_frequency(path: str | Path, identity: tuple[str, int, int],
                                resource: FrequencyResource) -> FrequencyResource:
    from freqinout.core.resource_catalog_store import STATION_MANUAL_SOURCE_KEY
    if profile_identity(path) != identity:
        raise RuntimeError('The profile changed. Reopen the editor before creating a resource.')
    conn = connect_sqlite_runtime_write(path, row_factory=sqlite3.Row)
    try:
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            catalog = _CatalogConnectionStore(path, conn, writable=True)
            catalog.ensure_station_source(STATION_MANUAL_SOURCE_KEY)
            saved = catalog.create_frequency(resource)
            if profile_identity(path) != identity:
                raise RuntimeError('The profile changed. No resource was committed.')
        return saved
    finally:
        conn.close()


def prepare_local_frequency_choices(path: str | Path, identity: tuple[str, int, int] | None,
                                    search: str, service: str | None, offset: int = 0):
    from freqinout.core.frequency_discovery import load_local_frequency_page

    page = load_local_frequency_page(ResourceCatalogStore(path), search=search, service=service, offset=offset)
    if identity is not None and page.profile_identity != identity:
        raise RuntimeError('The profile changed. Reopen the editor to use the current catalog.')
    return page


def perform_local_net_action(path: str | Path, identity: tuple[str, int, int], operation: str,
                             expected: LocalNetSchedule, occurrence: LocalNetOccurrence | None = None,
                             now_utc: datetime | None = None) -> None:
    """Revalidate an exact user-selected mutation under the normal write owner."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if profile_identity(path) != identity:
        raise RuntimeError('The profile changed. Refresh before changing a reminder.')
    conn = connect_sqlite_runtime_write(path, row_factory=sqlite3.Row)
    try:
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            if profile_identity(path) != identity:
                raise RuntimeError('The profile changed before the action could be saved.')
            store = _LocalConnectionStore(path, conn, writable=True)
            current = store.get_schedule(expected.local_net_schedule_key)
            if current is None or schedule_revision(current) != schedule_revision(expected):
                raise ValueError('This reminder changed. Refresh and review it before trying again.')
            if operation == 'toggle':
                store.set_enabled(current.local_net_schedule_key, not current.enabled, now_utc=now)
            elif operation == 'dismiss':
                candidates = store.occurrences_for_schedule(current,
                    now - timedelta(minutes=current.reminder_minutes), horizon_days=2,
                    limit=10, include_dismissed=False) if current.enabled else ()
                verified = next((o for o in candidates if occurrence is not None
                    and o.occurrence_key == occurrence.occurrence_key
                    and o.start_utc - timedelta(minutes=current.reminder_minutes) <= now < o.end_utc), None)
                if verified is None:
                    raise ValueError('This occurrence is no longer due. Refresh to review current reminders.')
                store.dismiss_occurrence(verified)
            else:
                raise ValueError('Unknown Local Net action')
            if profile_identity(path) != identity:
                raise RuntimeError('The profile changed before the action could be committed.')
    finally:
        conn.close()
