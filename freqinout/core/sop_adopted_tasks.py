"""Paired worker-owned review and explicit registration of adopted reminder work.

Reading never materializes duties. Reuse the existing calendar, manual and Local
Net owners; no scheduler, Settings, roster, radio or transmission mutations.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_calendar as calendar
from freqinout.core import sop_adoption_manual as manual
from freqinout.core import sop_adoption_linked as linked
from freqinout.core import sop_task_conditions as conditions
from freqinout.core import sop_condition_admission as admission
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc


def _now(value):
    return utc(value if value is not None else datetime.now(timezone.utc))


def _checked_arguments(kind,arguments):
    fields={'calendar':{'window_start','window_end','limit'},
            'manual':{'action_id','due_utc','window_end'},'linked':{'action_id'}}
    if not isinstance(kind,str) or kind not in fields or not isinstance(arguments,dict) or set(arguments)!=fields[kind]:
        raise CatalogError('Choose complete calendar, one-off or Local Net review fields.')
    for name,value in arguments.items():
        if name=='limit':continue
        if value is None and name=='window_end' and kind=='manual':continue
        if not isinstance(value,str) or not value or len(value)>128:
            raise CatalogError('Review valid bounded task identities and timezone-aware times.')
        if name=='action_id':owners.packages._uuid(value)
        else:
            try:utc(datetime.fromisoformat(value))
            except (TypeError,ValueError,OverflowError) as exc:
                raise CatalogError('Review valid timezone-aware task times.') from exc


def _review_conn(conn,identity,kind,adoption_id,arguments,now):
    owners.packages._uuid(adoption_id)
    adopted=calendar._current(conn,adoption_id)
    _checked_arguments(kind,arguments)
    procedure,local=owners._selected(adopted['model'],adopted['procedure_id'])
    selected={a['action_id'] for a in procedure['actions'] if
        a['cadence']['kind'] in {'daily','weekly'}} if kind=='calendar' else {arguments['action_id']}
    gates=conditions.review(conn,identity,adopted,now=now,action_ids=selected)
    if kind=='calendar':
        start,end=calendar._window(datetime.fromisoformat(arguments['window_start']),
                                  datetime.fromisoformat(arguments['window_end']),arguments['limit'])
        data=calendar._review(conn,adoption_id,start,end,arguments['limit'],_conditions=gates)
    elif kind=='manual':
        owners.packages._uuid(arguments['action_id'])
        due,end=manual._window(datetime.fromisoformat(arguments['due_utc']),
            datetime.fromisoformat(arguments['window_end']) if arguments['window_end'] else None)
        data=manual._review(conn,adoption_id,arguments['action_id'],due,end,_conditions=gates)
    elif kind=='linked':
        owners.packages._uuid(arguments['action_id'])
        data=linked._review(conn,adoption_id,arguments['action_id'],_conditions=gates)
    else:raise CatalogError('Choose calendar, one-off or existing Local Net work.')
    data=deepcopy(data)
    states={gate['state'] for gate in gates.values()}
    data['condition_state']=('not_required' if not states else 'current_source_reviewed' if 'Applicable' in states
        else 'unresolved' if 'Applicability needs review' in states else 'not_applicable')
    data.pop('review_sha256',None);data['review_sha256']=owners._hash(data)
    return dict(data=data,conditions=gates)


def _review(db,settings,kind,adoption_id,arguments,now):
    with admission._connection(db,settings) as (conn,identity):
        result=dict(format='commsplan.sop.task-review',version=1,kind=kind,adoption_id=adoption_id,
            arguments=deepcopy(arguments),reviewed_utc=now.isoformat(),profile_identity=identity,
            **_review_conn(conn,identity,kind,adoption_id,arguments,now))
        result['review_sha256']=owners._hash(result)
        return result


def review_calendar(db,settings,adoption_id,*,window_start,window_end,limit=500,now_utc=None):
    start,end=calendar._window(window_start,window_end,limit)
    return _review(db,settings,'calendar',adoption_id,
        dict(window_start=start.isoformat(),window_end=end.isoformat(),limit=limit),_now(now_utc))


def available_manual(db,settings,adoption_id,*,now_utc=None):
    owners.packages._uuid(adoption_id)
    with admission._connection(db,settings) as (conn,identity):
        adopted=calendar._current(conn,adoption_id)
        procedure,_=owners._selected(adopted['model'],adopted['procedure_id'])
        ids={a['action_id'] for a in procedure['actions'] if a['cadence']['kind']=='manual'}
        return dict(manual._choices(adopted,_conditions=conditions.review(conn,identity,adopted,now=_now(now_utc),action_ids=ids)),
                    profile_identity=deepcopy(identity))


def review_manual(db,settings,adoption_id,action_id,*,due_utc,window_end=None,now_utc=None):
    due,end=manual._window(due_utc,window_end)
    return _review(db,settings,'manual',adoption_id,
        dict(action_id=action_id,due_utc=due.isoformat(),window_end=end.isoformat() if end else None),_now(now_utc))


def review_linked(db,settings,adoption_id,action_id,*,now_utc=None):
    return _review(db,settings,'linked',adoption_id,dict(action_id=action_id),_now(now_utc))


def register_review(db,settings,reviewed,*,request_id,actor,reason,now_utc=None):
    """One explicit command; fresh source and ownership proof inside its write tx."""
    if not isinstance(reviewed,dict) or set(reviewed)!={
            'format','version','kind','adoption_id','arguments','reviewed_utc',
            'profile_identity','data','conditions','review_sha256'}:
        raise CatalogError('Review this procedure’s work before registering it.')
    if reviewed['format']!='commsplan.sop.task-review' or type(reviewed['version']) is not int or reviewed['version']!=1:
        raise CatalogError('This task review needs a compatible reader.')
    _checked_arguments(reviewed['kind'],reviewed['arguments'])
    if not isinstance(reviewed['reviewed_utc'],str):raise CatalogError('Review a timezone-aware task clock.')
    try:prepared=utc(datetime.fromisoformat(reviewed['reviewed_utc']))
    except (TypeError,ValueError,OverflowError) as exc:raise CatalogError('Review a timezone-aware task clock.') from exc
    proof=deepcopy(reviewed);digest=proof.pop('review_sha256')
    if owners._hash(proof)!=digest:raise CatalogError('This task review changed; review it again.')
    owners.packages._uuid(request_id)
    now=_now(now_utc)
    # Local receipt time is evidence, not caller command identity. A retry of
    # the same reviewed intent returns the original result without new work.
    intent,_=owners._command(request_id,'paired_task_registration',actor=actor,reason=reason,
                            now_utc=None,review_sha256=digest)
    with admission._connection(db,settings,write=True) as (conn,identity):
        if identity!=reviewed['profile_identity']:
            raise CatalogError('The reviewed profile changed; review its work again.')
        if owners._schema(conn):
            replay=owners._replayed(conn,request_id,intent)
            if replay is not None:return dict(replay,mode='reminder_only',commandable=False)
        if not prepared<=now<=prepared+timedelta(minutes=5):
            raise CatalogError('This task review expired or the clock moved backwards; review again.')
        current=_review_conn(conn,identity,reviewed['kind'],reviewed['adoption_id'],reviewed['arguments'],now)
        if current!={'data':reviewed['data'],'conditions':reviewed['conditions']}:
            raise CatalogError('Procedure, condition or linked source changed; review the current work again.')
        data=current['data'];stamp=now.isoformat()
        if reviewed['kind']=='calendar':
            result=calendar._register_batch(conn,data['items'],reviewed['adoption_id'],request_id,intent,stamp,
                truncated=data['truncated'],unresolved_actions=len(data['needs_review']))
            owners._record_command(conn,request_id,intent,result)
        elif reviewed['kind']=='manual':result=manual._create_conn(conn,data,request_id,intent,stamp)
        else:result=linked._register_conn(conn,data,request_id,intent,stamp)
        return dict(result,mode='reminder_only',commandable=False)
