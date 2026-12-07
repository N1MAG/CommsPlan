"""Read-only, bounded Today projection shared by desktop and future API owners.

No Qt, schema assurance, scheduler commands, launch or transport dependencies.
A publication is observation, never authority to execute its described activity.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from freqinout.core.net_schedule_occurrences import next_net_occurrence
from freqinout.core.ops_outlook_model import _Projector, _ReadOnlySOP
from freqinout.core.planner_catalog_model import DetachedSettings, PlannerModelCompiler, _SourceReader
from freqinout.core.planner_input_catalog import PlannerInputCatalog
from freqinout.core.schedule_configuration_cache import ConfigurationChanged, CONFIGURATION_KEYS
from freqinout.core.schedule_targeting import normalize_schedule_target_fields, schedule_row_matches_target_context
from freqinout.core.sqlite_utils import connect_sqlite_readonly

UTC = timezone.utc
MAX_ITEMS = 500
MAX_CANDIDATES = 10_000
MAX_ROWS = 5_000
MAX_BYTES = 16 * 1024 * 1024
SETTINGS_TABLES = ('kv', 'device_profiles', 'operating_profiles', 'operating_profile_assignments',
                   'assigned_plans', 'frequency_plans', 'daily_schedule_tab')
NETS_TABLES = ('net_schedule_tab', 'net_schedule', 'net_resources', 'sop_profiles', 'sop_actions',
              'sop_action_state', 'sop_schedule_layer', 'sop_net_conflict_policy',
              'local_net_schedules', 'frequency_resources', 'local_net_occurrence_state',
              'sop_adoption_owners')
SETTINGS_KEYS = tuple(dict.fromkeys((*CONFIGURATION_KEYS, 'routine_schedule_enabled', 'sop_tuning_enabled')))


def stamp(value):
    return value.astimezone(UTC).isoformat()


def instant(value):
    result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('An explicit UTC offset is required')
    return result.astimezone(UTC)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class TodayInputs:
    catalog: PlannerInputCatalog
    identity: tuple
    revision: str


def read_inputs(config_dir):
    """Detached source reads; TodayReader fences the complete paired projection.

    Read-only opens never create a database or install revision triggers.
    """
    root = Path(config_dir)
    tables, columns, identities, absent = {}, {}, [], []
    size = 0
    with ExitStack() as stack:
        for owner, filename, names in (('settings', 'freqinout.db', SETTINGS_TABLES),
                                       ('nets', 'freqinout_nets.db', NETS_TABLES)):
            path = root / filename
            try:
                before = path.stat()
            except FileNotFoundError:
                if owner == 'settings':
                    raise ValueError('Settings storage is unavailable; reopen the intended profile.')
                identities.append(None)
                absent.extend(f'{owner}:{name}' for name in names)
                continue
            conn = stack.enter_context(closing(connect_sqlite_readonly(path, timeout=.5,
                                     busy_timeout_ms=500, row_factory=sqlite3.Row)))
            conn.execute('BEGIN')
            existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            identities.append((before.st_dev, before.st_ino))
            for name in names:
                key = f'{owner}:{name}'
                if name not in existing:
                    if name == 'kv':
                        raise ValueError('Settings storage needs compatibility review.')
                    absent.append(key)
                    continue
                columns[key] = tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{name}")'))
                where = ' WHERE key IN (' + ','.join('?' for _ in SETTINGS_KEYS) + ')' if name == 'kv' else ''
                rows = [dict(row) for row in conn.execute(f'SELECT * FROM "{name}"{where} LIMIT ?',
                                  (*SETTINGS_KEYS, MAX_ROWS + 1) if name == 'kv' else (MAX_ROWS + 1,))]
                if len(rows) > MAX_ROWS:
                    raise ValueError(f'Today input {name} exceeds the supported capacity; review its source.')
                size += len(json.dumps(rows, default=str).encode())
                if size > MAX_BYTES:
                    raise ValueError('Today inputs exceed the supported size; review the source data.')
                tables[key] = tuple(rows)
            after = path.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ConfigurationChanged('The profile changed during Today reading; refresh it.')
    # Catch replacement of either file after its own read transaction closed.
    for filename, identity in zip(('freqinout.db', 'freqinout_nets.db'), identities):
        path = root / filename
        if identity is None:
            if path.exists():
                raise ConfigurationChanged('Today sources appeared during reading; retry.')
        elif (path.stat().st_dev, path.stat().st_ino) != identity:
            raise ConfigurationChanged('The profile changed during Today reading; retry.')
    values = {}
    for row in tables.get('settings:kv', ()):
        try:
            values[row['key']] = json.loads(row['value'])
        except (ValueError, TypeError):
            values[row['key']] = row['value']
    revision = digest({key: sorted(rows, key=lambda row: digest(row)) for key, rows in tables.items()})
    catalog = PlannerInputCatalog(tuple(identities), 0, 0., '', root, values, tables, tuple(absent), columns)
    return TodayInputs(catalog, tuple(identities), revision)


def _item(kind, source_id, revision, title, begin, end, *, radio_id=None, radio_name='',
          source_label='', what='', why='', where='', participation='', reminder_only=False,
          route=None, current=True, conflict=False, status=''):
    return dict(id=digest([kind, source_id, stamp(begin)]), revision=revision, kind=kind,
                title=str(title), start_utc=stamp(begin), end_utc=stamp(end), radio_id=radio_id,
                radio_name=str(radio_name), source_id=str(source_id), source_label=str(source_label),
                what=str(what), why=str(why), where=str(where), participation=str(participation),
                reminder_only=bool(reminder_only), current=bool(current), conflict=bool(conflict),
                status=status, state='overdue' if str(status).lower() == 'overdue' else '', route=deepcopy(route or {}))


def _hf(inputs, connections, now, end, issues):
    catalog = inputs.catalog
    reader = _SourceReader(catalog, connections)
    daily = reader._load_hf_from_db()
    nets = reader._load_net_from_db()
    source = SimpleNamespace(catalog=catalog,
        daily_rows=daily if daily is not None else catalog.settings.get('hf_schedule', []),
        net_rows=nets if nets is not None else catalog.settings.get('net_schedule', []))
    devices = [row for row in catalog.rows('device_profiles') if row.get('enabled', 1)
               and row.get('device_class', 'transceiver') != 'observer']
    rows = []
    for device in devices or [dict(id=None, name='Radio not assigned')]:
        radio_id = device['id']
        try:
            hf, net = _Projector._assigned_rows(source, radio_id)
        except Exception as exc:
            issues.append(dict(scope='hf', radio_id=radio_id, message=f"{device.get('name') or 'Radio'}: {exc}"))
            continue
        profiles = {r['id'] for r in catalog.rows('operating_profiles')}
        assignments = [r for r in catalog.rows('operating_profile_assignments')
                       if r.get('device_profile_id') == radio_id and r.get('operating_profile_id') in profiles
                       and r.get('assignment_state') in {'active', 'temporary_override'}]
        operating_id = sorted(assignments, key=lambda r: r['id'])[0]['operating_profile_id'] if assignments else None
        for kind, candidates in (('operating_window', hf), ('hf_net', net)):
            for raw in candidates:
                row = normalize_schedule_target_fields(raw)
                if not schedule_row_matches_target_context(row, device_profile_id=radio_id,
                                                           operating_profile_id=operating_id):
                    continue
                cursor = now
                # At most two daily starts plus one ongoing overnight occurrence
                # intersect a 24-hour query. Recurrence comes from the NCS owner.
                for _ in range(3):
                    occurrence = next_net_occurrence(row, cursor)
                    if occurrence is None or occurrence['start_dt'] >= end:
                        break
                    begin, finish = occurrence['start_dt'], occurrence['end_dt']
                    source_key = str(row.get('source_key') or row.get('source_row_id') or row.get('id') or '')
                    if not source_key:
                        source_key = 'unkeyed:' + digest(row)
                    source_id = f"{radio_id}:{row.get('frequency_plan_id', '')}:{kind}:{source_key}"
                    title = row.get('net_name') or row.get('group_name') or row.get('group') or ('Operating window' if kind == 'operating_window' else 'HF net')
                    where = ' · '.join(str(row.get(k) or '') for k in ('band', 'frequency', 'mode')).strip(' ·')
                    from freqinout.core.net_source_identity import net_source_identity
                    canonical = row.get('_outlook_source_row', row) or {}
                    owner = 'plan' if row.get('frequency_plan_id') else ('hf_net' if kind == 'hf_net' else 'hf_daily')
                    rows.append(_item(kind, source_id, digest(row), title, begin, finish,
                        radio_id=radio_id, radio_name=device.get('name') or 'Radio',
                        source_label=row.get('frequency_plan_name') or ('HF Nets' if kind == 'hf_net' else 'HF Daily'),
                        what='Review participation and prepare traffic.' if kind == 'hf_net' else 'Review this planned operating window.',
                        why='From the saved effective plan. This is a commitment, not evidence of radio readiness.',
                        where=where, participation=str(row.get('role') or row.get('participation') or 'Review net details') if kind == 'hf_net' else '',
                        route=dict(owner=owner, row_id=row.get('source_row_id') or row.get('id'),
                                   radio_id=radio_id, plan_id=row.get('frequency_plan_id'), source_key=source_key,
                                   source_row=dict(canonical, source_identity=net_source_identity(canonical)))))
                    if len(rows) > 10_000:
                        raise ValueError('HF commitments exceed the supported projection capacity.')
                    cursor = finish
    return rows


def _locals(inputs, now, end, issues):
    from freqinout.core.planner_catalog_model import _local_canvas_entries
    from freqinout.core.local_net_recurrence import project_occurrences, MAX_HORIZON_DAYS
    rows = []
    dismissed = {row['occurrence_key'] for row in inputs.catalog.rows('local_net_occurrence_state', 'nets') if row.get('state') == 'dismissed'}
    raw_by_key = {row.get('local_net_schedule_key'): row for row in inputs.catalog.rows('local_net_schedules', 'nets')}
    for entry in _local_canvas_entries(inputs.catalog):
        try:
            if 'warning' in entry:
                issues.append(dict(scope='local', radio_id=None, message=entry['warning']))
                continue
            schedule = entry.get('schedule')
            if schedule is None:
                raise ValueError('The saved Local Net definition is invalid.')
            raw = raw_by_key.get(schedule.local_net_schedule_key, {})
            if not schedule.enabled:
                continue
            begin = now - timedelta(minutes=schedule.duration_minutes)
            days = max(1, int((end - begin).total_seconds() // 86400) + 2)
            if days > MAX_HORIZON_DAYS:
                raise ValueError('Local reminder duration exceeds the supported horizon.')
            for occurrence in project_occurrences(schedule, begin, horizon_days=days):
                if occurrence.end_utc <= now or occurrence.start_utc >= end or occurrence.occurrence_key in dismissed:
                    continue
                rows.append(_item('local_net', schedule.local_net_schedule_key, digest([raw, entry.get('where'), entry.get('health')]), schedule.name,
                    occurrence.start_utc, occurrence.end_utc, source_label='Local Nets',
                    what=schedule.participation_notes or 'Review the Local Net instructions.',
                    why=entry.get('health') or 'Saved local commitment. Reminder only; radio behavior is unchanged.',
                    where=entry.get('where') or schedule.service, participation='Reminder only', reminder_only=True,
                    route=dict(owner='local_net', schedule_key=schedule.local_net_schedule_key)))
        except (ValueError, KeyError, TypeError) as exc:
            issues.append(dict(scope='local', radio_id=None, message=f'Local reminder needs review: {exc}'))
    return rows


def _legacy_sop(inputs, connection, now, end, issues):
    if not inputs.catalog.rows('sop_profiles', 'nets'):
        return []
    rows = []
    manager = _ReadOnlySOP(connection, DetachedSettings(inputs.catalog.settings, inputs.catalog.config_dir))
    levels = manager._condition_level_map()
    for summary in manager.list_profiles():
        if not summary.get('active'):
            continue
        profile = manager.get_profile(summary['id'])
        for action in profile.get('actions', []):
            if action.get('enabled', True) in (False, 0, '0', 'false'):
                continue
            group = str(action.get('group_name') or profile.get('operating_group') or '').upper()
            if not manager._action_condition_match(str(action.get('condition_levels') or 'ALL'), levels.get(group)):
                continue
            prepared = dict(action)
            prepared['daily_start_utc'] = prepared.get('daily_start_utc') or profile.get('sop_start_utc') or '00:00'
            prepared['daily_end_utc'] = prepared.get('daily_end_utc') or '23:59'
            prepared['interval_minutes'] = max(1, int(action.get('interval_minutes') or int(action.get('interval_hours') or 3) * 60))
            if prepared['interval_minutes'] < 6:
                issues.append(dict(scope='sop', radio_id=None, message='A legacy SOP interval may exceed its existing daily projection limit; review SOP Builder.'))
            for begin, finish in manager.build_action_occurrences_in_window(prepared, window_start_utc=now, window_end_utc=end):
                if finish <= now or begin >= end:
                    continue
                completed = action.get('last_completed_utc')
                interval = max(1, int(action.get('interval_minutes') or int(action.get('interval_hours') or 3) * 60))
                if completed and begin <= instant(completed) < begin + timedelta(minutes=interval):
                    continue
                target = normalize_schedule_target_fields(action if action.get('target_scope') else profile)
                rows.append(_item('sop', f"legacy:{summary['id']}:{action['id']}", digest([action, {key: profile.get(key) for key in ('name', 'frequency', 'sop_start_utc', 'active', 'operating_group')}, levels.get(group)]),
                    action.get('action_label') or action.get('description') or profile.get('name') or 'SOP task', begin, finish,
                    radio_id=target.get('target_device_profile_id'), source_label=profile.get('name') or 'SOP Builder',
                    what=action.get('description') or 'Review the saved SOP action and its instructions.',
                    why='Active legacy SOP action. Review current context before acting.',
                    where=' · '.join(str(action.get(k) or profile.get(k) or '') for k in ('band', 'frequency', 'software')).strip(' ·'),
                    participation=str(action.get('contact_rule') or ''),
                    route=dict(owner='sop', profile_id=summary['id'], action_id=action['id'])))
                if len(rows) > 10_000:
                    raise ValueError('SOP commitments exceed the supported projection capacity.')
    return rows


def _adopted_sop(inputs, now, end, issues):
    from freqinout.core import sop_work_service as work, sop_adoption_calendar as calendar, sop_adopted_tasks as registration
    from freqinout.core import sop_condition_admission as profiles, sop_adoption_store as owners
    root = inputs.catalog.config_dir
    db, settings = root / 'freqinout_nets.db', root / 'freqinout.db'
    if not inputs.catalog.rows('sop_adoption_owners', 'nets'):
        return []
    rows = []
    contexts = work.page_contexts(db, settings, limit=100)
    if contexts.get('next_cursor'):
        issues.append(dict(scope='sop', radio_id=None, message='More adopted procedures exist; review SOP work.'))
    for context in contexts['items']:
        adoption = context['adoption_id']
        reviewed = registration.review_calendar(db, settings, adoption, window_start=now - timedelta(days=1), window_end=end, limit=500, now_utc=now)
        planned = reviewed['data']
        closed, registered = set(), {}
        with profiles._connection(db, settings) as (conn, _):
            adopted = owners._load(conn, adoption)
            if calendar._schema(conn):
                found = conn.execute('SELECT DISTINCT i.occurrence_id FROM sop_adoption_calendar_index i JOIN sop_adoption_calendar_bindings b '
                    'ON b.occurrence_id=i.occurrence_id WHERE b.adoption_id=? AND i.due_utc>=? AND i.due_utc<? ORDER BY i.due_utc,i.occurrence_id LIMIT 501',
                    (adoption, stamp(now - timedelta(days=1)), stamp(end))).fetchall()
                if len(found) > 500:
                    issues.append(dict(scope='sop', radio_id=None, message='More registered SOP work exists; review SOP work.'))
                if conn.execute("SELECT 1 FROM sop_adoption_calendar_index i JOIN sop_adoption_calendar_bindings b ON b.occurrence_id=i.occurrence_id WHERE b.adoption_id=? AND i.due_utc<? AND i.last_kind NOT IN ('performed','skipped','superseded') LIMIT 1", (adoption, stamp(now - timedelta(days=1)))).fetchone():
                    issues.append(dict(scope='sop', radio_id=None, message='Older open SOP work exists; review SOP work for the full backlog.'))
                cache = {}
                for (ident,) in found[:500]:
                    item, index = calendar._indexed(conn, ident, now, cache=cache)
                    value = work._contextual_item(conn, item, index, adopted, now=now, cache=cache)
                    logical = item['metadata']['adopted_source']['logical_key']
                    if value['effective_status'] in {'Performed', 'Skipped', 'Superseded'}:
                        closed.add(logical)
                    else:
                        registered[logical] = value
        candidates = {item['metadata']['adopted_source']['logical_key']: item for item in planned['items']}
        candidates.update(registered)
        for logical, item in candidates.items():
            if logical in closed:
                continue
            begin = instant(item['due_utc'])
            open_ended = item.get('window_end_utc') is None
            finish = instant(item['window_end_utc']) if not open_ended else end
            if finish <= now and logical not in registered:
                continue
            if begin >= end:
                continue
            meta = item['metadata']
            eligible = bool(item.get('source_current', True))
            rows.append(_item('sop', item['occurrence_id'], digest([context['revision'], item.get('effective_status'), eligible]),
                meta.get('title') or context['name'], begin, finish, source_label=context['name'],
                what=meta.get('instructions') or 'Review the procedure instructions.',
                why=item.get('source_reason') or ('Registered reminder-only task.' if logical in registered else 'Planned reminder; review registration in SOP work.'),
                participation=context.get('responsibility') or '', reminder_only=True, current=True,
                status=item.get('effective_status') or 'Planned',
                route=dict(owner='sop_work', adoption_id=adoption, occurrence_id=item['occurrence_id'],
                           entry_id=context['entry_id'], procedure_id=context['procedure_id'])))
            rows[-1]['open_ended'] = open_ended
            rows[-1]['action_eligible'] = eligible
            if open_ended:
                rows[-1]['why'] += ' No task end time is specified; it is shown within this horizon.'
            if not eligible:
                rows[-1]['what'] = 'Review applicability/source context in SOP work before using these instructions.'
        # Calendar review also lists ordinary explicit/manual work and actions
        # known not to apply. Neither means this day's source is incomplete.
        # Preserve unresolved conditions and malformed calendar rules as notices.
        unresolved = [notice for notice in planned['needs_review']
                      if notice.get('reason') != 'Manual, entry and linked work need their explicit source review.'
                      and reviewed.get('conditions', {}).get(notice.get('action_id'), {}).get('state') != 'Not applicable']
        if planned['truncated'] or unresolved:
            issues.append(dict(scope='sop', radio_id=None, message=f"{context['name']}: some actions require explicit source/applicability review in SOP work."))
    return rows


def build_snapshot(inputs, now, horizon='today'):
    if now.utcoffset() is None or horizon not in {'today', '24h'}:
        raise ValueError('Choose Today or Next 24 hours with an aware clock.')
    now = now.astimezone(UTC)
    name = str(inputs.catalog.settings.get('timezone') or 'UTC')
    try:
        zone = ZoneInfo(name)
    except (KeyError, ValueError) as exc:
        raise ValueError('The configured timezone is unavailable; review Preferences.') from exc
    end = (datetime.combine(now.astimezone(zone).date() + timedelta(days=1), datetime.min.time(), zone).astimezone(UTC)
           if horizon == 'today' else now + timedelta(hours=24))
    issues = []
    compiler = PlannerModelCompiler()
    connections = {owner: compiler._copy_database(inputs.catalog, owner) for owner in ('settings', 'nets')}
    try:
        for connection in connections.values():
            connection.execute('PRAGMA query_only=ON')
        rows = []
        if inputs.identity[1] is None:
            issues.append(dict(scope='all', radio_id=None, message='Traffic/Local/SOP storage is unavailable; this is a partial agenda.'))
        for scope, produce in (
            ('hf', lambda: _hf(inputs, connections, now, end, issues)),
            ('local', lambda: _locals(inputs, now, end, issues)),
            ('sop', lambda: _legacy_sop(inputs, connections['nets'], now, end, issues)),
            ('sop', lambda: _adopted_sop(inputs, now, end, issues)),
        ):
            try:
                rows.extend(produce())
            except Exception as exc:
                issues.append(dict(scope=scope, radio_id=None, message=f'{scope.upper()} commitments need source review: {exc}'))
    finally:
        for connection in connections.values():
            connection.close()
    # Linear sweep after sorting: mark all simultaneous HF nets without a
    # quadratic scan or implying which one the scheduler actually selected.
    last = {}
    for row in sorted((r for r in rows if r['kind'] == 'hf_net' and r['radio_id'] is not None),
                      key=lambda r: (r['radio_id'], r['start_utc'], r['id'])):
        previous = last.get(row['radio_id'])
        if previous and instant(row['start_utc']) < instant(previous['end_utc']):
            row['conflict'] = previous['conflict'] = True
        if previous is None or instant(row['end_utc']) > instant(previous['end_utc']):
            last[row['radio_id']] = row
    for row in rows:
        if row['conflict']:
            row['why'] += ' Another net overlaps on this radio; review the plan.'
    rows.sort(key=lambda row: (row['start_utc'], row['kind'], row['id']))
    if len(rows) > MAX_CANDIDATES:
        raise ValueError('Today projection exceeds its supported capacity; review source schedules.')
    # Expires at source refresh or the next semantic boundary, whichever comes first.
    boundaries = [now + timedelta(seconds=15), end]
    for row in rows:
        for key in ('start_utc', 'end_utc'):
            if instant(row[key]) > now:
                boundaries.append(instant(row[key]))
        for minutes in (15, 30):
            cue = instant(row['start_utc']) - timedelta(minutes=minutes)
            if cue > now:
                boundaries.append(cue)
    return dict(state='ready', timezone=name, horizon=horizon, as_of=stamp(now), valid_until=stamp(min(boundaries)),
                window_start=stamp(now), window_end=stamp(end), items=tuple(rows),
                issues=tuple(issue['message'] for issue in issues), issue_scopes=tuple(issues),
                source_revision=inputs.revision, profile_identity=inputs.identity,
                truncated=False, partial=bool(issues))


class TodayReader:
    """One serial worker owns reads and persistent read-only commit guards.

    Guards carry no open transaction. They cover unknown future dependencies of
    public SOP owners too, without copying ever-growing immutable event ledgers.
    A busy source can cause a conservative retry; it never becomes a false empty
    day. A publication remains observation, not command authority.
    """
    def __init__(self, config_dir):
        self.config_dir = Path(config_dir)
        self._cache = None
        self._guards = {}
        self._owner = None
        self.loads = 0
        self.closed = False

    def _check_owner(self):
        current = threading.get_ident()
        if self._owner is None:
            self._owner = current
        if current != self._owner or self.closed:
            raise RuntimeError('Today inputs must remain on their owning worker.')

    def _token(self):
        self._check_owner()
        result = []
        for filename in ('freqinout.db', 'freqinout_nets.db'):
            path = self.config_dir / filename
            try:
                st = path.stat()
            except FileNotFoundError:
                old = self._guards.pop(filename, None)
                if old:
                    old[1].close()
                result.append(None)
                continue
            identity = (st.st_dev, st.st_ino)
            old = self._guards.get(filename)
            if old is None or old[0] != identity:
                if old:
                    old[1].close()
                conn = connect_sqlite_readonly(path, timeout=.5, busy_timeout_ms=500)
                self._guards[filename] = (identity, conn)
            conn = self._guards[filename][1]
            result.append((*identity, conn.execute('PRAGMA schema_version').fetchone()[0],
                           conn.execute('PRAGMA data_version').fetchone()[0]))
        return tuple(result)

    def load(self, now, horizon='today', *, force=False):
        self._check_owner()
        for attempt in range(2):
            token = self._token()
            before = read_inputs(self.config_dir)
            key = (token, before.revision, horizon, int(now.timestamp() // 15))
            if not force and self._cache and self._cache[0] == key and instant(self._cache[1]['valid_until']) > now:
                if token == self._token():
                    return deepcopy(self._cache[1])
                continue
            result = build_snapshot(before, now, horizon)
            if token != self._token():
                continue
            result['source_revision'] = digest([token, before.revision])
            self._cache = (key, deepcopy(result))
            self.loads += 1
            return result
        raise ConfigurationChanged('Today sources changed during projection; refresh again.')

    def close(self):
        if self.closed:
            return
        self._check_owner()
        for _, conn in self._guards.values():
            conn.close()
        self._guards.clear()
        self._cache = None
        self.closed = True


_PUBLIC_FIELDS = ('id', 'revision', 'kind', 'title', 'start_utc', 'end_utc', 'radio_id',
                  'radio_name', 'source_id', 'source_label', 'what', 'why', 'where',
                  'participation', 'reminder_only', 'current', 'conflict', 'status', 'open_ended', 'action_eligible')


def scoped_snapshot(snapshot, *, radio_ids=(), schedule=False, local=False, sop=False, now=None):
    """Cache-only DTO seam, not an HTTP release/authorization implementation.

    The future API owner must recheck its live grant at response release. Legacy
    schedule permission never implicitly grants station-wide Local/SOP content.
    """
    if any(type(flag) is not bool for flag in (schedule, local, sop)):
        raise ValueError('Explicit boolean content grants are required.')
    ids = frozenset(radio_ids)
    if any(type(ident) is not int or ident <= 0 for ident in ids):
        raise ValueError('Radio scope must contain explicit positive radio identities.')
    allowed = lambda row: ((row['kind'] in {'hf_net', 'operating_window'} and schedule and row['radio_id'] in ids)
                          or (row['kind'] == 'local_net' and local)
                          or (row['kind'] == 'sop' and sop and (row['radio_id'] is None or row['radio_id'] in ids)))
    items = tuple({key: deepcopy(row[key]) for key in _PUBLIC_FIELDS if key in row}
                  for row in snapshot.get('items', ()) if allowed(row))
    issues = tuple(issue['message'] for issue in snapshot.get('issue_scopes', ())
        if issue['scope'] == 'all' or (issue['scope'] == 'hf' and schedule and (issue.get('radio_id') is None or issue.get('radio_id') in ids))
        or (issue['scope'] == 'local' and local) or (issue['scope'] == 'sop' and sop))
    current = now or datetime.now(UTC)
    state = snapshot.get('state', 'pending')
    if snapshot.get('valid_until') and instant(snapshot['valid_until']) <= current:
        state = 'stale'
    return dict(state=state, timezone=snapshot.get('timezone', 'UTC'), horizon=snapshot.get('horizon', 'today'),
                as_of=snapshot.get('as_of'), valid_until=snapshot.get('valid_until'), items=items[:MAX_ITEMS],
                count=min(MAX_ITEMS, len(items)), matching_count=len(items), truncated=len(items) > MAX_ITEMS, partial=bool(issues), issues=issues)
