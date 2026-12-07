"""Reviewed, revision-checked CP-only HF roster updates. No native app effects."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

from freqinout.core.group_utils import normalize_group_name
from freqinout.core.operator_roles import normalize_operator_role
from freqinout.core.operator_groups import _infer_parent_from_groups
from freqinout.core.sqlite_utils import connect_sqlite_readonly

MAX_SELECTED = 2000
MAX_CATALOG_ROWS = 20000
MAX_GROUPS = 1000
MAX_BATCH_TEXT = 4_000_000
MAX_REVIEW_BYTES = 2_000_000
METADATA = ('callsign', 'operator_id', 'name', 'state', 'grid', 'timezone',
            'group_role', 'tier', 'trusted', 'group1', 'group2', 'group3',
            'groups_json', 'roster_parent_group', 'roster_region')
GROUP_COLUMNS = ('group1', 'group2', 'group3', 'groups_json', 'roster_parent_group', 'roster_region')
EDITABLE = frozenset(('group_role', 'tier', 'trusted', 'groups'))


class OperatorBatchConflict(ValueError):
    """A reviewed selection changed; the whole operation must be reviewed again."""


def _calls(values):
    if not isinstance(values, (tuple, list)) or not 1 <= len(values) <= MAX_SELECTED:
        raise ValueError(f'Select between 1 and {MAX_SELECTED} operators for one update.')
    calls = tuple(str(value).strip().upper() for value in values)
    if any(not value or len(value) > 64 or not value.isprintable() for value in calls) or len(set(calls)) != len(calls):
        raise ValueError('Select distinct existing operator callsigns.')
    return tuple(sorted(calls))


def _groups(values):
    if not isinstance(values, (tuple, list, set)) or len(values) > MAX_GROUPS + 5:
        raise ValueError('Group membership needs individual review.')
    result = set()
    for value in values:
        if not isinstance(value, str) or not value.isprintable() and value:
            raise ValueError('Group names must be printable text.')
        name = normalize_group_name(value)
        if len(name) > 120:
            raise ValueError('Group names must contain at most 120 characters.')
        if name:
            result.add(name)
    if len(result) > MAX_GROUPS:
        raise ValueError('Group membership exceeds 1000 choices; review individually.')
    return tuple(sorted(result))


def effective_groups(row):
    """Explicit memberships plus recorded parent/region, never family expansion."""
    values = [row.get(key) or '' for key in ('group1', 'group2', 'group3', 'roster_parent_group', 'roster_region')]
    raw = row.get('groups_json')
    if isinstance(raw, str) and len(raw) > 256_000:
        raise ValueError('Stored membership is too large; review this operator individually.')
    if raw not in (None, ''):
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError) as exc:
            raise ValueError('Stored group membership is unreadable; review this operator individually.') from exc
        if not isinstance(parsed, list):
            raise ValueError('Stored group membership is not a list; review this operator individually.')
        values.extend(parsed)
    return _groups(values)


def _revision(row):
    raw = [(key, row.get(key)) for key in METADATA]
    return hashlib.sha256(json.dumps(raw, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def _view(row):
    result = dict(row, revision=_revision(row))
    try:
        result['groups'] = effective_groups(row)
        result['groups_error'] = ''
        explicit = normalize_group_name(row.get('roster_parent_group'))
        result['family_parent'] = explicit or _infer_parent_from_groups(set(result['groups']))
        result['family_origin'] = 'recorded' if explicit else 'inferred' if result['family_parent'] else 'none'
    except ValueError as exc:
        result['groups'] = None
        result['groups_error'] = str(exc)
        result['family_parent'] = None
        result['family_origin'] = 'needs review'
    return result


def _read_rows(conn, calls):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(operator_checkins)')}
    if not set(METADATA) <= columns:
        raise ValueError('Operator database needs the normal application startup migration before bulk editing.')
    result = {}
    text_size = 0
    for start in range(0, len(calls), 400):
        chunk = calls[start:start+400]
        cursor = conn.execute('SELECT '+','.join(METADATA)+' FROM operator_checkins WHERE callsign IN ('+
                              ','.join('?' for _ in chunk)+')', chunk)
        for values in cursor:
            row = dict(zip(METADATA, values))
            text_size += sum(len(value) for value in values if isinstance(value, str))
            if text_size > MAX_BATCH_TEXT:
                raise ValueError('Selected operator detail is too large for one review. Select fewer operators.')
            result[row['callsign']] = row
    if set(result) != set(calls):
        raise OperatorBatchConflict('A selected operator was removed or renamed. Reload the selection and review again; nothing was saved.')
    return result


def load_operator_batch(db_path, callsigns):
    calls = _calls(callsigns)
    with connect_sqlite_readonly(db_path, timeout=1) as conn:
        conn.execute('BEGIN')
        selected = _read_rows(conn, calls)
        groups, roles = set(), set()
        cursor = conn.execute('SELECT '+','.join(METADATA)+' FROM operator_checkins LIMIT ?', (MAX_CATALOG_ROWS+1,))
        count = 0
        for values in cursor:
            count += 1
            if count > MAX_CATALOG_ROWS:
                raise ValueError('Roster lookup exceeds the bulk editor limit. Review a smaller roster separately.')
            row = dict(zip(METADATA, values))
            try:
                groups.update(effective_groups(row))
            except ValueError:
                pass  # Preserve invalid data; never offer it as an assignable group.
            role = normalize_operator_role(row.get('group_role') or '')
            if role:
                roles.add(role)
            if len(groups) > MAX_GROUPS:
                raise ValueError('Roster has more than 1000 group choices; review groups individually.')
    return dict(operators=tuple(_view(selected[call]) for call in calls),
                groups=tuple(sorted(groups)), roles=tuple(sorted(roles)))


def normalize_changes(changes):
    if not isinstance(changes, dict) or not changes or set(changes) - EDITABLE:
        raise ValueError('Choose at least one supported shared field to change.')
    result = {}
    for key, value in changes.items():
        if key == 'trusted':
            if type(value) is not int or value not in (0, 1):
                raise ValueError('Choose Trusted or Untrusted.')
            result[key] = value
        elif key == 'group_role':
            if not isinstance(value, str):
                raise ValueError('Role must be text.')
            role = normalize_operator_role(value)
            if any(ord(char) < 32 or ord(char) == 127 for char in value) or value.strip() and not role:
                raise ValueError('Enter a printable role of at most 120 characters.')
            result[key] = role
        elif key == 'tier':
            if not isinstance(value, str) or len(value.strip()) > 256 or value and not value.isprintable():
                raise ValueError('Enter a printable tier of at most 256 characters.')
            result[key] = value.strip()
        else:
            if not isinstance(value, dict) or set(value) != {'mode', 'values'} or value['mode'] not in ('add', 'remove', 'replace'):
                raise ValueError('Choose Add, Remove or Replace groups.')
            names = _groups(value['values'])
            if not names and value['mode'] != 'replace':
                raise ValueError('Choose at least one group to add or remove.')
            result[key] = dict(mode=value['mode'], values=names)
    return result


def _updates(row, changes):
    updates = {key:value for key,value in changes.items() if key != 'groups'}
    if 'groups' in changes:
        before = set(effective_groups(row))
        choice = changes['groups']
        wanted = set(choice['values'])
        after = before | wanted if choice['mode'] == 'add' else before - wanted if choice['mode'] == 'remove' else wanted
        groups = _groups(after)
        updates.update(groups_json=json.dumps(groups), **{
            'group'+str(index+1): groups[index] if index < len(groups) else '' for index in range(3)})
        for key in ('roster_parent_group', 'roster_region'):
            if row.get(key) and normalize_group_name(row[key]) not in after:
                updates[key] = ''
    return {key:value for key,value in updates.items() if row.get(key) != value}


def _entries(rows, calls, changes):
    result = []
    review_bytes = 0
    for call in calls:
        row = rows[call]
        updates = _updates(row, changes)
        before, after = _view(row), _view(dict(row, **updates))
        association_changed = (bool(set(updates) & {'roster_parent_group', 'roster_region'}) or
                               (before['family_parent'], before['family_origin']) !=
                               (after['family_parent'], after['family_origin']))
        entry = dict(callsign=call, revision=_revision(row), before=before,
                     after=after, updates=updates, association_changed=association_changed)
        # Bound the expanded proposal, not merely the original selection. A
        # shared replacement can multiply large memberships across many rows.
        review_bytes += len(json.dumps(entry, ensure_ascii=True).encode('ascii'))
        if review_bytes > MAX_REVIEW_BYTES:
            raise ValueError('The expanded review is too large. Select fewer operators or groups and review again; nothing was saved.')
        result.append(entry)
    return tuple(result)


def preview_operator_batch(db_path, operators, changes):
    calls = _calls([row['callsign'] for row in operators])
    changes = normalize_changes(changes)
    expected = {row['callsign']:row['revision'] for row in operators}
    with connect_sqlite_readonly(db_path, timeout=1) as conn:
        conn.execute('BEGIN')
        rows = _read_rows(conn, calls)
        if any(_revision(rows[call]) != expected[call] for call in calls):
            raise OperatorBatchConflict('Selected operator metadata changed. Reload and review the selection again; nothing was saved.')
        entries = _entries(rows, calls, changes)
    return _review(entries, changes)


def _review(entries, changes):
    return dict(entries=entries, changes=changes, selected_count=len(entries),
                changed_count=sum(bool(row['updates']) for row in entries),
                trust_changed=sum('trusted' in row['updates'] for row in entries),
                associations_changed=sum(row['association_changed'] for row in entries))


def operator_batch_presentation(preview):
    """Bounded worker-formatted review rows and selected-row full membership."""
    labels = {'groups':'Groups', 'group_role':'Role', 'tier':'Tier', 'trusted':'Trust'}
    def text(key, row, *, brief=False):
        if key == 'groups':
            values = row.get('groups')
            if values is None:
                return 'Needs individual review'
            return (', '.join(values[:3]) + (f' (+{len(values)-3} more)' if len(values)>3 else '')) if brief and values else ', '.join(values) or '(None)'
        value = ('Trusted' if row.get(key) else 'Untrusted') if key == 'trusted' else str(row.get(key) or '(Not set)')
        return value[:77]+'…' if brief and len(value)>80 else value
    rows = []
    presentation_bytes = 0
    for entry in preview['entries']:
        summary, detail = [], []
        before, after = entry['before'], entry['after']
        for key in preview['changes']:
            summary.append(f"{labels[key]}: {text(key,before,brief=True)} → {text(key,after,brief=True)}")
            detail.append(f"{labels[key]} before:\n{text(key,before)}\n\n{labels[key]} after:\n{text(key,after)}")
        for key, label in (('roster_parent_group', 'Recorded parent'), ('roster_region', 'Recorded region')):
            if key in entry['updates']:
                effect = f"{label}: {before.get(key) or '(None)'} → {after.get(key) or '(None)'}"
                detail.append(effect)
                if key == 'roster_region':
                    summary.append(effect)
        if entry['association_changed']:
            family = (f"Roster family: {before.get('family_parent') or '(None)'} ({before['family_origin']}) → "
                      f"{after.get('family_parent') or '(None)'} ({after['family_origin']})")
            summary.append(family);detail.append(family)
        if not entry['updates']:
            summary.append('Already matches — no write needed.')
        rendered = (entry['callsign'], '\n'.join(summary), '\n\n'.join(detail))
        presentation_bytes += sum(len(value.encode('utf-8')) for value in rendered)
        if presentation_bytes > MAX_REVIEW_BYTES:
            raise ValueError('The complete review is too large. Select fewer operators or groups; nothing was saved.')
        rows.append(rendered)
    return tuple(rows)


def apply_operator_batch(db_path, preview):
    """Validate the complete review before any UPDATE; transaction rolls back all."""
    entries = preview['entries']
    calls = _calls([row['callsign'] for row in entries])
    changes = normalize_changes(preview['changes'])
    expected = {row['callsign']:row for row in entries}
    uri = Path(db_path).expanduser().resolve().as_uri()+'?mode=rw'
    conn = sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)
    try:
        conn.execute('BEGIN IMMEDIATE')
        rows = _read_rows(conn, calls)
        if any(_revision(rows[call]) != expected[call]['revision'] for call in calls):
            raise OperatorBatchConflict('Selected operator metadata changed after review. No operators were updated. Reload and review again.')
        fresh = _entries(rows, calls, changes)
        # Compare the complete displayed projection, not just the SQL changes.
        # A stale/tampered before/after row or impact count cannot be approved.
        if json.dumps(_review(fresh, changes), sort_keys=True) != json.dumps(preview, sort_keys=True):
            raise OperatorBatchConflict('The reviewed changes no longer match. Review again; nothing was saved.')
        for entry in fresh:
            updates = entry['updates']
            if not updates:
                continue
            cursor = conn.execute('UPDATE operator_checkins SET '+','.join(key+'=?' for key in updates)+' WHERE callsign=?',
                                  (*updates.values(), entry['callsign']))
            if cursor.rowcount != 1:
                raise OperatorBatchConflict('An operator changed during the update. The whole batch was rolled back.')
        conn.commit()
        return dict(changed_count=sum(bool(row['updates']) for row in fresh),
                    operators=tuple(deepcopy(row['after']) for row in fresh))
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
