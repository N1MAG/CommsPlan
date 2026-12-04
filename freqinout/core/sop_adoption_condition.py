"""Source-owned adopted entry reminders; no scheduler, device or TX authority.

All operational mutations share the admission owner's attached transaction.
The journal tracks applicability episodes, not a second recurrence engine.
"""
from copy import deepcopy
from datetime import datetime
import re
import sqlite3

from freqinout.core import sop_adoption_calendar as calendar
from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import entry_transition, utc


_DDL = {
    'sop_condition_work_meta': 'CREATE TABLE sop_condition_work_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)',
    'sop_condition_work_heads': 'CREATE TABLE sop_condition_work_heads(identity_key TEXT PRIMARY KEY,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)',
    'sop_condition_work_history': 'CREATE TABLE sop_condition_work_history(identity_key TEXT NOT NULL,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL,PRIMARY KEY(identity_key,revision))',
}


def _error():
    return CatalogError('Conditional reminder evidence needs review; existing work was preserved.')


def _triggers():
    return {f'sop_condition_work_history_{event.lower()}':
        f"CREATE TRIGGER sop_condition_work_history_{event.lower()} BEFORE {event} ON sop_condition_work_history BEGIN SELECT RAISE(ABORT,'Conditional reminder history is immutable.'); END"
        for event in ('UPDATE', 'DELETE')}


def _schema(conn, *, create=False):
    tables = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN (" + ','.join('?' for _ in _DDL) + ')', tuple(_DDL)))
    if not tables:
        if not create:
            return False
        for sql in _DDL.values():
            conn.execute(sql)
        conn.execute('INSERT INTO sop_condition_work_meta VALUES(1,1)')
        for sql in _triggers().values():
            conn.execute(sql)
        tables = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN (" + ','.join('?' for _ in _DDL) + ')', tuple(_DDL)))
    guards = _triggers()
    actual = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name IN (?,?)", tuple(guards)))
    if (tables != _DDL or actual != guards
            or conn.execute('SELECT singleton,version FROM sop_condition_work_meta LIMIT 2').fetchall() != [(1, 1)]):
        raise _error()
    return True


def _head(conn, key):
    if not _schema(conn):
        return None
    row = conn.execute('SELECT revision,CASE WHEN LENGTH(CAST(content_json AS BLOB))<=32768 THEN content_json END,content_sha256 FROM sop_condition_work_heads WHERE identity_key=?', (key,)).fetchone()
    latest = conn.execute('SELECT revision,CASE WHEN LENGTH(CAST(content_json AS BLOB))<=32768 THEN content_json END,content_sha256 FROM sop_condition_work_history WHERE identity_key=? ORDER BY revision DESC LIMIT 1', (key,)).fetchone()
    if row is None and latest is None:
        return None
    if row is None or row != latest or type(row[0]) is not int or row[0] < 1 or not isinstance(row[1], str):
        raise _error()
    # Reuse strict finite/duplicate-key decoding, not permissive JSON coercion.
    from freqinout.core.sop_content_catalog import decode_json
    value = decode_json(row[1])
    fields = {'identity_key','identity','revision','adoption_id','action_id','scope','levels',
              'inside','episode_id','source_token','observed_utc','request_id'}
    if (not isinstance(value, dict) or set(value) != fields or owners._hash(value) != row[2]
            or value['identity_key'] != key or owners._hash(value['identity']) != key
            or value['revision'] != row[0] or type(value['revision']) is not int
            or value['inside'] is not None and type(value['inside']) is not bool):
        raise _error()
    for field in ('episode_id', 'source_token'):
        if value[field] is not None and (not isinstance(value[field], str) or not re.fullmatch('[a-f0-9]{64}', value[field])):
            raise _error()
    if (value['inside'] is True) != (value['episode_id'] is not None):
        raise _error()
    owners.packages._uuid(value['adoption_id'])
    owners.packages._uuid(value['request_id'])
    utc(datetime.fromisoformat(value['observed_utc']))
    entry_transition(None, None, value['levels'])
    return value


def _write_head(conn, value):
    _schema(conn, create=True)
    data, digest = owners._json(value), owners._hash(value)
    row = (value['identity_key'], value['revision'], data, digest)
    conn.execute('INSERT INTO sop_condition_work_history VALUES(?,?,?,?)', row)
    conn.execute('INSERT INTO sop_condition_work_heads VALUES(?,?,?,?) ON CONFLICT(identity_key) DO UPDATE SET revision=excluded.revision,content_json=excluded.content_json,content_sha256=excluded.content_sha256', row)


def _posture(conn, profile_identity, scope, now, cache):
    from freqinout.core import sop_condition_admission as admission
    from freqinout.core import sop_condition_store as facts
    key = ('condition-posture', scope['group'], scope['region'])
    if key not in cache:
        posture = admission._posture_conn(conn, profile_identity, scope['group'], scope['region'], now)
        token = None
        if posture['state'] == 'Known':
            retained = []
            for kind, region in [('national', '')] + ([('regional', scope['region'])] if scope['region'] else []):
                fact = facts._load(conn, facts._scope(scope['group'], region, kind))
                if fact is not None:
                    # Lock/unlock keeps the accepted source and posture; it
                    # freezes later proposals rather than ending current work.
                    retained.append({field: fact[field] for field in (
                        'group','region','scope_kind','level','protective_level','authority',
                        'authority_ref','source_call','evidence_ref','observation_id','received_utc')})
            token = owners._hash(dict(scope=scope, facts=retained))
        cache[key] = dict(posture=posture, source_token=token)
    return cache[key]


def before_update(conn, profile_identity, scope, now, *, _adoption_id=None):
    """Private caller-owned pre-Apply baseline; reads never initialize storage."""
    if not conn.in_transaction:
        raise _error()
    if not owners._schema(conn):
        return []
    _schema(conn)
    result, cache = [], {}
    for category, adoption_id in conn.execute('SELECT category,adoption_id FROM sop_adoption_owners ORDER BY category LIMIT 3').fetchall():
        if category not in ('HF', 'LOCAL') or len(result) > 400:
            raise _error()
        if _adoption_id is not None and adoption_id != _adoption_id:
            continue
        adopted = calendar._current(conn, adoption_id)
        procedure, local = owners._selected(adopted['model'], adopted['procedure_id'])
        group = normalize_logical_group_name(local['bindings'].get('operating_group' if category == 'HF' else 'local_group', ''))
        region = str(local['bindings'].get('region', '')).strip().upper()
        if group != scope['group'] or scope['scope_kind'] == 'regional' and region != scope['region']:
            continue
        action_scope = dict(group=group, region=region)
        responsibility = local['bindings'].get('responsibility')
        state = _posture(conn, profile_identity, action_scope, now, cache)
        for action in procedure['actions']:
            if (action['cadence']['kind'] != 'on_entry'
                    or action['action_id'] not in local['enabled_actions']
                    or responsibility not in action['responsibilities']):
                continue
            levels = action['cadence']['applicable_set']
            entry_transition(None, None, levels)
            definition = calendar._definition(adopted)
            identity = dict(package_id=adopted['model']['document']['package_id'],
                procedure_id=adopted['procedure_id'], action_key=action['action_id'],
                procedure_revision=str(adopted['revision']), scope=owners._hash([category, group, region, responsibility]),
                rule_revision=owners._hash([adoption_id, definition, levels]))
            key = owners._hash(identity)
            head = _head(conn, key)
            ledger_state = (conn.execute('SELECT inside,last_observed_utc FROM sop_occurrence_entry_state WHERE identity_key=?', (ledger._digest(identity),)).fetchone()
                            if ledger._schema(conn) else None)
            expected = ((None if head['inside'] is None else int(head['inside']), head['observed_utc'])
                        if head is not None else None)
            if ledger_state != expected:
                raise CatalogError('Entry history differs from its condition owner; review it before Apply.')
            if head is not None and now <= datetime.fromisoformat(head['observed_utc']):
                raise CatalogError('The decision clock has not advanced; check the clock and review the condition again.')
            if now < datetime.fromisoformat(adopted['created_utc']):
                raise CatalogError('The decision clock precedes procedure adoption; check the clock before Apply.')
            if head is not None and (head['adoption_id'], head['action_id'], head['scope'], head['levels']) != (adoption_id, action['action_id'], action_scope, levels):
                raise _error()
            reset = head is None or state['source_token'] is None or head['source_token'] != state['source_token']
            result.append(dict(adopted=adopted, action=action, identity=identity, key=key, head=head,
                reset=reset, scope=action_scope, levels=levels, responsibility=responsibility))
    return result


def after_update(conn, profile_identity, prepared, *, request_id, now):
    """Accept entry state, immutable occurrence and binding in the fact transaction."""
    if not conn.in_transaction:
        raise _error()
    result = dict(inserted=0, occurrence_ids=[], needs_review=0)
    cache = {}
    for context in prepared:
        adopted, action, head = context['adopted'], context['action'], context['head']
        scope, key, levels = context['scope'], context['key'], context['levels']
        state = _posture(conn, profile_identity, scope, now, cache)
        level = state['posture']['effective_level']
        inside, _ = entry_transition(None, level, levels)
        prior_inside = head['inside'] if head is not None and not context['reset'] else None
        episode = (head['episode_id'] if prior_inside is True and inside is True
                   else owners._hash([key, request_id]) if inside is True else None)
        source = dict(identity_key=key, episode_id=episode, scope=scope, levels=levels)

        def decorate(item):
            logical = owners._hash([key, episode])
            item['metadata'].update(adopted_source=dict(entry_id=adopted['entry_id'],
                procedure_id=adopted['procedure_id'], revision=adopted['revision'],
                definition_revision=calendar._definition(adopted), logical_key=logical, category=adopted['category']),
                condition_source=deepcopy(source), title=action['title'], instructions=action['instructions'],
                completion_text=action['completion_text'], common_instructions=adopted['model']['document']['common_instructions'],
                group=scope['group'], responsibility=context['responsibility'],
                condition_decision=dict(request_id=request_id, recorded_utc=now.isoformat(), source_token=state['source_token']))

        # The existing ledger is the only edge detector. Decoration occurs
        # before its immutable INSERT, never as a later metadata patch.
        item = ledger._accept_entry_transition_conn(conn, context['identity'], level=level,
            applicable_set=levels, observation_id='sop-apply:' + request_id, observed_at=now,
            _reset_baseline=context['reset'], _decorate=decorate)
        if item is not None:
            calendar._schema(conn, create=True)
            calendar._bind(conn, item, adopted['adoption_id'], request_id, now.isoformat())
            result['inserted'] += 1
            result['occurrence_ids'].append(item['occurrence_id'])
        if level is None:
            result['needs_review'] += 1
        _write_head(conn, dict(identity_key=key, identity=context['identity'], revision=head['revision'] + 1 if head else 1,
            adoption_id=adopted['adoption_id'], action_id=action['action_id'], scope=scope, levels=levels,
            inside=inside, episode_id=episode, source_token=state['source_token'], observed_utc=now.isoformat(), request_id=request_id))
    return result


def _profile_identity(conn):
    from freqinout.core import sop_condition_admission as admission
    dbs = {row[1]: row[2] for row in conn.execute('PRAGMA database_list')}
    if not dbs.get('main') or not dbs.get('authority_settings'):
        raise CatalogError('Review conditional work with its confirmed Settings profile before preparing it.')
    return admission._profiles(dbs['main'], dbs['authority_settings'])[1]


def current_source(conn, item, *, now, cache=None):
    cache = {} if cache is None else cache
    try:
        source = item['metadata']['condition_source']
        if not isinstance(source, dict) or set(source) != {'identity_key','episode_id','scope','levels'}:
            raise _error()
        if owners._hash(item['identity']) != source['identity_key']:
            raise _error()
        head = _head(conn, source['identity_key'])
        if head is None or head['inside'] is not True or not source['episode_id'] or head['episode_id'] != source['episode_id']:
            return False, 'This condition episode ended; review current guidance instead of reviving the earlier reminder.'
        if (head['scope'], head['levels'], head['action_id']) != (source['scope'], source['levels'], item['identity']['action_key']):
            raise _error()
        if not ledger._schema(conn) or conn.execute(
                'SELECT inside,last_observed_utc FROM sop_occurrence_entry_state WHERE identity_key=?',
                (ledger._digest(item['identity']),)).fetchone() != (1, head['observed_utc']):
            return False, 'Entry history differs from its condition owner; review it before preparing work.'
        if utc(now) < datetime.fromisoformat(head['observed_utc']):
            return False, 'The decision clock precedes current reminder evidence; check the clock before preparing work.'
        if 'condition-profile-identity' not in cache:
            cache['condition-profile-identity'] = _profile_identity(conn)
        state = _posture(conn, cache['condition-profile-identity'], source['scope'], utc(now), cache)
        if state['source_token'] is None or state['source_token'] != head['source_token']:
            return False, 'Condition source authority changed or is unavailable; review it before preparing work.'
        if state['posture']['effective_level'] not in source['levels']:
            return False, 'The current condition no longer makes this reminder applicable.'
        return True, ''
    except (CatalogError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError):
        return False, 'Conditional reminder evidence or its confirmed Settings profile needs review.'


def record_outcome(db, settings_db, occurrence_id, kind, *, event_id, actor, attempt_id, recorded_at, reason='',
                   expected_profile_identity=None, expected_adoption_id=None):
    from freqinout.core import sop_condition_admission as admission
    event = ledger._event(event_id, occurrence_id, kind, actor=actor, attempt_id=attempt_id,
        recorded_at=recorded_at, reason=reason, source='operator')
    if expected_adoption_id is not None:
        owners.packages._uuid(expected_adoption_id)
    with admission._connection(db, settings_db, write=True) as (conn, identity):
        if expected_profile_identity is not None and identity != expected_profile_identity:
            raise CatalogError('The reviewed profile changed; refresh the task before recording work.')
        if not calendar._schema(conn) or not ledger._schema(conn):
            raise CatalogError('No adopted task is registered.')
        if expected_adoption_id is not None:
            prior = conn.execute('SELECT 1 FROM sop_occurrence_events WHERE event_id=?', (event_id,)).fetchone()
            if prior is None:
                _, index = calendar._indexed(conn, occurrence_id, utc(recorded_at))
                if index[0] != expected_adoption_id:
                    raise CatalogError('Task ownership changed; refresh its current procedure before recording work.')
            # A duplicate remains the original receipt. _append verifies the
            # exact event intent and never creates work for a stale context.
        ledger._append(conn, event)
    return event


def adopt(db, settings_db, reviewed, *, request_id, actor, reason, now_utc=None, expected_profile_identity=None):
    """Explicit adoption plus qualified baseline, one nets-only transaction."""
    from freqinout.core import sop_condition_admission as admission
    intent, recorded = owners._adoption_intent(reviewed, request_id=request_id, actor=actor, reason=reason, now_utc=now_utc)
    now = datetime.fromisoformat(recorded)
    with admission._connection(db, settings_db, write=True) as (conn, identity):
        if expected_profile_identity is not None and identity != expected_profile_identity:
            raise CatalogError('The reviewed profile changed. Review reminder adoption again.')
        present = owners._schema(conn)
        if present:
            replay = owners._replayed(conn, request_id, intent)
            if replay is not None:
                return owners._load(conn, replay['adoption_id'])
        prior = owners._owner(conn, reviewed['category']) if present else None
        adopted = owners._adopt_conn(conn, reviewed, request_id=request_id, intent=intent, recorded=recorded)
        if prior is None or prior['adoption_id'] != adopted['adoption_id']:
            _, local = owners._selected(adopted['model'], adopted['procedure_id'])
            group = normalize_logical_group_name(local['bindings'].get('operating_group' if adopted['category'] == 'HF' else 'local_group', ''))
            context = before_update(conn, identity, dict(group=group, region='', scope_kind='national'), now,
                                    _adoption_id=adopted['adoption_id'])
            after_update(conn, identity, context, request_id=request_id, now=now)
        return adopted


def deactivate(db, settings_db, category, *, expected_adoption_id, request_id, actor, reason,
               now_utc=None, expected_profile_identity=None):
    """Paired-profile UI deactivation with the original ownership CAS."""
    from freqinout.core import sop_condition_admission as admission
    category = owners._category(category)
    owners.packages._uuid(expected_adoption_id)
    intent, recorded = owners._command(request_id, 'deactivate', actor=actor, reason=reason,
        now_utc=now_utc, category=category, expected_adoption_id=expected_adoption_id)
    with admission._connection(db, settings_db, write=True) as (conn, identity):
        if expected_profile_identity is not None and identity != expected_profile_identity:
            raise CatalogError('The reviewed profile changed. Review reminder ownership again.')
        return owners._deactivate_conn(conn, category, expected_adoption_id=expected_adoption_id,
                                       request_id=request_id, intent=intent, recorded=recorded)


def page_work(db, settings_db, *, now, limit=100, after=None):
    from freqinout.core import sop_condition_admission as admission
    now = utc(now)
    calendar._page_arguments(limit, after)
    with admission._connection(db, settings_db) as (conn, _):
        return calendar._page_work_conn(conn, now=now, limit=limit, after=after)
