"""Bounded worker read models and commands for the received-condition review.

No SettingsManager constructors, automatic schema assurance, legacy scalar/RF
calls or GUI objects. Source acceptance remains with its qualified owner.
"""
from copy import deepcopy
from datetime import timedelta
import sqlite3

from freqinout.core import sop_condition_admission as admission
from freqinout.core import sop_condition_policy_store as policies
from freqinout.core import sop_condition_store as facts
from freqinout.core import sop_condition_source_preview as sources
from freqinout.core import sop_adoption_condition as work
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.sop_content_catalog import CatalogError, decode_json


def _table(conn, name, db='main'):
    return bool(conn.execute('SELECT 1 FROM ' + db + '.sqlite_master WHERE type=\'table\' AND name=?', (name,)).fetchone())


def scope(criteria):
    if not isinstance(criteria, dict):
        raise CatalogError('Choose an operating group and permitted scope.')
    if any(not isinstance(criteria.get(field, ''), str) for field in ('group', 'region', 'scope_kind')):
        raise CatalogError('Choose explicit group, scope and region values.')
    result = dict(group=normalize_logical_group_name(criteria.get('group', '')),
                  scope_kind=criteria.get('scope_kind'), region=str(criteria.get('region', '')).strip().upper())
    facts._scope(**result)
    return result


def _value(conn, key):
    if not _table(conn, 'kv', 'authority_settings'):
        return None
    row = conn.execute('SELECT CASE WHEN LENGTH(CAST(value AS BLOB))<=262144 THEN value END FROM authority_settings.kv WHERE key=?', (key,)).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        return decode_json(row[0])
    except CatalogError:
        return None  # Lookup metadata grants no authority; strict Prepare still rejects bad rules.


@admission._safe_review
def metadata(db, settings_db):
    with admission._connection(db, settings_db) as (conn, _):
        groups, regions, roles, operators = set(), set(), set(), []
        configured = _value(conn, 'operating_groups')
        if isinstance(configured, list):
            for value in configured[:500]:
                name = value.get('group') if isinstance(value, dict) else value
                if isinstance(name, str) and len(name) <= 120 and normalize_logical_group_name(name):
                    groups.add(normalize_logical_group_name(name))
        rules = _value(conn, 'condition_alert_rules')
        if isinstance(rules, list):
            for rule in rules[:200]:
                if isinstance(rule, dict) and isinstance(rule.get('operating_group'), str) and rule['operating_group'].strip():
                    groups.add(normalize_logical_group_name(rule['operating_group']))
        policy_truncated, policy_hold = False, ''
        try:
            if policies._schema(conn):
                keys = conn.execute('SELECT scope_key FROM sop_condition_policies ORDER BY scope_key LIMIT 201').fetchall()
                policy_truncated = len(keys) > 200
                for (key,) in keys[:200]:
                    doc = policies._load(conn, key)['document']
                    groups.add(doc['group'])
                    if doc['region']:
                        regions.add(doc['region'])
        except (CatalogError, sqlite3.Error, ValueError, TypeError):
            policy_hold = 'Saved authority policy storage needs review. Traffic remains available for inspection.'
        roster_truncated = False
        if _table(conn, 'operator_checkins'):
            columns = {row[1] for row in conn.execute('PRAGMA table_info(operator_checkins)')}
            names = [name for name in ('callsign','group_role','trusted','roster_region','group1','group2','group3','roster_parent_group','groups_json') if name in columns]
            if 'callsign' in names:
                selected = ','.join('CASE WHEN LENGTH(CAST(' + name + ' AS BLOB))<=' + ('65536' if name == 'groups_json' else '512') + ' THEN ' + name + ' END' for name in names)
                rows = conn.execute('SELECT ' + selected + ' FROM operator_checkins ORDER BY callsign LIMIT 5001').fetchall()
                roster_truncated = len(rows) > 5000
                for row in rows[:5000]:
                    values = dict(zip(names, row))
                    call, role = str(values.get('callsign') or '').strip().upper(), str(values.get('group_role') or '').strip()
                    if call:
                        operators.append(dict(callsign=call, role=role, trusted=values.get('trusted') == 1))
                    if role:
                        roles.add(role)
                    if values.get('roster_region'):
                        regions.add(str(values['roster_region']).strip().upper())
                    for field in ('group1','group2','group3','roster_parent_group'):
                        if values.get(field):
                            groups.add(normalize_logical_group_name(str(values[field])))
                    try:
                        raw = decode_json(values.get('groups_json') or '[]')
                        if isinstance(raw, list):
                            groups.update(normalize_logical_group_name(x) for x in raw[:200] if isinstance(x, str) and x.strip() and len(x) <= 120)
                    except CatalogError:
                        pass
        actor = _value(conn, 'operator_callsign')
        return dict(groups=sorted(g for g in groups if g), regions=sorted(regions),
            operators=operators, roles=sorted(roles, key=str.casefold), actor=actor if isinstance(actor, str) else '',
            lookup_truncated=roster_truncated or policy_truncated, policy_hold=policy_hold)


@admission._safe_review
def load_scope(db, settings_db, criteria, *, now_utc=None, limit=100):
    target = scope(criteria)
    days = criteria.get('period_days', 1)
    if days is not None and (type(days) is not int or days not in (1, 7, 30)):
        raise CatalogError('Choose the received period from the available options.')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise CatalogError('Choose a source page of 1 through 100 candidates.')
    now = admission._now(now_utc)
    with admission._connection(db, settings_db) as (conn, identity):
        policy_hold = ''
        try:
            record = policies._load(conn, facts._scope(**target)) if policies._schema(conn) else None
        except (CatalogError, sqlite3.Error, ValueError, TypeError):
            record = None
            policy_hold = 'Saved authority policy storage needs review. Apply and policy Save are unavailable; retained traffic can still be inspected.'
        posture = admission._posture_conn(conn, identity, target['group'], target['region'], now)
        if policy_hold:
            posture.update(state='Applicability needs review', effective_level=None, protective_level=None,
                           national_level=None, regional_level=None, reasons=[policy_hold])
        rows = []
        if _table(conn, 'observation_projection'):
            date_clause = ' AND julianday(o.received_utc)>=julianday(?)' if days is not None else ''
            params = [target['group']]
            if days is not None:
                params.append((now-timedelta(days=days)).isoformat())
            params.append(limit+1)
            rows = conn.execute('''SELECT o.observation_id,substr(o.subject,1,256),substr(o.summary,1,512),
                o.received_utc,substr(o.from_call,1,128),substr(o.source_ref,1,512),
                CASE WHEN LENGTH(CAST(o.provenance_json AS BLOB))<=65536 THEN o.provenance_json END
                FROM observation_projection o WHERE o.source_family='condition_alert'
                AND EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(o.groups_json) THEN o.groups_json ELSE '[]' END) g
                           WHERE UPPER(TRIM(CAST(g.value AS TEXT)))=?)''' + date_clause +
                ' ORDER BY julianday(o.received_utc) DESC,o.observation_id DESC LIMIT ?', params).fetchall()
        candidates = []
        for observation_id, title, summary, received, sender, reference, provenance in rows[:limit]:
            try:
                data = decode_json(provenance) if provenance else {}
            except CatalogError:
                data = {}
            level = data.get('condition_level') if isinstance(data, dict) else None
            candidates.append(dict(observation_id=observation_id, title=title or summary or 'Condition candidate',
                received_utc=received or '', from_call=sender or '', source_ref=reference or '',
                level=level if type(level) is int and 1 <= level <= 5 else None))
        return dict(scope=target, candidates=candidates, truncated=len(rows)>limit, period_days=days,
            policy=record, default_policy=policies.new_policy(**target), posture=posture, policy_hold=policy_hold,
            mode='reminder_only', commandable=False)


@admission._safe_review
def inspect_source(db, settings_db, observation_id, criteria):
    target = scope(criteria)
    with admission._connection(db, settings_db) as (conn, _):
        result = sources._review_conn(conn, observation_id, facts._scope(**target))
        result['observation_id'] = observation_id
        result['scope'] = target
        source = result.get('source') or {}
        matched = source.get('matched_text')
        lines = []
        if matched:
            for number, text in enumerate(source.get('text', '').splitlines(), 1):
                if matched in text:
                    lines.append(dict(line_number=number, text=text[:2048],
                        scope_qualifiers=admission._scope_qualifiers(text, matched) if len(text)<=2048 else []))
                    if len(lines) > 200:
                        break
        result['declaration_lines'] = lines[:200]
        result['declaration_lines_truncated'] = len(lines)>200
        if lines:
            source['declared_scope'] = ', '.join(lines[0]['scope_qualifiers']).title() or 'Scope not stated'
        return result


@admission._safe_review
def review_policy(db, settings_db, document, expected_revision):
    with admission._connection(db, settings_db) as (conn, _):
        return policies._review(conn, deepcopy(document), expected_revision)


@admission._safe_review
def save_policy(db, settings_db, reviewed, *, request_id, actor, reason, now_utc=None):
    frozen, intent, recorded = policies._save_intent(reviewed, request_id=request_id, actor=actor, reason=reason, now_utc=now_utc)
    with admission._connection(db, settings_db, write=True) as (conn, _):
        return policies._save_conn(conn, frozen, request_id=request_id, intent=intent, recorded=recorded)


def apply_source(db, settings_db, reviewed, details, *, request_id, now_utc=None):
    if details.get('confirms_scope') is not True:
        raise CatalogError('Confirm the permitted scope before Apply.')
    result = admission.apply_update(db, settings_db, reviewed['review_id'], request_id=request_id,
        actor=details.get('actor'), reason=details.get('reason'), confirmed_scope=reviewed['scope'],
        confirms_current_declaration=details.get('confirms_current_declaration'), now_utc=now_utc)
    # Display refresh is separate from the committed immutable receipt. Never
    # claim Apply failed merely because a later read cannot refresh the view.
    try:
        result['posture'] = admission.review_posture(db, settings_db, reviewed['scope']['group'],
            reviewed['scope']['region'], now_utc=now_utc)
    except Exception:
        result['posture'] = dict(state='Applicability needs review', effective_level=None, protective_level=None,
            reasons=['The decision was recorded. Refresh current guidance when the profile is available.'])
    return result
