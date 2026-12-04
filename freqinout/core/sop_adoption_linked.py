"""One explicitly selected canonical Local Net occurrence, without radio authority."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re

from freqinout.core import sop_adoption_calendar as source
from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core import sop_linked_source_epochs as epochs
from freqinout.core.local_net_store import LocalNetStore
from freqinout.core.local_net_recurrence import project_occurrences, occurrence_key
from freqinout.core.local_net_service import (_resource_status_from_values, _catalog_payload,
    _frequency_snapshot, _session_snapshot)
from freqinout.core.local_net_projection import _where
from freqinout.core.resource_catalog_store import ResourceCatalogStore
from freqinout.core.sop_content_catalog import CatalogError, MAX_BYTES
from freqinout.core.sop_occurrence_model import linked_occurrence, utc


def _row(conn, table, key, value):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
        raise CatalogError('Local Net source storage is not available; finish its setup first.')
    cursor=conn.execute('SELECT * FROM '+table+' WHERE '+key+'=?',(value,));row=cursor.fetchone()
    return dict(zip((r[0] for r in cursor.description),row)) if row else None


def _checked_schedule(raw):
    """Validate persisted scheduling fields before the forgiving legacy decoder."""
    try:
        for key in ('weekdays_json','month_weeks_json','exception_dates_json'):
            encoded=raw[key] or '[]'
            if not isinstance(encoded,str) or len(encoded.encode())>MAX_BYTES:raise ValueError()
            values=json.loads(encoded)
            if not isinstance(values,list):raise ValueError()
            if key=='exception_dates_json':
                if any(not isinstance(v,str) or date.fromisoformat(v).isoformat()!=v for v in values):raise ValueError()
            elif any(type(v) is not int for v in values):raise ValueError()
        if not isinstance(raw['local_start_time'],str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?',raw['local_start_time']):raise ValueError()
        for key in ('one_time_local_date','effective_start_date','effective_end_date','biweekly_anchor_date'):
            if raw[key] and date.fromisoformat(raw[key]).isoformat()!=raw[key]:raise ValueError()
        return LocalNetStore._decode_schedule(raw)
    except (KeyError,TypeError,ValueError,OverflowError) as exc:
        raise CatalogError('The Local Net has invalid scheduling data; review its configuration.') from exc


def _resolve(conn, reference, *, cache=None):
    if not isinstance(reference,str) or len(reference)>512 or reference.count('|')!=1:
        raise CatalogError('Choose an existing Local Net occurrence.')
    schedule_key,stamp=reference.split('|')
    try:
        instant=utc(datetime.fromisoformat(stamp))
    except (TypeError,ValueError) as exc:
        raise CatalogError('Choose a canonical Local Net occurrence time.') from exc
    if occurrence_key(schedule_key,instant)!=reference:
        raise CatalogError('Choose the exact existing Local Net occurrence reference.')
    raw=_row(conn,'local_net_schedules','local_net_schedule_key',schedule_key)
    if raw is None:raise CatalogError('The selected Local Net was removed.')
    try:
        schedule=_checked_schedule(raw)
        if not schedule.enabled:raise CatalogError('The selected Local Net is disabled.')
        candidates=project_occurrences(schedule,instant-timedelta(microseconds=1),horizon_days=2,limit=10)
        occurrence=next((item for item in candidates if item.occurrence_key==reference),None)
        if occurrence is None:raise CatalogError('The selected occurrence changed or was cancelled.')
        dismissed=_row(conn,'local_net_occurrence_state','occurrence_key',reference)
        if dismissed and dismissed['state']=='dismissed':raise CatalogError('The selected Local Net occurrence was dismissed.')
        frequency_row=_row(conn,'frequency_resources','frequency_resource_key',schedule.frequency_resource_key)
        frequency=ResourceCatalogStore._frequency_from_row(frequency_row) if frequency_row else None
        session_row=_row(conn,'net_directory_sessions','net_session_key',schedule.net_session_key) if schedule.net_session_key else None
        if session_row is not None:
            dates=json.loads(session_row['exception_dates_json'] or '[]')
            if not isinstance(dates,list) or any(not isinstance(v,str) or date.fromisoformat(v).isoformat()!=v for v in dates):raise ValueError()
        session=ResourceCatalogStore._session_from_row(session_row) if session_row else None
        if (not schedule.accepted_resource_version_hash or not schedule.accepted_snapshot_json
                or len(schedule.accepted_snapshot_json.encode())>MAX_BYTES
                or not isinstance(json.loads(schedule.accepted_snapshot_json),dict)
                or (schedule.net_session_key and not schedule.accepted_session_version_hash)):
            raise CatalogError('Review and accept this Local Net’s resource before linking it.')
        accepted=json.loads(schedule.accepted_snapshot_json)
        if (not isinstance(accepted.get('frequency'),dict)
                or accepted['frequency'].get('frequency_resource_key')!=schedule.frequency_resource_key
                or (schedule.net_session_key and (not isinstance(accepted.get('session'),dict)
                    or accepted['session'].get('net_session_key')!=schedule.net_session_key))):
            raise CatalogError('The Local Net’s accepted resource snapshot needs review.')
        expected_frequency=json.loads(owners._json(_frequency_snapshot(frequency)))
        expected_session=json.loads(owners._json(_session_snapshot(session))) if session else None
        if accepted['frequency']!=expected_frequency or (session and accepted['session']!=expected_session):
            raise CatalogError('The Local Net’s accepted resource contents need review.')
        health=_resource_status_from_values(schedule,frequency,session)
        if health.state!='current' or health.changed_fields:raise CatalogError('The selected Local Net’s resource needs review: '+health.message)
    except CatalogError:
        raise
    except (KeyError,TypeError,ValueError,OverflowError) as exc:
        raise CatalogError('The selected Local Net has invalid source data; review its configuration.') from exc
    definition=asdict(schedule)
    for key in ('next_occurrence_utc','created_utc','updated_utc'):definition.pop(key,None)
    definition['accepted_snapshot_json']=accepted
    keys=[('schedule',schedule_key),('occurrence',reference),('frequency',schedule.frequency_resource_key)]
    if schedule.net_session_key:keys.append(('session',schedule.net_session_key))
    payload=json.loads(owners._json(dict(schedule=definition,frequency=_catalog_payload(frequency),session=_catalog_payload(session) if session else None,
        source_generations=epochs.values(conn,keys,cache=cache))))
    return dict(reference=reference,revision=owners._hash(payload),schedule_key=schedule_key,name=schedule.name,
        start_utc=occurrence.start_utc.isoformat(),end_utc=occurrence.end_utc.isoformat(),
        service=schedule.service,group=schedule.operating_group_name,timezone=schedule.timezone_name,
        where_text=_where(frequency),definition_snapshot=payload,source_keys=json.loads(owners._json(keys)),commandable=False)


def current_source(conn, link, *, cache=None):
    if not isinstance(link,dict) or set(link)!={'reference','revision'}:
        raise CatalogError('Linked task is missing its immutable source reference.')
    cache={} if cache is None else cache
    key=('linked_local_net',link['reference'])
    if key not in cache:
        try:cache[key]=(_resolve(conn,link['reference'],cache=cache),None)
        except CatalogError as exc:cache[key]=(None,str(exc))
    current,reason=cache[key]
    if current is None:return False,reason
    if current['revision']!=link['revision']:
        return False,'The linked Local Net definition changed; review its accepted source.'
    head=conn.execute('SELECT revision FROM sop_occurrence_linked_heads WHERE source_id=?',(link['reference'],)).fetchone()
    if head is None or head[0]!=link['revision']:
        return False,'The linked source was cancelled or needs a fresh source review.'
    return True,''


def _review(conn, adoption_id, action_id, *, _conditions=None):
    source._schema(conn)
    snapshot=source._current(conn,adoption_id)
    procedure,local=owners._selected(snapshot['model'],snapshot['procedure_id'])
    action=next((a for a in procedure['actions'] if a['action_id']==action_id),None)
    from freqinout.core.sop_task_conditions import guard_for
    guard=guard_for(_conditions,action) if action is not None else None
    if (action is None or action_id not in local['enabled_actions'] or local['bindings'].get('responsibility') not in action['responsibilities']
            or (action['condition_levels']!='ALL' and guard is None) or action['cadence']['kind']!='linked_occurrence'):
        raise CatalogError('Choose an enabled unconditional linked step for this responsibility.')
    key=action['cadence']['binding']
    if snapshot['model']['document']['binding_definitions'].get(key,{}).get('type')!='local_net_occurrence_reference':
        raise CatalogError('This linked source type needs its own qualified owner adapter.')
    linked=_resolve(conn,local['bindings'].get(key))
    due=max(datetime.fromisoformat(linked['start_utc']),datetime.fromisoformat(snapshot['created_utc']))
    if guard:due=max(due,datetime.fromisoformat(guard['since_utc']))
    end=datetime.fromisoformat(linked['end_utc'])
    if end<=due:raise CatalogError('This Local Net ended before the procedure was adopted; choose a future occurrence.')
    group=local['bindings'].get('operating_group' if snapshot['category']=='HF' else 'local_group')
    role=local['bindings'].get('responsibility');scope=owners._hash([snapshot['category'],group,role])
    identity=dict(package_id=snapshot['model']['document']['package_id'],procedure_id=snapshot['procedure_id'],
        action_key=action_id,procedure_revision=str(snapshot['revision']),scope=scope,
        rule_revision=owners._hash(dict(kind='linked_occurrence',binding=key,condition_guard=guard) if guard else dict(kind='linked_occurrence',binding=key)))
    item=linked_occurrence(identity,linked['reference'],linked['revision'],due,window_end=end)
    item['metadata'].update(linked_local_net=dict(reference=linked['reference'],revision=linked['revision']),
        adopted_source=dict(entry_id=snapshot['entry_id'],procedure_id=snapshot['procedure_id'],revision=snapshot['revision'],
            definition_revision=source._definition(snapshot),logical_key=owners._hash(['linked',snapshot['entry_id'],snapshot['procedure_id'],action_id,scope,linked['reference']]),category=snapshot['category']),
        title=action['title'],instructions=action['instructions'],completion_text=action['completion_text'],
        common_instructions=snapshot['model']['document']['common_instructions'],group=group,responsibility=role,
        linked_name=linked['name'],linked_start_utc=linked['start_utc'],linked_end_utc=linked['end_utc'],
        linked_source_snapshot=linked)
    if guard:item['metadata']['condition_guard']=guard
    ledger._checked_occurrence(item)
    result=dict(review_version=1,adoption_id=adoption_id,action_id=action_id,linked_source=linked,item=item,
        condition_state='unresolved',mode='reminder_only',commandable=False)
    result['review_sha256']=owners._hash(result)
    return result


def review_linked(db_path, adoption_id, action_id):
    owners.packages._uuid(adoption_id);owners.packages._uuid(action_id)
    if not Path(db_path).is_file():raise CatalogError('No reminder-only procedure is adopted.')
    with closing(owners.packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN');return _review(conn,adoption_id,action_id)


def register_linked(db_path, reviewed, *, request_id, actor, reason, now_utc=None):
    if not isinstance(reviewed,dict) or type(reviewed.get('review_version')) is not int or reviewed['review_version']!=1:
        raise CatalogError('Review the existing Local Net before linking work.')
    proof=deepcopy(reviewed);claimed=proof.pop('review_sha256',None)
    if owners._hash(proof)!=claimed:raise CatalogError('Linked source review changed; review it again.')
    owners.packages._uuid(reviewed.get('adoption_id'));owners.packages._uuid(reviewed.get('action_id'))
    intent,recorded=owners._command(request_id,'linked_registration',actor=actor,reason=reason,now_utc=now_utc,review_sha256=claimed)
    if not Path(db_path).is_file():raise CatalogError('The linked procedure is no longer available.')
    with closing(owners.packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if owners._schema(conn):
            previous=owners._replayed(conn,request_id,intent)
            if previous is not None:return previous
        if _review(conn,reviewed['adoption_id'],reviewed['action_id'])!=reviewed:
            raise CatalogError('The linked net or procedure changed; review it again.')
        return _register_conn(conn,reviewed,request_id,intent,recorded)


def _register_conn(conn,reviewed,request_id,intent,recorded):
    """Caller owns a freshly rederived review in the same write transaction."""
    epochs.watch(conn,reviewed['linked_source']['source_keys'])
    ledger._schema(conn,create=True)
    link=reviewed['linked_source']
    receipt=dict(source_id=link['reference'],current_revision=link['revision'],actor=intent['actor'],observed_at=recorded)
    previous=conn.execute('SELECT content_json,content_sha256 FROM sop_occurrence_source_reviews WHERE request_id=?',(request_id,)).fetchone()
    frozen=(ledger._json(receipt),ledger._digest(receipt))
    if previous is not None and previous!=frozen:
        raise CatalogError('This linked-source request already records different evidence.')
    if previous is None:conn.execute('INSERT INTO sop_occurrence_source_reviews VALUES(?,?,?)',(request_id,*frozen))
    conn.execute('INSERT INTO sop_occurrence_linked_heads VALUES(?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET revision=excluded.revision,request_id=excluded.request_id,observed_at=excluded.observed_at',
        (link['reference'],link['revision'],request_id,recorded))
    result=source._register_batch(conn,[reviewed['item']],reviewed['adoption_id'],request_id,intent,recorded)
    conn.execute('CREATE INDEX IF NOT EXISTS sop_adoption_calendar_binding_occurrence ON sop_adoption_calendar_bindings(occurrence_id)')
    result.update(occurrence_id=result['occurrence_ids'][0],adoption_id=reviewed['adoption_id'],mode='reminder_only',commandable=False)
    owners._record_command(conn,request_id,intent,result)
    return result
