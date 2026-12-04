"""Conservative, offline incident links over retained intelligence items.

An association is a proposal until an analyst accepts it. Neither text similarity
nor this ledger changes canonical messages, topic assignments, conditions or TX.
Source identity includes parent and review revisions, not report-local F numbers.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
import re

POLICY_VERSION = 1
MAX_MEMBERS = 500


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class IncidentEvidence:
    item_id: str
    parent_id: str
    parent_revision: str
    review_version: str
    text: str
    topics: tuple[str, ...]
    context: str
    exercise_id: str = ''
    conflicted: bool = False
    event_ts: float = 0
    received_ts: float = 0
    received_proven: bool = False
    body_complete: bool = True
    group_name: str = ''
    source_family: str = ''
    radio_id: str = ''
    from_call: str = ''
    severity: str = 'unknown'

    @property
    def key(self):
        return digest(asdict(self))

    @property
    def partition(self):
        if self.conflicted or self.context == 'test':
            return 'excluded:' + self.item_id
        if self.context == 'exercise':
            return 'exercise:' + (self.exercise_id or 'unidentified:' + self.parent_id)
        if self.context in {'real', 'unknown'}:
            return 'normal'
        return 'excluded:' + self.item_id


def evidence_from_dict(data):
    value = dict(data)
    value['topics'] = tuple(value['topics'])
    result = IncidentEvidence(**value)
    if not all((result.item_id, result.parent_id, result.parent_revision, result.review_version)):
        raise ValueError('Evidence requires source and review revisions')
    if not result.text.strip() or len(result.text.encode()) > 1048576:
        raise ValueError('Evidence text is empty or exceeds the review limit')
    if result.context not in {'real', 'unknown', 'exercise', 'test'}:
        raise ValueError('Unknown traffic classification')
    if not all(math.isfinite(x) and x >= 0 for x in (result.event_ts, result.received_ts)):
        raise ValueError('Invalid evidence time')
    return result


def normalize_identity(identity):
    """Analyst-declared event scope; sender location is never a default."""
    keys = {'hazard', 'place', 'distinctive', 'event_start', 'event_end', 'explicit_id', 'id_namespace'}
    if set(identity) - keys:
        raise ValueError('Unknown incident identity field')
    result = {key: str(identity.get(key, '')).strip() for key in keys - {'event_start', 'event_end'}}
    for key in ('event_start', 'event_end'):
        result[key] = float(identity.get(key, 0))
        if not math.isfinite(result[key]) or result[key] < 0:
            raise ValueError('Invalid event window')
    if not result['hazard'] or not result['place']:
        raise ValueError('Describe the hazard and affected place')
    if any(len(result[k]) > 240 for k in result if isinstance(result[k], str)):
        raise ValueError('Incident identity is too long')
    if bool(result['explicit_id']) != bool(result['id_namespace']):
        raise ValueError('An explicit incident ID needs its issuing namespace')
    if result['event_end'] and result['event_end'] < result['event_start']:
        raise ValueError('Invalid event window')
    return result


def association_proposal(left, right, *, left_partition, right_partition):
    """Never returns an accepted link, including when explicit IDs match."""
    left, right = normalize_identity(left), normalize_identity(right)
    norm = lambda s: ' '.join(str(s).casefold().split())
    if left_partition != right_partition or left_partition.startswith('excluded:'):
        return {'strength': 'blocked', 'reason': 'Traffic contexts differ or are ineligible'}
    if norm(left['hazard']) != norm(right['hazard']):
        return {'strength': 'separate', 'reason': 'Hazard types differ'}
    if left['explicit_id'] and right['explicit_id']:
        if (norm(left['explicit_id']), norm(left['id_namespace'])) != (norm(right['explicit_id']), norm(right['id_namespace'])):
            return {'strength': 'separate', 'reason': 'Issued incident identities differ'}
    if not all((left['event_start'], left['event_end'], right['event_start'], right['event_end'])):
        return {'strength': 'provisional', 'reason': 'Event window is incomplete'}
    if left['event_end'] < right['event_start'] or right['event_end'] < left['event_start']:
        return {'strength': 'separate', 'reason': 'Event windows do not overlap'}
    if norm(left['place']) != norm(right['place']):
        return {'strength': 'provisional', 'reason': 'Affected place requires review'}
    # A state, country or coarse region alone is not specific event geography.
    from freqinout.core.message_intelligence_items import _STATES, _STATE_NAMES
    place = left['place'].upper()
    coarse = place in _STATES or place in _STATE_NAMES or ',' not in place
    if coarse:
        return {'strength': 'provisional', 'reason': 'More specific affected geography is required'}
    explicit = bool(left['explicit_id'] and right['explicit_id'])
    distinctive = bool(left['distinctive'] and norm(left['distinctive']) == norm(right['distinctive']))
    if not explicit and not distinctive:
        return {'strength': 'provisional', 'reason': 'Same hazard and place do not identify one event'}
    return {'strength': 'suggested', 'reason': 'Matching event identity; analyst acceptance required'}


def new_member(evidence, scope):
    evidence = evidence_from_dict(asdict(evidence))
    if evidence.partition.startswith('excluded:') or not evidence.body_complete:
        raise ValueError('Conflicted, test or incomplete evidence cannot be linked')
    scope = str(scope).strip()
    if not scope or len(scope) > 240:
        raise ValueError('Name the affected assertion/place scope')
    return {'evidence': asdict(evidence), 'key': evidence.key, 'scope': scope}


def validate_members(members):
    if not 1 <= len(members) <= MAX_MEMBERS:
        raise ValueError('An incident needs between one and 500 evidence items')
    seen, partitions = set(), set()
    for member in members:
        ev = evidence_from_dict(member['evidence'])
        if new_member(ev, member['scope'])['key'] != member['key']:
            raise ValueError('Evidence fingerprint differs')
        if ev.item_id in seen:
            raise ValueError('An item cannot be duplicated inside one incident')
        seen.add(ev.item_id)
        partitions.add(ev.partition)
    if len(partitions) != 1:
        raise ValueError('Incidents cannot cross exercise/test partitions')
    return partitions.pop()


def accept_resolution(state, *, scope, evidence_key, quote, effective_ts):
    """Accept one scoped claim; never infer whole-incident closure from prose."""
    candidates = [m for m in state['members'] if m['key'] == evidence_key]
    if len(candidates) != 1 or candidates[0]['scope'] != scope:
        raise ValueError('Resolution must cite a current linked item in the affected scope')
    ev = evidence_from_dict(candidates[0]['evidence'])
    quote = str(quote).strip()
    if not quote or quote not in ev.text:
        raise ValueError('Select an exact source quote supporting this scoped resolution')
    clauses = [part.strip() for part in re.split(r'[\n;]|(?<=[.!?])\s+', ev.text) if part.strip()]
    supporting = [part for part in clauses if part.strip(' \r\n.!?;') == quote.strip(' \r\n.!?;')]
    if not supporting:
        raise ValueError('Select the complete source clause, including its subject and qualifiers')
    uncertain = r'\b(?:may|might|could|would|should|will|reportedly|allegedly|perhaps|possibly|likely|expected|planned|forecast|rumou?r|if|when|pending|believed|appears?)\b'
    if any('?' in part or re.search(uncertain, part, re.I) for part in supporting):
        raise ValueError('Uncertain, conditional or future restoration remains a review candidate')
    words = lambda value: set(re.findall(r'\b[a-z0-9]+\b', value.casefold()))
    scope_words = words(scope) - {'the', 'a', 'an', 'at', 'in', 'of', 'and', 'for', 'scope'}
    if not scope_words or not scope_words <= words(quote):
        raise ValueError('Resolution clause must name its affected scope')
    for clause in clauses:
        if clause in supporting:
            continue
        if scope_words & words(clause) and re.search(
                r'\b(?:closed|unavailable|outage|not restored|not reopened|blocked|unresolved|evacuating)\b', clause, re.I):
            raise ValueError('Conflicting affected-scope claims remain unresolved in this source')
    if re.search(r'\b(?:not|never|no longer|unconfirmed|unverified|partly|partially|some|except|still|only)\b', quote, re.I):
        raise ValueError('Qualified or negated restoration needs narrower source scope')
    if not re.search(r'\b(?:restored|reopened|all.clear|resolved|extinguished|lifted|ended)\b', quote, re.I):
        raise ValueError('The quote does not state restoration or resolution')
    effective_ts = float(effective_ts)
    if not math.isfinite(effective_ts) or effective_ts <= 0:
        raise ValueError('Resolution needs an explicit event time')
    if not ev.event_ts or effective_ts != ev.event_ts:
        raise ValueError('Resolution time must match its supporting source event time')
    latest = max((m['evidence']['event_ts'] for m in state['members'] if m['scope'] == scope), default=0)
    if effective_ts < latest:
        raise ValueError('A late older update cannot resolve newer affected-scope evidence')
    return {'scope': scope, 'evidence_key': evidence_key, 'quote': quote, 'effective_ts': effective_ts}


def incident_view(state, *, available_keys, now, quiet_seconds=86400, stale_seconds=259200):
    """A cache-only view; missing or expired evidence never means resolved."""
    members = [m for m in state['members'] if m['key'] in available_keys]
    topics = sorted({topic for m in members for topic in m['evidence']['topics']})
    latest = max((m['evidence']['event_ts'] for m in members), default=0)
    age = max(0, now - latest) if latest else None
    resolutions = {r['scope']: r for r in state.get('resolutions', [])
                   if r['evidence_key'] in available_keys
                   and any(m['key'] == r['evidence_key'] for m in members)}
    pending = sorted({r['scope'] for r in resolutions.values() if any(
        m['scope'] == r['scope'] and m['key'] != r['evidence_key'] and
        (not m['evidence']['event_ts'] or m['evidence']['event_ts'] > r['effective_ts']) for m in members)})
    scopes = sorted({m['scope'] for m in members})
    resolved = bool(scopes) and len(members) == len(state['members']) and all(s in resolutions for s in scopes)
    status = 'resolved' if resolved else state.get('status', 'unknown')
    if pending:
        status = 'unknown'
    if latest > now:
        status = 'unknown'
    if not members or len(members) != len(state['members']):
        status = 'unknown'
    elif not pending and not resolved and age is not None and age >= quiet_seconds:
        status = 'quiet'
    return {'incident_id': state['incident_id'], 'label': state['label'], 'revision': state['revision'],
            'partition': state['partition'], 'identity': state['identity'], 'topics': topics,
            'members': members, 'unavailable_members': len(state['members']) - len(members),
            'resolutions': list(resolutions.values()), 'status': status,
            'accepted_status': state.get('status','unknown'),
            'resolution_review_scopes': pending,
            'age_seconds': age, 'stale': age is None or age >= stale_seconds or latest > now or any(
                not m['evidence']['event_ts'] for m in members),
            'standing': bool(state.get('standing', False))}
