"""Explicit one-off reminder requests from adopted manual SOP guidance.

No timer expands these steps. Creating or recording a reminder never commands a
radio/tool, validates recipient availability or confirms conditional authority.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from freqinout.core import sop_adoption_calendar as source
from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import manual_occurrence, utc


def _choices(snapshot, *, _conditions=None):
    procedure,local=owners._selected(snapshot['model'],snapshot['procedure_id'])
    steps,needs=[],[]
    role=local['bindings'].get('responsibility')
    for action in procedure['actions']:
        if action['action_id'] not in local['enabled_actions'] or role not in action['responsibilities']:
            continue
        from freqinout.core.sop_task_conditions import guard_for, reason_for
        guard=guard_for(_conditions,action)
        if action['condition_levels']!='ALL' and guard is None:
            needs.append(dict(action_id=action['action_id'],title=action['title'],reason=reason_for(_conditions,action)))
        elif action['cadence']['kind']!='manual':
            needs.append(dict(action_id=action['action_id'],title=action['title'],reason='Use this step’s calendar, entry or linked source review.'))
        else:
            steps.append(dict(action_id=action['action_id'],title=action['title'],purpose=action['purpose'],
                instructions=action['instructions'],completion_text=action['completion_text'],
                route_review_required=bool(action.get('route_policy')),mode='reminder_only',commandable=False))
            if guard:steps[-1]['condition_guard']=guard
    return dict(adoption_id=snapshot['adoption_id'],name=snapshot['name'],category=snapshot['category'],
        revision=snapshot['revision'],group=local['bindings'].get('operating_group' if snapshot['category']=='HF' else 'local_group'),
        responsibility=role,common_instructions=snapshot['model']['document']['common_instructions'],
        steps=steps,needs_review=needs,mode='reminder_only',commandable=False)


def available_steps(db_path, adoption_id):
    owners.packages._uuid(adoption_id)
    if not Path(db_path).is_file():
        raise CatalogError('No reminder-only procedure is adopted.')
    with closing(owners.packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN');source._schema(conn)
        return _choices(source._current(conn,adoption_id))


def _window(due, end):
    due=utc(due);end=utc(end) if end is not None else None
    if end is not None and (end<=due or end-due>timedelta(days=1)):
        raise CatalogError('Choose a deadline after the reminder time and within 24 hours.')
    return due,end


def _review(conn, adoption_id, action_id, due, end, *, _conditions=None):
    source._schema(conn)
    snapshot=source._current(conn,adoption_id)
    choices=_choices(snapshot,_conditions=_conditions)
    step=next((row for row in choices['steps'] if row['action_id']==action_id),None)
    if step is None:
        raise CatalogError('Choose an enabled manual step for this responsibility with unconditional guidance.')
    floor=max(datetime.fromisoformat(snapshot['created_utc']),datetime.fromisoformat(step['condition_guard']['since_utc'])) if step.get('condition_guard') else datetime.fromisoformat(snapshot['created_utc'])
    if due<floor:
        raise CatalogError('A new reminder cannot precede this procedure’s adoption.')
    result=dict(review_version=1,adoption_id=adoption_id,action_id=action_id,
        definition_revision=source._definition(snapshot),due_utc=due.isoformat(),window_end=end.isoformat() if end else None,
        step=step,condition_state='unresolved',mode='reminder_only',commandable=False)
    result['review_sha256']=owners._hash(result)
    return result


def review_manual(db_path, adoption_id, action_id, *, due_utc, window_end=None):
    owners.packages._uuid(adoption_id);owners.packages._uuid(action_id)
    due,end=_window(due_utc,window_end)
    if not Path(db_path).is_file():
        raise CatalogError('No reminder-only procedure is adopted.')
    with closing(owners.packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        return _review(conn,adoption_id,action_id,due,end)


def create_manual(db_path, reviewed, *, request_id, actor, reason, now_utc=None):
    if not isinstance(reviewed,dict) or type(reviewed.get('review_version')) is not int or reviewed['review_version']!=1:
        raise CatalogError('Review the selected manual reminder before creating it.')
    proof=deepcopy(reviewed);claimed=proof.pop('review_sha256',None)
    if owners._hash(proof)!=claimed:
        raise CatalogError('Manual reminder changed; review it again before creating it.')
    owners.packages._uuid(reviewed.get('adoption_id'));owners.packages._uuid(reviewed.get('action_id'))
    try:
        due,end=_window(datetime.fromisoformat(reviewed['due_utc']),
            datetime.fromisoformat(reviewed['window_end']) if reviewed['window_end'] is not None else None)
    except (KeyError,TypeError,ValueError) as exc:
        raise CatalogError('Review a valid reminder time and optional deadline.') from exc
    intent,recorded=owners._command(request_id,'manual_reminder',actor=actor,reason=reason,now_utc=now_utc,review_sha256=claimed)
    if not Path(db_path).is_file():
        raise CatalogError('The reviewed procedure is no longer available.')
    with closing(owners.packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if owners._schema(conn):
            previous=owners._replayed(conn,request_id,intent)
            if previous is not None:return previous
        if _review(conn,reviewed['adoption_id'],reviewed['action_id'],due,end)!=reviewed:
            raise CatalogError('Procedure ownership or manual guidance changed; review it again.')
        return _create_conn(conn,reviewed,request_id,intent,recorded)


def _create_conn(conn,reviewed,request_id,intent,recorded):
    """Caller owns a freshly rederived review in the same write transaction."""
    due,end=_window(datetime.fromisoformat(reviewed['due_utc']),
                    datetime.fromisoformat(reviewed['window_end']) if reviewed['window_end'] else None)
    snapshot=source._current(conn,reviewed['adoption_id'])
    procedure,local=owners._selected(snapshot['model'],snapshot['procedure_id'])
    group=local['bindings'].get('operating_group' if snapshot['category']=='HF' else 'local_group')
    role=local['bindings'].get('responsibility')
    scope=owners._hash([snapshot['category'],group,role])
    identity=dict(package_id=snapshot['model']['document']['package_id'],procedure_id=snapshot['procedure_id'],
        action_key=reviewed['action_id'],procedure_revision=str(snapshot['revision']),scope=scope,
        rule_revision=owners._hash(dict(kind='manual',condition_guard=reviewed['step']['condition_guard'])) if reviewed['step'].get('condition_guard') else owners._hash(dict(kind='manual')))
    occurrence=manual_occurrence(identity,request_id,due,window_end=end)
    occurrence['metadata'].update(adopted_source=dict(entry_id=snapshot['entry_id'],procedure_id=snapshot['procedure_id'],
        revision=snapshot['revision'],definition_revision=reviewed['definition_revision'],
        logical_key=owners._hash(['manual',snapshot['entry_id'],snapshot['procedure_id'],reviewed['action_id'],scope,request_id]),
        category=snapshot['category']),title=reviewed['step']['title'],instructions=reviewed['step']['instructions'],
        completion_text=reviewed['step']['completion_text'],common_instructions=snapshot['model']['document']['common_instructions'],
        group=group,responsibility=role)
    if reviewed['step'].get('condition_guard'):occurrence['metadata']['condition_guard']=deepcopy(reviewed['step']['condition_guard'])
    ledger._checked_occurrence(occurrence)
    source._schema(conn,create=True);ledger._schema(conn,create=True)
    ledger._insert(conn,occurrence);source._bind(conn,occurrence,reviewed['adoption_id'],request_id,recorded)
    result=dict(occurrence_id=occurrence['occurrence_id'],adoption_id=reviewed['adoption_id'],mode='reminder_only')
    owners._record_command(conn,request_id,intent,result)
    return result
