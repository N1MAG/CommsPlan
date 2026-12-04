"""Worker-only contact review for an adopted reminder, never send authority.

Roster names are existence evidence only. Explicit declarations choose the
catalog's fallback branch; neither silence nor trust implies reachability.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import wraps
import re
import sqlite3

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_calendar as calendar
from freqinout.core import sop_condition_admission as profiles
from freqinout.core import sop_work_service as workspace
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core.sop_applicability import resolve_policy_routes
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc
from freqinout.core.operator_groups import _row_groups
from freqinout.core.operating_group_identity import normalize_logical_group_name

REVIEW_LIFETIME = timedelta(minutes=5)
ROSTER_LIMIT = 20000
ROSTER_BYTES = 8 * 1024 * 1024
MAX_ROUTES = 200


def _checked(function):
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except CatalogError:
            raise
        except (sqlite3.Error, OSError, KeyError, TypeError, ValueError, OverflowError):
            raise CatalogError('Contact source or profile storage needs review; the existing draft is retained.') from None
    return call


def _now(value):
    return utc(value if value is not None else datetime.now(timezone.utc))


def _arguments(value, now):
    if not isinstance(value, dict) or set(value) != {'namespace', 'declarations'}:
        raise CatalogError('Review the contact namespace and explicit route declarations.')
    if value['namespace'] not in ('', 'hf', 'local') or not isinstance(value['declarations'], dict):
        raise CatalogError('Choose the HF or Local contact namespace explicitly.')
    result = deepcopy(value)
    if result['declarations'].keys() - {'alternate', 'hub'}:
        raise CatalogError('Only the reviewed alternate and hub may be declared unreachable.')
    for key, item in result['declarations'].items():
        if (not isinstance(item, dict) or set(item) != {'unreachable', 'actor', 'reason', 'at'}
                or item['unreachable'] is not True):
            raise CatalogError('A failed route needs an explicit operator declaration.')
        for name, maximum in (('actor', 512), ('reason', 4000)):
            text = item[name]
            if not isinstance(text, str) or not text.strip() or len(text) > maximum or (name == 'actor' and not text.isprintable()):
                raise CatalogError('Enter the operator and reason for each failed route.')
            item[name] = text.strip()
        try:
            stamp = utc(datetime.fromisoformat(item['at']))
        except (TypeError, ValueError) as exc:
            raise CatalogError('A route declaration needs an explicit UTC time.') from exc
        if stamp > now or now - stamp > timedelta(days=1):
            raise CatalogError('Review this attempt using a current failed-route declaration, not a future or old contact status.')
        item['at'] = stamp.isoformat()
    if 'hub' in result['declarations'] and 'alternate' not in result['declarations']:
        raise CatalogError('Review the selected alternate before declaring both routes unreachable.')
    return result


def _roster(conn):
    """A bounded detached snapshot; no schema assurance or SettingsManager."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('operator_checkins','local_operator_checkins')")}
    pools = dict(hf=set(), local=set(), hf_group=set(), local_group=set())
    evidence = {}
    used = 0
    for table, scope, wanted in (
        ('operator_checkins', 'hf', ('callsign', 'operator_id', 'group1', 'group2', 'group3', 'groups_json', 'roster_parent_group', 'roster_region', 'group_role', 'trusted')),
        ('local_operator_checkins', 'local', ('callsign', 'category'))):
        if table not in tables:
            evidence[table] = None
            continue
        columns = {r[1] for r in conn.execute('PRAGMA table_info(' + table + ')')}
        if 'callsign' not in columns:
            raise CatalogError('The selected operator roster needs compatibility review.')
        keys = [key for key in wanted if key in columns]
        fields = ','.join('CASE WHEN ' + key + ' IS NULL THEN NULL WHEN LENGTH(CAST(' + key + ' AS BLOB))<=8192 THEN CAST(' + key + ' AS TEXT) ELSE char(0) END' for key in keys)
        rows = []
        for row in conn.execute('SELECT ' + fields + ' FROM ' + table + ' ORDER BY rowid LIMIT ?', (ROSTER_LIMIT + 1,)):
            if len(rows) >= ROSTER_LIMIT:
                raise CatalogError('The operator roster exceeds the contact-review bound. Existing work is retained; review a smaller roster before using this route.')
            if any(value is not None and '\0' in value for value in row):
                raise CatalogError('An operator roster value is too large or malformed for a reliable contact review.')
            used += sum(len(value.encode('utf-8')) for value in row if value is not None)
            if used > ROSTER_BYTES:
                raise CatalogError('Operator roster evidence exceeds the bounded review size; existing work is retained.')
            rows.append(row)
        evidence[table] = dict(columns=keys, rows=rows)
        for row in rows:
            values = dict(zip(keys, row))
            call = str(values.get('callsign') or '').strip().upper()
            if call:
                pools[scope].add(call)
            if scope == 'hf':
                # Strict JSON prevents corrupt group evidence from becoming a
                # forgiving empty/partial roster that appears complete.
                raw = values.get('groups_json')
                if raw and raw.strip():
                    from freqinout.core.sop_content_catalog import decode_json
                    groups = decode_json(raw)
                    if not isinstance(groups, list) or len(groups) > 200 or any(not isinstance(x, str) for x in groups):
                        raise CatalogError('HF operator group membership needs review.')
                pools['hf_group'].update(normalize_logical_group_name(g) for g in _row_groups(values))
                for key in ('roster_parent_group', 'roster_region'):
                    if values.get(key):
                        pools['hf_group'].add(normalize_logical_group_name(values[key]))
            elif values.get('category'):
                pools['local_group'].add(normalize_logical_group_name(values['category']))
    return pools, owners._hash(evidence)


def _task(conn, adoption_id, occurrence_id, now):
    owners.packages._uuid(adoption_id)
    if not isinstance(occurrence_id, str) or not occurrence_id or len(occurrence_id) > 512:
        raise CatalogError('Select one registered SOP task.')
    adopted = owners._load(conn, adoption_id)
    item, index = calendar._indexed(conn, occurrence_id, now)
    if not conn.execute('SELECT 1 FROM sop_adoption_calendar_bindings WHERE adoption_id=? AND occurrence_id=? LIMIT 1', (adoption_id, occurrence_id)).fetchone():
        raise CatalogError('The selected task belongs to another adopted procedure.')
    item = workspace._contextual_item(conn, item, index, adopted, now=now)
    if item['context_history'] or not item['source_current'] or not item['eligible']:
        raise CatalogError(item.get('source_reason') or 'The task is closed or its source needs review before another handoff.')
    procedure, local = owners._selected(adopted['model'], adopted['procedure_id'])
    action = next((a for a in procedure['actions'] if a['action_id'] == item['identity']['action_key']), None)
    if action is None:
        raise CatalogError('The frozen action no longer matches this task.')
    return adopted, item, local, action


def _review_conn(conn, identity, adoption_id, occurrence_id, attempt_id, arguments, now):
    owners.packages._uuid(attempt_id)
    args = _arguments(arguments, now)
    adopted, item, local, action = _task(conn, adoption_id, occurrence_id, now)
    reopened = conn.execute("SELECT sequence,event_id,occurrence_id,kind,content_json,content_sha256 FROM sop_occurrence_events WHERE occurrence_id=? AND kind='reopened' ORDER BY sequence DESC LIMIT 1", (occurrence_id,)).fetchone()
    epoch = ledger._indexed_event(reopened, occurrence_id) if reopened else None
    if epoch and any(utc(datetime.fromisoformat(value['at'])) < utc(datetime.fromisoformat(epoch['recorded_at'])) for value in args['declarations'].values()):
        raise CatalogError('A declaration from an earlier attempt cannot choose this reopened task’s route. Review the current attempt and declaration time.')
    document = adopted['model']['document']
    role = local['bindings'].get('responsibility')
    policy = document['route_policies'].get(action.get('route_policy'))
    steps = (policy.get('steps_by_responsibility', {}).get(role, []) if policy and policy.get('kind') == 'responsibility_routes' else policy.get('steps', []) if policy else [])
    conditions = {step.get('when') for step in steps}
    declarations = (['alternate'] if conditions & {'primary_declared_unreachable', 'both_declared_unreachable'} else []) + (['hub'] if 'both_declared_unreachable' in conditions else [])
    if args['declarations'].keys() - set(declarations):
        raise CatalogError('This action has no reviewed fallback branch for those declarations.')
    labels = dict(alternate='Alternate' if role == 'member' else 'Primary route', hub='Hub' if role == 'member' else 'Fallback route')
    keys = {step['target_binding'] for step in steps if 'target_binding' in step}
    definitions = document['binding_definitions']
    scopes, bindings = {}, deepcopy(local['bindings'])
    contact_keys = set()
    for key in keys:
        kind = definitions[key]['type']
        scope = 'group' if kind in {'configured_group_reference', 'local_group_reference'} else args['namespace'] or None
        if kind not in {'configured_group_reference', 'local_group_reference'}:
            contact_keys.add(key)
        scopes[key] = scope
        if key in bindings:
            # Only explicit delimited recipient sets expand; a group tag itself
            # remains one destination and is never replaced by roster members.
            if kind == 'reviewed_recipient_set':
                bindings[key] = [part.strip() for part in re.split('[,;\n]', bindings[key]) if part.strip()]
    pools, roster_digest = _roster(conn) if policy else ({}, owners._hash({'route_policy': None}))
    routes = list(resolve_policy_routes(policy, bindings, role=role, binding_scopes=scopes,
        declarations=args['declarations'], hf_calls=pools['hf'], local_calls=pools['local'], known_groups=pools['hf_group'] | pools['local_group'])) if policy else []
    truncated = len(routes) > MAX_ROUTES
    routes = [dict(row, reasons=list(row['reasons'])) for row in routes[:MAX_ROUTES]]
    for row in routes:
        key = row.get('binding')
        if row.get('scope') == 'group' and key in definitions:
            group_scope = 'local_group' if definitions[key]['type'] == 'local_group_reference' else 'hf_group'
            known = normalize_logical_group_name(row.get('target')) in pools[group_scope]
            row.update(state='Ready for review' if known else 'Needs review', group_namespace='local' if group_scope == 'local_group' else 'hf',
                reasons=[('Review this Local group tag; members are not expanded.' if group_scope == 'local_group' else 'Review this HF group tag; members are not expanded.') if known else 'The named group is not in its selected HF or Local namespace.'])
    ready = any(row['state'] == 'Ready for review' for row in routes)
    result = dict(review_version=1, profile_identity=deepcopy(identity), adoption_id=adoption_id,
        occurrence_id=occurrence_id, attempt_id=attempt_id, arguments=args,
        reviewed_utc=now.isoformat(), definition_revision=calendar._snapshot_digest(adopted, {}),
        source_digest=owners._hash(dict(definition={key: item[key] for key in ('identity', 'metadata', 'due_utc', 'window_end_utc', 'kind')},
            reopened_event=epoch['event_id'] if epoch else None)), roster_sha256=roster_digest, routes=routes, routes_truncated=truncated,
        requires_namespace=any(row.get('binding') in contact_keys for row in routes), declaration_options=declarations, declaration_labels=labels, current=True, source_current=True,
        title=action['title'], procedure_name=adopted['name'],
        state='No contact route' if not policy else 'Ready for review' if ready else 'Needs review',
        reason='This action has no contact route; follow its instructions and record your own outcome.' if not policy else 'Choose one reviewed destination. Opening Compose does not send or complete the task.' if ready else 'Review the recipient binding and its HF or Local namespace in the saved procedure.')
    if truncated:
        result['reason'] += ' Additional destinations are not shown; narrow the saved recipient set before reviewing them.'
    result['review_sha256'] = owners._hash(result)
    return result


@_checked
def review_routes(db, settings, adoption_id, occurrence_id, attempt_id, arguments, *, now_utc=None):
    now = _now(now_utc)
    with profiles._connection(db, settings) as (conn, identity):
        return _review_conn(conn, identity, adoption_id, occurrence_id, attempt_id, arguments, now)


def _review_value(reviewed):
    if not isinstance(reviewed, dict):
        raise CatalogError('Use the original contact review.')
    value = deepcopy(reviewed)
    digest = value.pop('review_sha256', None)
    if owners._hash(value) != digest or type(value.get('review_version')) is not int or value['review_version'] != 1:
        raise CatalogError('Contact review changed; review the original task again.')
    return value


def _validate_review_conn(conn, identity, reviewed, destination_index, now):
    """Exact existing route validation for callers sharing this transaction."""
    if not isinstance(reviewed, dict) or type(destination_index) is not int:
        raise CatalogError('Choose one destination from its original contact review.')
    value = _review_value(reviewed)
    try:
        reviewed_at = utc(datetime.fromisoformat(value['reviewed_utc']))
    except (KeyError, TypeError, ValueError) as exc:
        raise CatalogError('Contact review time needs review.') from exc
    now = _now(now)
    if now < reviewed_at or now - reviewed_at > REVIEW_LIFETIME:
        raise CatalogError('Contact review expired; review the current roster and source again.')
    if identity != value['profile_identity']:
        raise CatalogError('The reviewed profile changed; keep the draft and reopen SOP work.')
    current = _review_conn(conn, identity, value['adoption_id'], value['occurrence_id'],
                           value['attempt_id'], value['arguments'], reviewed_at)
    # Temporal source eligibility is checked at use time too; never grant a
    # now-invalid source by rederiving only its earlier review instant.
    _task(conn, value['adoption_id'], value['occurrence_id'], now)
    if current != reviewed:
        raise CatalogError('The task, contact roster or source changed. Keep the draft and review again.')
    if not 0 <= destination_index < len(value['routes']):
        raise CatalogError('Select a destination from this exact contact review.')
    route = value['routes'][destination_index]
    if route['state'] != 'Ready for review' or not route.get('target'):
        raise CatalogError('This destination still needs contact and namespace review.')
    return deepcopy(route)


@_checked
def validate_review(db, settings, reviewed, destination_index, tool, *, now_utc=None):
    """Recheck an original review before handoff/staging/send; no transport I/O."""
    if not isinstance(tool, str) or tool not in {'js8', 'nbems'}:
        raise CatalogError('Choose one reviewed destination and an existing Compose tool.')
    now = _now(now_utc)
    with profiles._connection(db, settings) as (conn, identity):
        route = _validate_review_conn(conn, identity, reviewed, destination_index, now)
        return dict(route=route, review=deepcopy(reviewed), tool=tool,
                    mode='draft_only', commandable=False, delivered=False)


@_checked
def compose_handoff(db, settings, reviewed, destination_index, tool, *, now_utc=None):
    checked = validate_review(db, settings, reviewed, destination_index, tool, now_utc=now_utc)
    review, route = checked['review'], checked['route']
    target = _compose_target(route, tool)
    context = dict(version=1, traffic_db_path=str(db), settings_db_path=str(settings),
        review=review, destination_index=destination_index, tool=tool,
        target=target, scope=route['scope'], occurrence_id=review['occurrence_id'],
        adoption_id=review['adoption_id'], attempt_id=review['attempt_id'])
    return dict(mode=tool, transport=tool, source='sop_work', source_ref=review['occurrence_id'],
        title=review['title'], target=target, recipient_callsign=target,
        sop_context=context)


def _compose_target(route, tool):
    target = route['target']
    if tool == 'js8' and route['scope'] == 'group':
        tag = target.lstrip('@')
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9/._-]*', tag):
            raise CatalogError('This group needs a single JS8 group tag. Review its saved destination or choose NBEMS.')
        return '@' + tag
    return target


@_checked
def validate_handoff_context(context, *, tool, target=None, now_utc=None):
    """Existing manual tool preflight. Returns no RF permission or outcome."""
    required = {'version', 'traffic_db_path', 'settings_db_path', 'review', 'destination_index',
                'tool', 'target', 'scope', 'occurrence_id', 'adoption_id', 'attempt_id'}
    if not isinstance(context, dict) or set(context) != required or type(context['version']) is not int or context['version'] != 1:
        raise CatalogError('The SOP working-copy context needs review; the draft is retained.')
    if tool != context['tool']:
        raise CatalogError('This SOP working copy uses a different tool. Return to SOP work and review its destination.')
    checked = validate_review(context['traffic_db_path'], context['settings_db_path'],
        context['review'], context['destination_index'], tool, now_utc=now_utc)
    review, route = checked['review'], checked['route']
    expected_target = _compose_target(route, tool)
    if (context['target'] != expected_target or context['scope'] != route['scope']
            or any(context[key] != review[key] for key in ('occurrence_id', 'adoption_id', 'attempt_id'))):
        raise CatalogError('SOP destination or attempt changed; return to its original task for review.')
    if not isinstance(target, str) or not target.strip() or target.strip().upper() != expected_target.strip().upper():
        raise CatalogError('The Compose recipient differs from the reviewed SOP destination. Review the intended recipient before continuing.')
    return checked
