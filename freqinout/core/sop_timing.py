"""Station-local timing setup and illustrative, worker-built calendar previews."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from bisect import insort

from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import CalendarError, calendar_slots, utc, validate_rule

FIELDS = {
    'cp_calendar_start': {'type':'local_reference','required':'Choose a station-local start date before calendar adoption.', 'scope':'CommsPlan calendar start date; YYYY-MM-DD, inclusive.'},
    'cp_calendar_end': {'type':'local_reference','required':'Optional station-local end date.', 'scope':'CommsPlan calendar end date; YYYY-MM-DD, exclusive.'},
    'cp_task_window': {'type':'local_reference','required':'Choose a task window before calendar adoption; separate from report airtime.', 'scope':'CommsPlan calendar task window; integer minutes, 1 through 1440.'},
}


def binding_label(key):
    return {'cp_calendar_start':'Start date','cp_calendar_end':'End date',
            'cp_task_window':'Task window','procedure_timezone':'Time zone'}.get(key,key.replace('_',' ').capitalize())


def prepare_calendar_document(document, *, required=False):
    """Detached authoring metadata only; never changes source provenance/values."""
    doc = deepcopy(document)
    if 'legacy_review' in doc:
        if required:raise CatalogError('Legacy content keeps its original timing; use a reviewed calendar template.')
        return doc
    procedures = [p for p in doc.get('procedures',[]) if any(a.get('cadence',{}).get('kind') in {'daily','weekly'} for a in p.get('actions',[]))]
    if not procedures:return doc
    definitions = doc['binding_definitions']
    missing = FIELDS.keys()-definitions.keys()
    if len(definitions)+len(missing)>200:
        if required:raise CatalogError('This package has no room for calendar setup definitions; its content remains available.')
        return doc
    for key,definition in FIELDS.items():
        if key in definitions and definitions[key]!=definition:
            if required:raise CatalogError('Calendar setup names are already used by different package fields.')
            return deepcopy(document)
    definitions.update(deepcopy(FIELDS))
    for procedure in procedures:
        procedure['binding_keys'] += [key for key in FIELDS if key not in procedure['binding_keys']]
    return doc


def add_calendar_setup(model):
    result=deepcopy(model)
    result['document']=prepare_calendar_document(result['document'],required=True)
    return result


def validate_calendar_values(bindings):
    parsed={}
    for key in ('cp_calendar_start','cp_calendar_end'):
        if key not in bindings:continue
        value=bindings[key]
        try:day=date.fromisoformat(value)
        except (TypeError,ValueError) as exc:raise CatalogError('Calendar dates must be YYYY-MM-DD.') from exc
        if value!=day.isoformat():raise CatalogError('Calendar dates must be YYYY-MM-DD.')
        parsed[key]=day
    if 'cp_calendar_start' in parsed and 'cp_calendar_end' in parsed and parsed['cp_calendar_end']<=parsed['cp_calendar_start']:
        raise CatalogError('End date must be after the inclusive start date; leave it blank for no end date.')
    if 'cp_task_window' in bindings:
        value=bindings['cp_task_window']
        if not isinstance(value,str) or not value.isascii() or not value.isdigit() or not 1<=int(value)<=1440:
            raise CatalogError('Choose a task window from 1 through 1440 minutes; report airtime is separate.')


def rule_for_action(action, bindings, *, revision):
    """Translate only typed cadence pointers and private fields, never prose."""
    validate_calendar_values(bindings)
    cadence=action['cadence'];kind=cadence['kind']
    if kind not in {'daily','weekly'}:
        rule=dict(kind=kind,revision=revision)
        if kind=='on_entry':rule['applicable_set']=cadence['applicable_set']
        return validate_rule(rule)
    required=[('cp_calendar_start','Start date'),('cp_task_window','Task window'),
              (cadence['local_time_binding'],'Local time'),(cadence['timezone_binding'],'Time zone')]
    if kind=='weekly':required.append((cadence['weekdays_binding'],'Weekdays'))
    missing=[label for key,label in required if key not in bindings]
    if missing:raise CatalogError('Complete calendar setup: '+', '.join(missing)+'.')
    rule=dict(kind=kind,revision=revision,start_date=bindings['cp_calendar_start'],
        local_time=bindings[cadence['local_time_binding']],timezone=bindings[cadence['timezone_binding']],
        window_minutes=int(bindings['cp_task_window']))
    if bindings.get('cp_calendar_end'):rule['end_date']=bindings['cp_calendar_end']
    if kind=='weekly':
        rule['weekdays']=bindings[cadence['weekdays_binding']]
        if 'weekday_count' in cadence:rule['weekday_count']=cadence['weekday_count']
    return validate_rule(rule)


def preview_calendar(model, *, now_utc, procedure_id=None, days=56, limit=500):
    """Planning dates only. No database, condition acceptance or active obligations."""
    from freqinout.core.sop_procedure_service import _validated
    review,setup,_ = _validated(model,local_procedure_id=procedure_id)
    document=review.document()
    start=utc(now_utc)
    if type(days) is not int or not 1<=days<=56 or type(limit) is not int or not 1<=limit<=1000:
        raise CatalogError('Choose a bounded preview of at most eight weeks.')
    if 'legacy_review' in document:
        return dict(rows=(),issues=('Legacy timing is retained; use a calendar template for this preview.',),truncated=False,status='Legacy timing needs review.')
    try:end=start+timedelta(days=days)
    except OverflowError as exc:raise CatalogError('Preview is outside the supported calendar range.') from exc
    nearest,issues=[],[];total=0;seen_procedure=False
    for procedure in document['procedures']:
        if procedure_id is not None and procedure['procedure_id']!=procedure_id:continue
        seen_procedure=True
        local=setup[procedure['procedure_id']];bindings=local['bindings'];role=bindings.get('responsibility')
        if (any(action.get('cadence',{}).get('kind') in {'daily','weekly'} for action in procedure['actions'])
                and any(document['binding_definitions'].get(key)!=definition or key not in procedure['binding_keys'] for key,definition in FIELDS.items())):
            issues.append(procedure['name']+': add calendar setup before previewing dates.');continue
        if role not in procedure['responsibilities']:
            issues.append(procedure['name']+': choose a responsibility in Local setup.');continue
        for action in procedure['actions']:
            if action['action_id'] not in local['enabled_actions'] or role not in action['responsibilities']:continue
            if action['cadence']['kind'] not in {'daily','weekly'}:continue
            try:
                rule=rule_for_action(action,bindings,revision='preview')
                slots=calendar_slots(rule,start,end)
            except (CatalogError,CalendarError,ValueError) as exc:
                issues.append(action['title']+': '+str(exc));continue
            for slot in slots:
                levels=action['condition_levels']
                row=dict(slot,action=action['title'],procedure_id=procedure['procedure_id'],action_id=action['action_id'],
                    condition='All levels' if levels=='ALL' else 'MAGCON '+', '.join(map(str,levels)))
                total+=1
                # Retain the nearest dates across all selected actions, rather
                # than filling the cap with the first action's later dates.
                insort(nearest,(row['due_utc'],row['action'],total,row))
                if len(nearest)>limit:nearest.pop()
    if not seen_procedure:raise CatalogError('Selected procedure is no longer in this working SOP.')
    rows=[item[3] for item in nearest];truncated=total>limit
    period=f'{days//7} weeks' if days%7==0 else f'{days} days'
    status=(f'{len(rows)} planning dates in the next {period}. Not active obligations.' if rows
            else 'No planning dates in this period. Complete calendar setup or review the start date.')
    if issues:status+=' Some actions need setup.'
    if truncated:status+=' Preview limit reached.'
    return dict(rows=tuple(rows),issues=tuple(issues),truncated=truncated,status=status)
