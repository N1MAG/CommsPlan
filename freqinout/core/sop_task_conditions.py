"""Current accepted posture for non-entry reminder duties, never RF authority.

Only a paired attached profile may qualify conditional work. The acceptance
instant is the operator's committed decision time, never the source log clock.
"""
from copy import deepcopy
from datetime import datetime
import re
import sqlite3

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_condition as entry
from freqinout.core import sop_condition_admission as admission
from freqinout.core import sop_condition_store as facts
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc


def review(conn, profile_identity, adopted, *, now, action_ids=None):
    """Detached action gates, rederived again by the explicit registration owner."""
    now=utc(now)
    procedure,local=owners._selected(adopted['model'],adopted['procedure_id'])
    if now<datetime.fromisoformat(adopted['created_utc']):
        raise CatalogError('The clock precedes procedure adoption; review the clock before scheduling duties.')
    role=local['bindings'].get('responsibility')
    actions=[a for a in procedure['actions'] if a['condition_levels']!='ALL'
        and a['action_id'] in local['enabled_actions'] and role in a['responsibilities']
        and (action_ids is None or a['action_id'] in action_ids)]
    if not actions:return {}
    scope=dict(group=normalize_logical_group_name(local['bindings'].get(
        'operating_group' if adopted['category']=='HF' else 'local_group','')),
        region=str(local['bindings'].get('region','')).strip().upper())
    state=entry._posture(conn,profile_identity,scope,now,{})
    since=datetime.fromisoformat(adopted['created_utc'])
    if state['source_token'] is not None:
        for kind,region in [('national','')]+([('regional',scope['region'])] if scope['region'] else []):
            fact=facts._load(conn,facts._scope(scope['group'],region,kind))
            if fact is None:continue
            reference=fact['evidence_ref']
            if not reference.startswith('sop-condition:'):raise CatalogError('Review the accepted condition source before scheduling duties.')
            row=admission._read_document(conn,'sop_condition_admissions','evidence_id',reference.split(':',1)[1],
                                         ('document_json','document_sha256'))
            if row is None or row[0].get('application',{}).get('decision')!='accepted':
                raise CatalogError('Condition acceptance history needs review before scheduling duties.')
            accepted=utc(datetime.fromisoformat(row[0]['application']['recorded_utc']))
            if accepted>now:raise CatalogError('The clock precedes condition acceptance; review the clock before scheduling duties.')
            since=max(since,accepted)
    result={}
    for action in actions:
        levels=action['condition_levels']
        known=state['source_token'] is not None and state['posture']['state']=='Known'
        eligible=known and state['posture']['effective_level'] in levels
        guard=dict(version=1,scope=scope,levels=deepcopy(levels),source_token=state['source_token'],
                   since_utc=since.isoformat(),profile_identity=deepcopy(profile_identity)) if eligible else None
        reason=('Current condition does not make this duty applicable.' if known else
                'Current accepted condition source authority needs review; no conditional duty was generated.')
        result[action['action_id']]=dict(guard=guard,reason='' if eligible else reason,
            state='Applicable' if eligible else 'Not applicable' if known else 'Applicability needs review')
    return result


def guard_for(conditions, action):
    if action['condition_levels']=='ALL':return None
    context=(conditions or {}).get(action['action_id'],{})
    return deepcopy(context.get('guard'))


def reason_for(conditions, action):
    return (conditions or {}).get(action['action_id'],{}).get('reason') or 'Condition evidence is unresolved; no conditional task was generated.'



def validate_source(item,adopted):
    """Frozen action kind determines required proof, never optional metadata."""
    from freqinout.core.sop_timing import rule_for_action
    procedure,local=owners._selected(adopted['model'],adopted['procedure_id'])
    action=next((a for a in procedure['actions'] if a['action_id']==item['identity']['action_key']),None)
    expected_scope=dict(group=normalize_logical_group_name(local['bindings'].get(
        'operating_group' if adopted['category']=='HF' else 'local_group','')),
        region=str(local['bindings'].get('region','')).strip().upper())
    if (action is None or action['action_id'] not in local['enabled_actions']
            or local['bindings'].get('responsibility') not in action['responsibilities']
            or action['cadence']['kind']!=item['kind']
            or item['identity']['package_id']!=adopted['model']['document']['package_id']
            or item['identity']['procedure_id']!=adopted['procedure_id']
            or item['identity']['procedure_revision']!=str(adopted['revision'])):
        raise CatalogError('Adopted duty identity does not match its frozen action.')
    metadata=item['metadata']
    if item['kind']=='linked_occurrence':
        link=metadata.get('linked_local_net')
        if (not isinstance(link,dict) or set(link)!={'reference','revision'}
                or (link['reference'],link['revision'])!=(metadata.get('source_id'),metadata.get('source_revision'))
                or local['bindings'].get(action['cadence']['binding'])!=link['reference']):
            raise CatalogError('Linked duty is missing its canonical source proof.')
    elif 'linked_local_net' in metadata:
        raise CatalogError('This duty has an unexpected linked source proof.')
    if item['kind']=='on_entry':
        source=metadata.get('condition_source')
        if (not isinstance(source,dict) or set(source)!={'identity_key','episode_id','scope','levels'}
                or source['identity_key']!=owners._hash(item['identity'])
                or not isinstance(source['episode_id'],str) or not re.fullmatch('[a-f0-9]{64}',source['episode_id'])
                or source['scope']!=expected_scope or source['levels']!=action['cadence']['applicable_set']
                or 'condition_guard' in metadata):
            raise CatalogError('Entry duty is missing its condition episode source proof.')
        return
    if 'condition_source' in metadata:
        raise CatalogError('This duty has an unexpected condition-entry proof.')
    if action['condition_levels']=='ALL':
        if 'condition_guard' in metadata:raise CatalogError('Unconditional duty has unexpected condition source metadata.')
        return
    guard=metadata.get('condition_guard')
    if (not isinstance(guard,dict) or set(guard)!={'version','scope','levels','source_token','since_utc','profile_identity'}
            or type(guard['version']) is not int or guard['version']!=1
            or guard['levels']!=action['condition_levels']
            or guard['scope']!=expected_scope or action['cadence']['kind']!=item['kind']
            or not isinstance(guard['since_utc'],str) or len(guard['since_utc'])>128
            or not isinstance(guard['source_token'],str) or not re.fullmatch('[a-f0-9]{64}',guard['source_token'])
            or not isinstance(guard['profile_identity'],list) or len(guard['profile_identity'])!=2
            or any(not isinstance(pair,list) or len(pair)!=2 or any(type(v) is not int or v<0 for v in pair)
                   for pair in guard['profile_identity'])):
        raise CatalogError('Conditional duty source metadata needs review; its history was preserved.')
    since=utc(datetime.fromisoformat(guard['since_utc']))
    if since<datetime.fromisoformat(adopted['created_utc']) or datetime.fromisoformat(item['due_utc'])<since:
        raise CatalogError('Conditional duty time precedes its reviewed acceptance or adoption.')
    kind=action['cadence']['kind']
    if kind in {'daily','weekly'}:
        rule=rule_for_action(action,local['bindings'],revision='review')
        expected=owners._hash(dict(rule={k:v for k,v in rule.items() if k!='revision'},condition_guard=guard))
    elif kind=='manual':expected=owners._hash(dict(kind='manual',condition_guard=guard))
    elif kind=='linked_occurrence':expected=owners._hash(dict(kind=kind,binding=action['cadence']['binding'],condition_guard=guard))
    else:raise CatalogError('This conditional duty uses an unsupported source adapter.')
    if expected!=item['identity']['rule_revision']:
        raise CatalogError('Conditional duty source metadata does not match its immutable rule.')


def current_source(conn,item,*,now,cache=None):
    """Immutable source proof must still qualify before preparation/reopening."""
    cache={} if cache is None else cache
    try:
        guard=item['metadata']['condition_guard']
        if (not isinstance(guard,dict) or set(guard)!={'version','scope','levels','source_token','since_utc','profile_identity'}
                or type(guard['version']) is not int or guard['version']!=1
                or not isinstance(guard['source_token'],str) or not re.fullmatch('[a-f0-9]{64}',guard['source_token'])):
            raise CatalogError('Conditional duty source proof needs review.')
        identity=entry._profile_identity(conn)
        if identity!=guard['profile_identity']:return False,'The confirmed profile changed; review this conditional duty again.'
        source=item['metadata']['adopted_source']
        owner=owners._owner(conn,source['category'])
        if owner is None:return False,'The procedure is no longer adopted.'
        key=('conditional-task-gates',owner['adoption_id'])
        if key not in cache:cache[key]=review(conn,identity,owner,now=now)
        current=cache[key].get(item['identity']['action_key'])
        if current is None or current['guard']!=guard:
            return False,(current or {}).get('reason') or 'Condition source changed; review the current duty before preparing it.'
        if datetime.fromisoformat(item['due_utc'])<utc(datetime.fromisoformat(guard['since_utc'])):
            return False,'A conditional duty cannot precede its accepted condition or procedure adoption.'
        return True,''
    except (CatalogError,sqlite3.Error,KeyError,TypeError,ValueError,AttributeError):
        return False,'Conditional duty evidence or its confirmed Settings profile needs review.'
