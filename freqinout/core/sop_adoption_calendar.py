"""Worker-owned calendar registration for explicitly adopted reminder procedures.

This is an inert source/ledger boundary, not condition, scheduler or RF authority.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_occurrence_store as ledger
from freqinout.core import sop_procedure_service as library
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import CalendarError, calendar_occurrences, utc
from freqinout.core.sop_timing import rule_for_action

_TABLES = {
    'sop_adoption_calendar_meta': {'singleton','version'},
    'sop_adoption_calendar_index': {'occurrence_id','adoption_id','definition_revision','logical_key','category','due_utc','last_kind','prepared'},
    'sop_adoption_calendar_bindings': {'sequence','occurrence_id','adoption_id','request_id','recorded_utc'},
}
_CLOSED = {'Performed','Skipped'}
_PROTECTED = {'In progress','Deferred','Applicability needs review'}


def _triggers():
    return {f'sop_adoption_calendar_bindings_{event.lower()}':
        f"CREATE TRIGGER sop_adoption_calendar_bindings_{event.lower()} BEFORE {event} ON sop_adoption_calendar_bindings BEGIN SELECT RAISE(ABORT,'Adopted task binding history is immutable.'); END"
        for event in ('UPDATE','DELETE')}


def _schema(conn, *, create=False):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES.keys()
    if not present and not create:
        return False
    if present:
        if present != _TABLES.keys():
            raise CatalogError('Adopted task source storage is incomplete; history was preserved.')
        for table, fields in _TABLES.items():
            if not fields <= {r[1] for r in conn.execute('PRAGMA table_info('+table+')')}:
                raise CatalogError('Adopted task source storage needs a compatible reader.')
        if conn.execute('SELECT version FROM sop_adoption_calendar_meta WHERE singleton=1').fetchone() != (1,):
            raise CatalogError('Adopted task source storage needs a compatible reader.')
        stored=dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        if any(stored.get(name)!=sql for name,sql in _triggers().items()):
            raise CatalogError('Adopted task history protections changed; review compatibility before continuing.')
        return True
    conn.execute('CREATE TABLE sop_adoption_calendar_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
    conn.execute('INSERT INTO sop_adoption_calendar_meta VALUES(1,1)')
    conn.execute("CREATE TABLE sop_adoption_calendar_index(occurrence_id TEXT PRIMARY KEY,adoption_id TEXT NOT NULL,definition_revision TEXT NOT NULL,logical_key TEXT NOT NULL,category TEXT NOT NULL,due_utc TEXT NOT NULL,last_kind TEXT NOT NULL,prepared INTEGER NOT NULL CHECK(prepared IN (0,1)))")
    conn.execute('CREATE INDEX sop_adoption_calendar_slot ON sop_adoption_calendar_index(logical_key,last_kind)')
    conn.execute('CREATE INDEX sop_adoption_calendar_prepared ON sop_adoption_calendar_index(logical_key,prepared)')
    conn.execute('CREATE INDEX sop_adoption_calendar_due ON sop_adoption_calendar_index(due_utc,occurrence_id)')
    conn.execute('CREATE TABLE sop_adoption_calendar_bindings(sequence INTEGER PRIMARY KEY AUTOINCREMENT,occurrence_id TEXT NOT NULL,adoption_id TEXT NOT NULL,request_id TEXT NOT NULL,recorded_utc TEXT NOT NULL)')
    conn.execute('CREATE INDEX sop_adoption_calendar_binding_occurrence ON sop_adoption_calendar_bindings(occurrence_id)')
    for sql in _triggers().values():conn.execute(sql)
    return True


def _window(start, end, limit):
    start, end = utc(start), utc(end)
    if end <= start or end-start > timedelta(days=56):
        raise CatalogError('Choose an ordered calendar window of at most 56 days.')
    if type(limit) is not int or not 1 <= limit <= 500:
        raise CatalogError('Choose a calendar page of 1 through 500 items.')
    return start, end


def _definition(snapshot):
    return owners._hash(dict(model=snapshot['model'],procedure_id=snapshot['procedure_id']))


def _snapshot(conn, identity, cache):
    key=('snapshot',identity)
    if key not in cache:cache[key]=owners._load(conn,identity)
    return cache[key]


def _snapshot_digest(snapshot,cache):
    key=('definition',snapshot['adoption_id'])
    if key not in cache:cache[key]=_definition(snapshot)
    return cache[key]


def _cached_owner(conn,category,cache):
    key=('owner',category)
    if key not in cache:
        row=conn.execute('SELECT adoption_id FROM sop_adoption_owners WHERE category=?',(category,)).fetchone()
        cache[key]=_snapshot(conn,row[0],cache) if row else None
        if cache[key] is not None and cache[key]['category']!=category:
            raise CatalogError('Adopted owner category does not match its immutable procedure.')
    return cache[key]


def _current(conn, adoption_id):
    if not owners._schema(conn):
        raise CatalogError('No reminder-only procedure is adopted.')
    data = owners._load(conn, adoption_id)
    current = owners._owner(conn, data['category'])
    if current is None or current['adoption_id'] != adoption_id:
        raise CatalogError('This procedure is no longer the adopted owner; refresh before continuing.')
    return data


def _review(conn, adoption_id, start, end, limit, *, _conditions=None):
    _schema(conn)  # Existing source history must be healthy; reads never DDL.
    snapshot = _current(conn, adoption_id)
    procedure, local = owners._selected(snapshot['model'], snapshot['procedure_id'])
    definition = _definition(snapshot)
    group = local['bindings'].get('operating_group' if snapshot['category']=='HF' else 'local_group')
    role = local['bindings'].get('responsibility')
    scope = owners._hash([snapshot['category'],group,role])
    begin = max(start, datetime.fromisoformat(snapshot['created_utc']))
    rows, needs = [], []
    # At most 200 actions x 57 local days. The public result is bounded and is
    # the earliest prefix across actions, rather than the first action's page.
    for action in procedure['actions']:
        if action['action_id'] not in local['enabled_actions'] or role not in action['responsibilities']:
            continue
        from freqinout.core.sop_task_conditions import guard_for, reason_for
        guard=guard_for(_conditions,action)
        why = None
        if action['condition_levels'] != 'ALL' and guard is None:
            why = reason_for(_conditions,action)
        elif action['cadence']['kind'] not in {'daily','weekly'}:
            why = 'Manual, entry and linked work need their explicit source review.'
        if why:
            needs.append(dict(action_id=action['action_id'],title=action['title'],reason=why));continue
        try:
            rule = rule_for_action(action, local['bindings'], revision='review')
        except (CatalogError, CalendarError, ValueError) as exc:
            needs.append(dict(action_id=action['action_id'],title=action['title'],reason=str(exc)));continue
        rule_data={k:v for k,v in rule.items() if k!='revision'}
        rule['revision'] = owners._hash(dict(rule=rule_data,condition_guard=guard) if guard else rule_data)
        action_begin=max(begin,datetime.fromisoformat(guard['since_utc'])) if guard else begin
        identity = dict(package_id=snapshot['model']['document']['package_id'],procedure_id=snapshot['procedure_id'],
            action_key=action['action_id'],procedure_revision=str(snapshot['revision']),scope=scope,rule_revision=rule['revision'])
        for item in calendar_occurrences(identity,rule,action_begin,end) if action_begin<end else ():
            logical = owners._hash([snapshot['entry_id'],snapshot['procedure_id'],action['action_id'],scope,item['metadata']['calendar']['local_date']])
            item['metadata'].update(adopted_source=dict(entry_id=snapshot['entry_id'],procedure_id=snapshot['procedure_id'],
                revision=snapshot['revision'],definition_revision=definition,logical_key=logical,category=snapshot['category']),
                title=action['title'],instructions=action['instructions'],completion_text=action['completion_text'],
                common_instructions=snapshot['model']['document']['common_instructions'],group=group,responsibility=role)
            if guard:item['metadata']['condition_guard']=deepcopy(guard)
            rows.append(item)
    rows.sort(key=lambda r:(r['due_utc'],r['occurrence_id']))
    for item in rows[:limit]:ledger._checked_occurrence(item)
    result = dict(review_version=1,adoption_id=adoption_id,definition_revision=definition,
        window_start=start.isoformat(),window_end=end.isoformat(),limit=limit,items=rows[:limit],
        needs_review=needs,truncated=len(rows)>limit,condition_state='unresolved',mode='reminder_only')
    result['review_sha256'] = owners._hash(result)
    return result


def review_calendar(db_path, adoption_id, *, window_start, window_end, limit=500):
    owners.packages._uuid(adoption_id)
    start,end = _window(window_start,window_end,limit)
    if not Path(db_path).is_file():
        raise CatalogError('No reminder-only procedure is adopted.')
    with closing(owners.packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        return _review(conn,adoption_id,start,end,limit)


def _indexed(conn, occurrence_id, now, *, cache=None):
    cache={} if cache is None else cache
    row = conn.execute('SELECT adoption_id,definition_revision,logical_key,category,due_utc,last_kind,prepared FROM sop_adoption_calendar_index WHERE occurrence_id=?',(occurrence_id,)).fetchone()
    if row is None:
        raise CatalogError('Adopted task is missing its source index; history was preserved.')
    item = ledger._load(conn,occurrence_id,now,event_limit=0)
    source = item['metadata'].get('adopted_source')
    if not isinstance(source,dict) or (source.get('definition_revision'),source.get('logical_key'),source.get('category'),item['due_utc']) != row[1:5]:
        raise CatalogError('Adopted task source index does not match its immutable evidence.')
    link=item['metadata'].get('linked_local_net')
    if link is not None and (not isinstance(link,dict) or set(link)!={'reference','revision'}
            or item['kind']!='linked_occurrence'
            or (link['reference'],link['revision'])!=(item['metadata'].get('source_id'),item['metadata'].get('source_revision'))):
        raise CatalogError('Linked task references do not match their immutable occurrence.')
    if (row[5] not in set(ledger._STATES)|{'open'} or bool(row[6]) != item['prepared']
            or ledger._STATES.get(row[5],item['temporal_status']) != item['status']):
        raise CatalogError('Adopted task outcome index does not match its immutable evidence.')
    adopted = _snapshot(conn,row[0],cache)
    if (_snapshot_digest(adopted,cache) != row[1] or adopted['category']!=row[3] or adopted['entry_id'] != source.get('entry_id')
            or adopted['procedure_id'] != source.get('procedure_id') or adopted['revision'] != source.get('revision')):
        raise CatalogError('Adopted task binding does not match its immutable procedure.')
    # Required source proof follows the immutable action kind, never optional
    # metadata presence. Missing conditional/entry/linked proof fails closed.
    from freqinout.core.sop_task_conditions import validate_source
    validate_source(item,adopted)
    return item,row


def _effective(conn, item, index, *, cache=None, now=None):
    cache={} if cache is None else cache
    owner = _cached_owner(conn,index[3],cache)
    eligible = bool(owner and owner['adoption_id']==index[0] and _snapshot_digest(owner,cache)==index[1])
    why='' if eligible else 'The adopted procedure changed or was deactivated.'
    if eligible and 'linked_local_net' in item['metadata']:
        from freqinout.core.sop_adoption_linked import current_source
        eligible,why=current_source(conn,item['metadata']['linked_local_net'],cache=cache)
    conditional_hold = eligible and any(key in item['metadata'] for key in ('condition_source','condition_guard'))
    if conditional_hold:
        if 'condition_source' in item['metadata']:
            from freqinout.core.sop_adoption_condition import current_source
        else:
            from freqinout.core.sop_task_conditions import current_source
        eligible,why=current_source(conn,item,now=now or datetime.now().astimezone(),cache=cache)
    status = item['status']
    gate=cache.get(('conditional-task-gates',owner['adoption_id']),{}).get(item['identity']['action_key'],{}) if owner else {}
    suppressed=('condition_guard' in item['metadata'] and gate.get('state')=='Not applicable')
    if not eligible and status not in _CLOSED|{'Superseded'}:
        status = ('Superseded' if suppressed and not item['prepared'] and status not in _PROTECTED else
            'Applicability needs review' if conditional_hold or item['prepared'] or status in _PROTECTED else 'Superseded')
    if status not in _CLOSED|{'Superseded'}:
        other=conn.execute("SELECT occurrence_id FROM sop_adoption_calendar_index WHERE logical_key=? AND last_kind IN ('performed','skipped') AND occurrence_id!=? ORDER BY rowid DESC LIMIT 1",(index[2],item['occurrence_id'])).fetchone()
        if other:
            _indexed(conn,other[0],datetime.fromisoformat(item['due_utc']),cache=cache)
            status='Applicability needs review'
            why='Original work for this logical slot was closed; review the replacement.'
    return dict(item,source_adoption_id=index[0],source_current=eligible,
        eligible=eligible and status not in _CLOSED|{'Superseded','Applicability needs review'},effective_status=status,
        mode='reminder_only',commandable=False,source_reason=why)


def _bind(conn, occurrence, adoption_id, request_id, recorded):
    source = occurrence['metadata']['adopted_source']
    values = (occurrence['occurrence_id'],adoption_id,source['definition_revision'],source['logical_key'],source['category'],occurrence['due_utc'])
    conn.execute("INSERT INTO sop_adoption_calendar_index VALUES(?,?,?,?,?,?,'open',0) ON CONFLICT(occurrence_id) DO UPDATE SET adoption_id=excluded.adoption_id",values)
    conn.execute('INSERT INTO sop_adoption_calendar_bindings(occurrence_id,adoption_id,request_id,recorded_utc) VALUES(?,?,?,?)',
        (occurrence['occurrence_id'],adoption_id,request_id,recorded))


def _register_batch(conn, items, adoption_id, request_id, intent, recorded, *, truncated=False, unresolved_actions=0):
    """Private shared ledger operation; caller owns a freshly rederived source review."""
    result=dict(inserted=0,existing=0,retained=0,needs_review=0,occurrence_ids=[],
        unresolved_actions=unresolved_actions,truncated=truncated)
    if items:
        _schema(conn,create=True);ledger._schema(conn,create=True)
    stamp=datetime.fromisoformat(recorded)
    cache={}
    for item in items:
        source=item['metadata']['adopted_source']
        # Check the entire logical slot through an index before a candidate
        # shortcut. No first-page cutoff can hide completed/prepared work.
        closed_ids=conn.execute("SELECT occurrence_id FROM sop_adoption_calendar_index WHERE logical_key=? AND last_kind IN ('performed','skipped') ORDER BY rowid DESC LIMIT 1",(source['logical_key'],)).fetchall()
        protected_ids=conn.execute("SELECT occurrence_id FROM sop_adoption_calendar_index WHERE logical_key=? AND last_kind NOT IN ('performed','skipped','superseded') AND (prepared=1 OR last_kind IN ('in_progress','deferred','review_required')) ORDER BY rowid DESC LIMIT 1",(source['logical_key'],)).fetchall()
        closed=[_indexed(conn,ident,stamp,cache=cache) for (ident,) in closed_ids]
        protected=[_indexed(conn,ident,stamp,cache=cache) for (ident,) in protected_ids]
        if closed:
            result['retained']+=1;result['occurrence_ids'].append(closed[-1][0]['occurrence_id']);continue
        if protected:
            same=next((p for p in protected if p[0]['occurrence_id']==item['occurrence_id'] and p[1][0]==adoption_id),None)
            key='existing' if same else 'needs_review'
            result[key]+=1;result['occurrence_ids'].append((same or protected[-1])[0]['occurrence_id']);continue
        # Superseded history is not walked to obtain the current slot. At
        # most one pending revision should exist; detect corrupt excess
        # conservatively rather than materializing arbitrary history.
        pending=conn.execute("SELECT occurrence_id FROM sop_adoption_calendar_index WHERE logical_key=? AND last_kind NOT IN ('performed','skipped','superseded') LIMIT 1001",(source['logical_key'],)).fetchall()
        if len(pending)>1000:raise CatalogError('This logical task slot needs source-history review.')
        prior_ids={ident for (ident,) in pending}
        if conn.execute('SELECT 1 FROM sop_adoption_calendar_index WHERE occurrence_id=?',(item['occurrence_id'],)).fetchone():prior_ids.add(item['occurrence_id'])
        previous=[_indexed(conn,ident,stamp,cache=cache) for ident in sorted(prior_ids)]
        if (datetime.fromisoformat(item['due_utc'])<=stamp
                and any(index[0]!=adoption_id for _,index in previous)):
            result['needs_review']+=1
            result['occurrence_ids'].append(previous[-1][0]['occurrence_id'])
            continue
        same=next((p for p in previous if p[0]['occurrence_id']==item['occurrence_id']),None)
        if same and same[0]['status']=='Superseded':
            result['needs_review']+=1;result['occurrence_ids'].append(item['occurrence_id']);continue
        for old,index in previous:
            if old['occurrence_id']==item['occurrence_id'] or old['status']=='Superseded':continue
            event=ledger._event(owners._hash([request_id,old['occurrence_id'],'superseded']),old['occurrence_id'],'superseded',
                actor=intent['actor'],attempt_id=request_id,recorded_at=stamp,reason='Replaced by an explicitly reviewed procedure revision.')
            ledger._append(conn,event,_source_review=adoption_id)
        if same:
            ledger._insert(conn,item)
            if same[1][0]!=adoption_id:_bind(conn,item,adoption_id,request_id,recorded)
            result['existing']+=1
        else:
            ledger._insert(conn,item);_bind(conn,item,adoption_id,request_id,recorded);result['inserted']+=1
        result['occurrence_ids'].append(item['occurrence_id'])
    return result


def register_calendar(db_path, reviewed, *, request_id, actor, reason, now_utc=None):
    if not isinstance(reviewed,dict) or type(reviewed.get('review_version')) is not int or reviewed['review_version']!=1:
        raise CatalogError('Review the adopted calendar before registering work.')
    proof = deepcopy(reviewed);claimed=proof.pop('review_sha256',None)
    if owners._hash(proof)!=claimed:
        raise CatalogError('Calendar review changed; review again before registering work.')
    owners.packages._uuid(reviewed.get('adoption_id'))
    try:
        start,end=_window(datetime.fromisoformat(reviewed['window_start']),datetime.fromisoformat(reviewed['window_end']),reviewed['limit'])
    except (KeyError,TypeError,ValueError) as exc:
        raise CatalogError('Calendar review has an invalid time window.') from exc
    intent,recorded=owners._command(request_id,'calendar_registration',actor=actor,reason=reason,now_utc=now_utc,review_sha256=claimed)
    if not Path(db_path).is_file():
        raise CatalogError('The adopted procedure is no longer available.')
    with closing(owners.packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if owners._schema(conn):
            replay=owners._replayed(conn,request_id,intent)
            if replay is not None:return replay
        current=_review(conn,reviewed['adoption_id'],start,end,reviewed['limit'])
        if current!=reviewed:
            raise CatalogError('Adopted calendar changed; review again before registering work.')
        result=_register_batch(conn,reviewed['items'],reviewed['adoption_id'],request_id,intent,recorded,
            truncated=reviewed['truncated'],unresolved_actions=len(reviewed['needs_review']))
        owners._record_command(conn,request_id,intent,result)
        return result


def _check_event(conn, event, *, source_review=None):
    if not _schema(conn) or not owners._schema(conn):
        raise CatalogError('Adopted work requires intact source ownership storage.')
    item,index=_indexed(conn,event['occurrence_id'],datetime.fromisoformat(event['recorded_at']))
    if source_review is not None:
        owner=_current(conn,source_review)
        changed_link=False
        if owner['adoption_id']==index[0] and 'linked_local_net' in item['metadata']:
            from freqinout.core.sop_adoption_linked import current_source
            changed_link=not current_source(conn,item['metadata']['linked_local_net'])[0]
        changed_condition=False
        if owner['adoption_id']==index[0] and 'condition_guard' in item['metadata']:
            from freqinout.core.sop_task_conditions import current_source
            changed_condition=not current_source(conn,item,now=datetime.fromisoformat(event['recorded_at']))[0]
        if (owner['category']!=index[3] or (owner['adoption_id']==index[0] and not (changed_link or changed_condition)) or event['kind']!='superseded' or item['prepared']
                or item['status'] in _CLOSED|_PROTECTED):
            raise CatalogError('Existing work needs operator review before replacement.')
        return
    if event['kind']=='delivery_confirmed':
        raise CatalogError('Adopted reminders have no qualified delivery adapter; preparation is not delivery.')
    if event['kind'] not in {'in_progress','prepared','performed','skipped','deferred','failed','reopened','review_required'}:
        raise CatalogError('This outcome requires a reviewed source-owner transition.')
    # Closing original work is an honest operator record, not a new permission
    # to perform, reopen or prepare work from a superseded/deactivated source.
    current=_effective(conn,item,index,now=datetime.fromisoformat(event['recorded_at']))
    if event['kind'] not in {'performed','skipped'} and (not current['source_current'] or current['effective_status'] in {'Superseded','Applicability needs review'}):
        raise CatalogError('Procedure or linked source changed; only close original work or review its source.')


def _event_recorded(conn,event):
    kind='open' if event['kind']=='reopened' else event['kind']
    conn.execute('UPDATE sop_adoption_calendar_index SET last_kind=?,prepared=max(prepared,?) WHERE occurrence_id=?',
        (kind,int(event['kind']=='prepared'),event['occurrence_id']))


def record_outcome(db_path, occurrence_id, kind, *, event_id, actor, attempt_id, recorded_at, reason=''):
    # The generic public ledger writer shares the protected-source check, so it
    # cannot bypass this boundary or invent a delivery receipt.
    event=ledger._event(event_id,occurrence_id,kind,actor=actor,attempt_id=attempt_id,
        recorded_at=recorded_at,reason=reason,source='operator')
    if not Path(db_path).is_file():
        raise CatalogError('No adopted task is registered.')
    with closing(owners.packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _schema(conn) or not owners._schema(conn) or not ledger._schema(conn):
            raise CatalogError('No adopted task is registered.')
        _indexed(conn,occurrence_id,utc(recorded_at))
        ledger._append(conn,event)
        return event


def _page_arguments(limit, after):
    if type(limit) is not int or not 1<=limit<=500:
        raise CatalogError('Choose a task page of 1 through 500 items.')
    if after is not None and (not isinstance(after,(tuple,list)) or len(after)!=2 or any(not isinstance(s,str) or not s for s in after)):
        raise CatalogError('Invalid adopted-work cursor.')


def _page_work_conn(conn, *, now, limit, after):
    if not _schema(conn):return dict(items=[],next_cursor=None)
    if not owners._schema(conn) or not ledger._schema(conn):
        raise CatalogError('Adopted work is missing its source or ledger evidence.')
    where=' WHERE (due_utc,occurrence_id)>(?,?)' if after is not None else ''
    rows=conn.execute('SELECT due_utc,occurrence_id FROM sop_adoption_calendar_index'+where+' ORDER BY due_utc,occurrence_id LIMIT ?',(*(after or []),limit+1)).fetchall()
    items=[]
    cache={}
    for _,identity in rows[:limit]:
        item,index=_indexed(conn,identity,now,cache=cache);items.append(_effective(conn,item,index,cache=cache,now=now))
    return dict(items=items,next_cursor=list(rows[limit-1]) if len(rows)>limit else None)


def page_work(db_path, *, now, limit=100, after=None):
    now=utc(now)
    _page_arguments(limit, after)
    if not Path(db_path).is_file():return dict(items=[],next_cursor=None)
    with closing(owners.packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        return _page_work_conn(conn,now=now,limit=limit,after=after)
