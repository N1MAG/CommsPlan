"""Inert SOP applicability and routing decisions from explicit authority facts.

Legacy scalar condition settings or projected report trust are not accepted
facts. The owning adapter must provide reviewed policy and roster/authentication
provenance; this module cannot mutate conditions, plans, permissions or radios.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json

from freqinout.core.sop_occurrence_model import CalendarError, utc, _text
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.operator_roles import normalize_operator_role

_ROLES = {'member','alternate','hub','s2','local_liaison'}


def _label(value):
    return ' '.join(str(value or '').strip().casefold().split())


def responsibility(value, role_map=None):
    label = normalize_operator_role(value).casefold()
    aliases = {'hub-alt':'alternate', 'local liaison':'local_liaison'}
    if label in _ROLES:
        return label
    if label in aliases:
        return aliases[label]
    mapping = {normalize_operator_role(key).casefold(): val for key,val in role_map.items()} if isinstance(role_map,dict) else {}
    selected = mapping.get(label)
    return selected if isinstance(selected,str) and selected in _ROLES else None


_resolve_responsibility = responsibility


def _instant(value):
    try:
        return utc(datetime.fromisoformat(value.replace('Z','+00:00') if isinstance(value,str) else value))
    except (TypeError, ValueError) as exc:
        raise CalendarError('Condition evidence requires a timezone-aware received time.') from exc


def _level(value):
    return value if type(value) is int and 1 <= value <= 5 else None


def _result(decision, fact, *reasons):
    return dict(decision=decision,fact=deepcopy(fact),reasons=tuple(reasons))


def _valid_fact(fact):
    if (not isinstance(fact,dict) or type(fact.get('locked')) is not bool
            or type(fact.get('revision')) is not int or fact['revision'] < 1
            or not isinstance(fact.get('authority'),str) or fact['authority'] not in {'accepted','conflict'}
            or _level(fact.get('level')) is None or _level(fact.get('protective_level')) is None
            or fact['protective_level'] > fact['level']
            or not isinstance(fact.get('scope_kind'),str) or fact['scope_kind'] not in {'national','regional'}
            or not isinstance(fact.get('region'),str)
            or (fact['scope_kind']=='national' and fact['region']!='')
            or (fact['scope_kind']=='regional' and not fact['region'])):
        return False
    try:
        for key in ('group','observation_id','authority_ref','source_call','evidence_ref'):
            _text(fact.get(key),key)
        _instant(fact.get('received_utc'))
    except CalendarError:
        return False
    return True


def _conflict(previous, candidate, fingerprint, reason):
    seen = previous.get('conflict_fingerprints',())
    if fingerprint in seen:
        return _result('duplicate',previous,'Conflicting observation already retained.')
    # A bounded current fact is not the audit log. The persistence owner retains
    # all observation identities/evidence separately, including older conflicts.
    conflict = deepcopy(previous)
    conflict.update(authority='conflict',protective_level=min(previous['protective_level'],candidate['level']),
        revision=previous['revision']+1,conflict_fingerprints=list(seen[-127:])+[fingerprint],
        last_received_utc=max(previous.get('last_received_utc',previous['received_utc']),candidate['received_utc']))
    return _result('conflict',conflict,reason)


def accept_fact(proposal, *, policy, sender, role_map=None, previous=None, prior_identity_conflict=False):
    """Pure receive-order/lock reducer, not a database commit or authority grant.

    Policy is station-owned reviewed configuration, sender is detached HF roster
    plus authentication evidence. Neither may be supplied by imported SOP text.
    Rejected traffic leaves the last accepted fact intact. A conflict between
    accepted equal-time facts preserves protection but removes duty applicability.
    A caller persisting this result must CAS the previous fact revision.
    """
    required = {'scope_kind','group','region','level','observation_id','received_utc'}
    if not isinstance(proposal,dict) or set(proposal) != required:
        return _result('rejected',previous,'Condition source fields need review.')
    try:
        candidate = dict(proposal)
        for name in ('group','observation_id'):
            candidate[name] = _text(candidate[name],name)
        candidate['group'] = normalize_logical_group_name(candidate['group'])
        if not candidate['group']:
            raise CalendarError('Operating group is missing.')
        candidate['received_utc'] = _instant(candidate['received_utc']).isoformat()
        if candidate['scope_kind'] not in {'national','regional'} or _level(candidate['level']) is None:
            raise CalendarError('Unknown condition scope or level.')
        if not isinstance(candidate['region'],str):
            raise CalendarError('Region must be explicit text.')
        candidate['region'] = candidate['region'].strip().upper()
        if (candidate['scope_kind']=='national' and candidate['region']) or (candidate['scope_kind']=='regional' and not candidate['region']):
            raise CalendarError('National and regional scopes must be separate.')
    except (CalendarError, TypeError):
        return _result('rejected',previous,'Condition source identity, time or scope needs review.')
    if not isinstance(policy,dict) or not isinstance(sender,dict):
        return _result('rejected',previous,'Reviewed authority policy and source evidence are required.')
    try:
        _text(policy.get('policy_id'),'Authority policy');_text(policy.get('revision'),'Policy revision')
        _text(sender.get('evidence_ref'),'Source evidence')
        _text(sender.get('callsign'),'Source callsign')
    except CalendarError:
        return _result('rejected',previous,'Authority policy identity and source evidence need review.')
    if policy.get('enabled') is not True:
        return _result('rejected',previous,'Condition authority policy is not enabled and reviewed.')
    if (normalize_logical_group_name(policy.get('group')) != candidate['group']
            or any(_label(policy.get(k)) != _label(candidate[k]) for k in ('region','scope_kind'))):
        return _result('rejected',previous,'Authority policy belongs to another group or scope.')
    roles = sender.get('roles',[])
    allowed_calls, allowed_roles = policy.get('allowed_callsigns'), policy.get('allowed_roles')
    if (not isinstance(roles,(list,tuple)) or not isinstance(allowed_calls,(list,tuple))
            or not isinstance(allowed_roles,(list,tuple)) or type(policy.get('require_signed')) is not bool):
        return _result('rejected',previous,'Authority policy or roster lookup is incomplete.')
    # Authority compares actual roster labels to the station's authority policy.
    # Editable procedure responsibility aliases never elevate a sender's rights.
    resolved = {value for item in roles if (value:=normalize_operator_role(item))}
    call = str(sender.get('callsign') or '').strip().upper()
    allowed = call and (call in {str(v).strip().upper() for v in allowed_calls}
        or bool(resolved & {value for item in allowed_roles if (value:=normalize_operator_role(item))}))
    if not allowed or sender.get('trusted') is not True or not sender.get('evidence_ref'):
        return _result('rejected',previous,'Sender needs approved authority and trusted source evidence.')
    if policy['require_signed'] and sender.get('signed') is not True:
        return _result('rejected',previous,'Required signature evidence is unavailable.')
    national_roles = policy.get('national_setter_roles',['s2'])
    if not isinstance(national_roles,(tuple,list)) or any(not isinstance(v,str) or not v.strip() for v in national_roles):
        return _result('rejected',previous,'National authority role policy needs review.')
    if candidate['scope_kind']=='national' and not resolved & {normalize_operator_role(v) for v in national_roles}:
        return _result('rejected',previous,'National MAGCON authority requires an approved S2 setter role.')
    fingerprint = hashlib.sha256(json.dumps(candidate,sort_keys=True).encode()).hexdigest()
    if previous is not None:
        if not _valid_fact(previous):
            return _result('rejected',previous,'Previous condition lock, revision or provenance needs review.')
        if any(previous.get(k)!=candidate[k] for k in ('group','region','scope_kind')):
            return _result('rejected',previous,'Previous fact belongs to another scope.')
        if previous.get('locked') is True:
            return _result('locked',previous,'Manual condition lock is active.')
        if prior_identity_conflict is True:
            return _conflict(previous,candidate,fingerprint,'Previously recorded observation identity contains conflicting authorized evidence.')
        if previous.get('observation_id')==candidate['observation_id']:
            if all(previous.get(k)==candidate[k] for k in required):
                return _result('duplicate',previous,'Accepted observation already recorded.')
            return _conflict(previous,candidate,fingerprint,'Observation identity contains conflicting accepted facts.')
        try:
            old_time = _instant(previous.get('last_received_utc',previous['received_utc']))
        except (KeyError,CalendarError):
            return _result('rejected',previous,'Previous condition evidence needs review.')
        if _instant(candidate['received_utc']) < old_time:
            return _result('stale',previous,'Older observation cannot replace the accepted condition.')
        if previous['authority']=='conflict':
            return _conflict(previous,candidate,fingerprint,'Conflicting condition evidence requires explicit review before relaxing protection.')
        if _instant(candidate['received_utc'])==old_time and candidate['level']!=previous.get('level'):
            return _conflict(previous,candidate,fingerprint,'Equal-time accepted condition sources conflict.')
    fact = dict(candidate, authority='accepted',authority_ref=str(policy['policy_id'])+':'+str(policy['revision']),
        source_call=call,evidence_ref=str(sender['evidence_ref']),locked=False,
        protective_level=candidate['level'],revision=int(previous.get('revision',0))+1 if previous else 1)
    return _result('accepted',fact,'Accepted by the reviewed condition-authority policy.')


def set_fact_lock(fact, *, locked, actor, reason, recorded_at):
    if not _valid_fact(fact) or type(locked) is not bool:
        raise CalendarError('A reviewed fact and explicit lock state are required.')
    actor, reason = _text(actor,'Lock owner'),_text(reason,'Lock reason')
    result = deepcopy(fact)
    result.update(locked=locked,lock_actor=actor,lock_reason=reason,
                  lock_recorded_at=_instant(recorded_at).isoformat(),revision=fact['revision']+1)
    return result


def evaluate_posture(group, region, *, national=None, regional=None):
    group, region = normalize_logical_group_name(_text(group,'Operating group')),str(region or '').strip().upper()
    reasons, protective = [], []
    accepted = {}
    for scope,fact in (('national',national),('regional',regional)):
        if fact is None:
            continue
        if (not isinstance(fact,dict) or fact.get('group')!=group or fact.get('scope_kind')!=scope
                or fact.get('region')!=('' if scope=='national' else region)):
            reasons.append('Condition evidence belongs to another group or region.'); continue
        provenance = _valid_fact(fact)
        if provenance and fact.get('authority') in {'accepted','conflict'} and _level(fact.get('protective_level')):
            protective.append(fact['protective_level'])
        if not provenance or fact.get('authority')!='accepted' or _level(fact.get('level')) is None:
            reasons.append(scope.capitalize()+' condition authority needs review.'); continue
        accepted[scope] = fact['level']
    complete = 'national' in accepted and not reasons
    if 'national' not in accepted:
        reasons.append('National condition is unknown; regional evidence cannot confirm the national floor.')
    effective = min(accepted.values()) if complete else None
    return dict(state='Known' if complete else 'Applicability needs review',effective_level=effective,
        protective_level=min(protective) if protective else None,national_complete=complete,
        reasons=tuple(dict.fromkeys(reasons)))


def applicable_actions(actions, posture, responsibility):
    available, review = [], []
    role = _resolve_responsibility(responsibility)
    level = _level(posture.get('effective_level')) if posture.get('state')=='Known' else None
    for action in actions:
        if not isinstance(action,dict):
            continue
        key = action.get('key')
        roles, levels = action.get('responsibilities',[]),action.get('condition_levels')
        valid_roles = isinstance(roles,(tuple,list)) and bool(roles) and all(isinstance(r,str) and r in _ROLES for r in roles) and len(roles)==len(set(roles))
        valid_levels = levels=='ALL' or (isinstance(levels,(tuple,list)) and bool(levels) and all(_level(v) is not None for v in levels) and len(levels)==len(set(levels)))
        if not valid_roles or not valid_levels:
            review.append(key);continue
        if role is None:
            review.append(key); continue
        if role not in roles:
            continue
        if levels=='ALL':
            available.append(key)
        elif level is None:
            review.append(key)
        elif isinstance(levels,(tuple,list)) and level in levels:
            available.append(key)
    protective = _level(posture.get('protective_level'))
    return dict(available=tuple(available),needs_review=tuple(review),
                restrictions=tuple(range(protective,6)) if protective else ())


def _unreachable(declarations, key):
    value = declarations.get(key,{}) if isinstance(declarations,dict) else {}
    if not isinstance(value,dict) or value.get('unreachable') is not True:
        return False
    try:
        _text(value.get('reason'),'Failed route reason'); _instant(value.get('at'))
    except CalendarError:
        return False
    return True


def resolve_policy_routes(route_policy, bindings, *, role, binding_scopes,
                          declarations=None, hf_calls=(), local_calls=(), known_groups=()):
    """Resolve the selected action's catalog route, with explicit roster scopes.

    Each destination remains a separate review result. Groups stay group tags,
    never expanded recipients. Local/HF contact namespaces are not interchangeable.
    The catalog is the sole source of route steps; no parallel role shortcut.
    """
    role = responsibility(role)
    if not role or not isinstance(route_policy,dict) or not isinstance(bindings,dict) or not isinstance(binding_scopes,dict):
        return (dict(state='Needs review',target=None,binding=None,reasons=('Review responsibility, route and contact scope.',)),)
    kind = route_policy.get('kind')
    steps = (route_policy.get('steps_by_responsibility',{}).get(role,[])
             if kind=='responsibility_routes' and isinstance(route_policy.get('steps_by_responsibility'),dict)
             else route_policy.get('steps',[]) if kind=='reviewed_distribution' else [])
    if not isinstance(steps,(list,tuple)) or not steps or len(steps)>100:
        return (dict(state='Needs review',target=None,binding=None,reasons=('No supported route for this responsibility.',)),)
    eligible = {'review_selected'}
    if _unreachable(declarations,'alternate'):
        eligible.add('primary_declared_unreachable')
        if _unreachable(declarations,'hub'):
            eligible.add('both_declared_unreachable')
    # A conditional contingency replaces the normal recipient only in a
    # responsibility branch. Independent distribution destinations are peers.
    preferred = ('both_declared_unreachable' if 'both_declared_unreachable' in eligible
                 else 'primary_declared_unreachable' if 'primary_declared_unreachable' in eligible else 'review_selected')
    condition_present = any(isinstance(step,dict) and step.get('when')==preferred for step in steps)
    selected_when = preferred if kind=='responsibility_routes' and condition_present else 'review_selected'
    pools = {'hf':{str(v).strip().upper() for v in hf_calls},
             'local':{str(v).strip().upper() for v in local_calls},
             'group':{str(v).strip().upper().lstrip('@') for v in known_groups}}
    results = []
    for step in steps:
        if not isinstance(step,dict):
            results.append(dict(state='Needs review',target=None,binding=None,reasons=('Malformed route step.',)));continue
        if step.get('kind')=='manual_review':
            results.append(dict(state='Needs review',target=None,binding=None,reasons=(str(step.get('instruction') or 'Review contingency.'),)));continue
        if (step.get('when')!=selected_when if kind=='responsibility_routes' else step.get('when') not in eligible):
            continue
        key = step.get('target_binding')
        if not isinstance(key,str) or not key:
            results.append(dict(state='Needs review',target=None,binding=None,reasons=('Route binding needs review.',)));continue
        scope = binding_scopes.get(key)
        values = bindings.get(key)
        values = values if isinstance(values,(list,tuple)) else [values]
        if not values or len(values)>200:
            results.append(dict(state='Needs review',target=None,binding=key,reasons=('Choose a bounded reviewed recipient set.',)));continue
        seen = set()
        for value in values:
            target = value.strip().upper() if isinstance(value,str) else ''
            canonical = target.lstrip('@') if scope=='group' else target
            if canonical in seen:
                continue
            seen.add(canonical)
            known = bool(target) and scope in pools and canonical in pools[scope]
            results.append(dict(state='Ready for review' if known else 'Needs review',target=target or None,
                binding=key,scope=scope,reasons=('Review this destination and transport safety before sending.' if known
                    else 'Recipient or its selected roster scope needs review.',)))
    return tuple(results) or (dict(state='Needs review',target=None,binding=None,reasons=('Review the selected route.',)),)
