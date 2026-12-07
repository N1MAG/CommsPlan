"""Bounded, read-only worker queries for adopted SOP work and local choices.

No registration, activation, Settings or radio side effects. Explicit commands
continue to belong to sop_adopted_tasks and sop_adoption_condition.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_calendar as calendar
from freqinout.core import sop_condition_admission as profiles
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core import sop_adoption_linked as linked
from freqinout.core.local_net_store import _merge_occurrences
from freqinout.core.local_net_recurrence import project_occurrences
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc

OPEN_SCAN_LIMIT = 500

def _now(value):
    return utc(value if value is not None else datetime.now(timezone.utc))


def _context(conn, adopted):
    procedure, local = owners._selected(adopted['model'], adopted['procedure_id'])
    current = owners._owner(conn, adopted['category'])
    role = local['bindings'].get('responsibility')
    return {key: deepcopy(adopted[key]) for key in
            ('adoption_id', 'category', 'entry_id', 'procedure_id', 'revision', 'name', 'created_utc')} | dict(
        active=bool(current and current['adoption_id'] == adopted['adoption_id']),
        group=local['bindings'].get('operating_group' if adopted['category'] == 'HF' else 'local_group'),
        responsibility=role, mode='reminder_only', commandable=False,
        actions=[dict(action_id=a['action_id'], title=a['title'], kind=a['cadence']['kind'])
                 for a in procedure['actions'] if a['action_id'] in local['enabled_actions']
                 and role in a['responsibilities']])


def page_contexts(db, settings, *, include_previous=False, limit=25, after=None, selected_id=None):
    """Select context before task LIMIT; previous revisions are explicit history."""
    if type(include_previous) is not bool or type(limit) is not int or not 1 <= limit <= 100:
        raise CatalogError('Choose a bounded procedure page and explicit history scope.')
    if after is not None:
        owners.packages._uuid(after)
    if selected_id is not None:
        owners.packages._uuid(selected_id)
    with profiles._connection(db, settings) as (conn, identity):
        if not owners._schema(conn):
            return dict(items=[], next_cursor=None, profile_identity=identity)
        where, args = [], []
        if not include_previous:
            where.append('adoption_id IN (SELECT adoption_id FROM sop_adoption_owners)')
        if after is not None:
            where.append('adoption_id>?'); args.append(after)
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        ids = conn.execute('SELECT adoption_id FROM sop_adoptions' + clause +
                           ' ORDER BY adoption_id LIMIT ?', (*args, limit + 1)).fetchall()
        items = [_context(conn, owners._load(conn, row[0])) for row in ids[:limit]]
        if selected_id is not None and selected_id not in {item['adoption_id'] for item in items}:
            # A deliberately refreshed/replaced profile may not contain the
            # previous selection. Existing corrupt records still fail _load.
            if conn.execute('SELECT 1 FROM sop_adoptions WHERE adoption_id=?', (selected_id,)).fetchone():
                selected = _context(conn, owners._load(conn, selected_id))
                if include_previous or selected['active']:
                    items.append(dict(selected, retained_selection=True))
        return dict(items=items,
                    next_cursor=ids[limit - 1][0] if len(ids) > limit else None,
                    profile_identity=identity)


def page_tasks(db, settings, adoption_id, *, now_utc=None, limit=25, after=None, include_closed=True):
    """Every registered task for exactly one revision, including closed outcomes."""
    owners.packages._uuid(adoption_id)
    if type(include_closed) is not bool:
        raise CatalogError('Choose Open tasks or All registered tasks explicitly.')
    calendar._page_arguments(limit, after)
    if after is not None:
        try:
            if any(len(value) > 512 for value in after) or utc(datetime.fromisoformat(after[0])).isoformat() != after[0]:
                raise ValueError()
        except (TypeError, ValueError) as exc:
            raise CatalogError('The task page cursor needs review; start from the first page.') from exc
    now = _now(now_utc)
    with profiles._connection(db, settings) as (conn, identity):
        if not owners._schema(conn):
            raise CatalogError('Choose an adopted procedure before reviewing tasks.')
        adopted = owners._load(conn, adoption_id)
        context = _context(conn, adopted)
        if not calendar._schema(conn):
            return dict(context=context, items=[], next_cursor=None, profile_identity=identity,
                        include_closed=include_closed, scan_incomplete=False, scanned_count=0)
        if not ledger._schema(conn):
            raise CatalogError('Registered tasks need their occurrence evidence.')
        clause = ' AND (due_utc,occurrence_id)>(?,?)' if after is not None else ''
        if not include_closed:
            clause += " AND i.last_kind NOT IN ('performed','skipped','superseded')"
        scan_limit = limit if include_closed else max(limit, OPEN_SCAN_LIMIT)
        rows = conn.execute('SELECT due_utc,occurrence_id FROM sop_adoption_calendar_index i '
                            'WHERE EXISTS (SELECT 1 FROM sop_adoption_calendar_bindings b '
                            'WHERE b.adoption_id=? AND b.occurrence_id=i.occurrence_id)' + clause +
                            ' ORDER BY due_utc,occurrence_id LIMIT ?',
                            (adoption_id, *(after or []), scan_limit + 1)).fetchall()
        cache, items, scanned = {}, [], 0
        for _, occurrence_id in rows[:scan_limit]:
            item, index = calendar._indexed(conn, occurrence_id, now, cache=cache)
            value = _contextual_item(conn, item, index, adopted, now=now, cache=cache)
            scanned += 1
            if include_closed or value['effective_status'] not in {'Performed', 'Skipped', 'Superseded'}:
                items.append(value)
            if len(items) == limit:
                break
        next_cursor = list(rows[scanned - 1]) if scanned and scanned < len(rows) else None
        return dict(context=context, items=items,
                    next_cursor=next_cursor, profile_identity=identity, include_closed=include_closed,
                    scan_incomplete=bool(not include_closed and next_cursor and len(items) < limit),
                    scanned_count=scanned)


def _contextual_item(conn, item, index, adopted, *, now, cache=None):
    """An immutable registration remains visible after a same-task rebind."""
    cache = {} if cache is None else cache
    source = item['metadata']['adopted_source']
    if (calendar._snapshot_digest(adopted, cache) != source['definition_revision']
            or (adopted['category'], adopted['entry_id'], adopted['procedure_id'], adopted['revision']) !=
            (source['category'], source['entry_id'], source['procedure_id'], source['revision'])):
        raise CatalogError('Task registration history does not match the selected procedure.')
    value = calendar._effective(conn, item, index, cache=cache, now=now)
    value['registered_adoption_id'] = adopted['adoption_id']
    value['context_history'] = index[0] != adopted['adoption_id']
    if value['context_history']:
        value.update(eligible=False, source_current=False,
                     source_reason='Prior adoption history. This task now belongs to a later adoption; open its current procedure to record work.')
    return value


def task_history(db, settings, adoption_id, occurrence_id, *, now_utc=None, limit=25, after=0):
    owners.packages._uuid(adoption_id)
    if (not isinstance(occurrence_id, str) or not occurrence_id or len(occurrence_id) > 512
            or type(limit) is not int or not 1 <= limit <= 100
            or type(after) is not int or not 0 <= after <= 9223372036854775807):
        raise CatalogError('Choose one registered task and a bounded outcome history page.')
    now = _now(now_utc)
    with profiles._connection(db, settings) as (conn, identity):
        if not calendar._schema(conn) or not owners._schema(conn) or not ledger._schema(conn):
            raise CatalogError('No adopted task history is available.')
        item, index = calendar._indexed(conn, occurrence_id, now)
        adopted = owners._load(conn, adoption_id)
        if not conn.execute('SELECT 1 FROM sop_adoption_calendar_bindings WHERE adoption_id=? AND occurrence_id=? LIMIT 1',
                            (adoption_id, occurrence_id)).fetchone():
            raise CatalogError('This task belongs to another adopted revision.')
        history = ledger._load(conn, occurrence_id, now, event_limit=limit, event_after=after)
        return dict(item=_contextual_item(conn, item, index, adopted, now=now),
                    events=deepcopy(history['events']), next_cursor=history['next_event_cursor'],
                    profile_identity=identity)


def local_net_choices(db, *, now_utc=None, days=56, limit=100, search='', selected_references=()):
    """Canonical working-binding choices; selection is not acceptance/adoption.

    One read transaction uses existing recurrence and exact source resolution.
    The scan bound is disclosed; unresolved occurrences remain visible as holds.
    """
    if type(days) is not int or not 1 <= days <= 56 or type(limit) is not int or not 1 <= limit <= 500:
        raise CatalogError('Choose up to 56 days and 500 Local Net occurrences.')
    if not isinstance(search, str) or len(search) > 200 or (search and not search.isprintable()):
        raise CatalogError('Search for a readable Local Net name or group of up to 200 characters.')
    if (not isinstance(selected_references, (tuple, list)) or len(selected_references) > 50
            or any(not isinstance(ref, str) or not ref or len(ref) > 512 or not ref.isprintable()
                   for ref in selected_references)):
        raise CatalogError('Review a bounded set of saved Local Net references.')
    now = _now(now_utc)
    if not Path(db).is_file():
        raise CatalogError('The traffic profile is unavailable; reopen it before choosing a Local Net.')
    with closing(owners.packages._connect(db, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_net_schedules'").fetchone():
            return dict(items=[], selected=[_choice(conn, ref, now) for ref in dict.fromkeys(selected_references)],
                        warnings=[], bounded=False, horizon_days=days, limit=limit)
        search = search.strip()
        clause, parameters = '', ()
        if search:
            escaped = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            clause = " AND (name LIKE ? ESCAPE '\\' OR operating_group_name LIKE ? ESCAPE '\\')"
            parameters = ('%' + escaped + '%',) * 2
        cursor = conn.execute('SELECT * FROM local_net_schedules WHERE enabled=1 ' + clause +
                              ' ORDER BY local_net_schedule_key LIMIT 2001', parameters)
        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
        schedules, warnings = [], []
        for raw in rows[:2000]:
            raw = dict(zip(columns, raw))
            try:
                schedule = linked._checked_schedule(raw)
                project_occurrences(schedule, now, horizon_days=days, limit=1)
                schedules.append(schedule)
            except (KeyError, TypeError, ValueError, OverflowError):
                warnings.append(dict(name=str(raw.get('name') or 'Local Net')[:200],
                                     reason='Scheduling data needs review in Local Nets.'))
        occurrences = _merge_occurrences(schedules, now, days=days, scan_limit=limit + 1)
        items, cache = [], {}
        for occurrence in occurrences[:limit]:
            initial = dict(reference=occurrence.occurrence_key, name=occurrence.name,
                         start_utc=occurrence.start_utc.isoformat(), end_utc=occurrence.end_utc.isoformat(),
                         timezone=occurrence.timezone_name, where_text='', ready=False, reason='')
            items.append(_choice(conn, occurrence.occurrence_key, now, cache=cache, initial=initial))
        selected = [_choice(conn, ref, now, cache=cache) for ref in dict.fromkeys(selected_references)]
        return dict(items=items, selected=selected, warnings=warnings,
                    bounded=len(rows) > 2000 or len(occurrences) > limit,
                    horizon_days=days, limit=limit)


def _choice(conn, reference, now, *, cache=None, initial=None):
    value = dict(initial or dict(reference=reference, name='Saved Local Net occurrence',
                 start_utc='', end_utc='', timezone='', where_text='', ready=False, reason=''))
    try:
        source = linked._resolve(conn, reference, cache=cache)
        value.update({key: source[key] for key in
                      ('name', 'start_utc', 'end_utc', 'timezone', 'where_text', 'revision')})
        value['ready'] = datetime.fromisoformat(source['end_utc']) > now
        if not value['ready']:
            value['reason'] = 'This occurrence has ended. Choose a future Local Net occurrence for new work.'
    except (CatalogError, KeyError, TypeError, ValueError) as exc:
        value['reason'] = str(exc) or 'Review this Local Net source.'
    return value
