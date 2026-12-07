"""Explicit accepted-condition evidence, separate from legacy scalar settings.

Internal worker service only. Reviewed policy/roster evidence must be fenced by
its owner before calling; imported procedures/projected alerts are not authority.
No existing Settings, plan, scheduler, tool or device mutation occurs here.
"""
from __future__ import annotations
from contextlib import closing
import hashlib
import json
from pathlib import Path

from freqinout.core import sop_import_service as packages
from freqinout.core.sop_applicability import accept_fact, set_fact_lock, _valid_fact
from freqinout.core.sop_occurrence_model import CalendarError, _text
from freqinout.core.operating_group_identity import normalize_logical_group_name


def _json(value):
    try:
        return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)
    except (TypeError,ValueError) as exc:
        raise CalendarError('Condition evidence must be finite JSON.') from exc


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _scope(group,region,scope_kind):
    group = normalize_logical_group_name(_text(group,'Operating group'))
    if not group:raise CalendarError('Operating group is missing.')
    if not isinstance(region,str) or scope_kind not in ('national','regional'):
        raise CalendarError('Condition scope needs review.')
    region=region.strip().upper()
    if (scope_kind=='national' and region) or (scope_kind=='regional' and not region):
        raise CalendarError('National and regional evidence have separate scopes.')
    return _hash([group,region,scope_kind])


def _schema(conn,*,create=False):
    required = {
        'sop_condition_meta':{'singleton','version'},
        'sop_condition_facts':{'scope_key','revision','content_json','content_sha256'},
        'sop_condition_history':{'scope_key','revision','content_json','content_sha256'},
        'sop_condition_observations':{'sequence','scope_key','observation_id','fingerprint','content_json','content_sha256','decision'},
        'sop_condition_commands':{'command_id','content_sha256'},
        'sop_condition_receive_watermarks':{'scope_key','received_utc'},
    }
    names={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & required.keys()
    if not names:
        if not create:return False
        conn.execute('CREATE TABLE sop_condition_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        conn.execute('INSERT INTO sop_condition_meta VALUES (1,1)')
        conn.execute('CREATE TABLE sop_condition_facts (scope_key TEXT PRIMARY KEY,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)')
        conn.execute('CREATE TABLE sop_condition_history (scope_key TEXT NOT NULL,revision INTEGER NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL,PRIMARY KEY(scope_key,revision))')
        conn.execute('CREATE TABLE sop_condition_observations (sequence INTEGER PRIMARY KEY AUTOINCREMENT,scope_key TEXT NOT NULL,observation_id TEXT NOT NULL,fingerprint TEXT NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL,decision TEXT NOT NULL,UNIQUE(scope_key,observation_id,fingerprint))')
        conn.execute('CREATE INDEX sop_condition_observation_scope ON sop_condition_observations(scope_key,sequence)')
        conn.execute('CREATE TABLE sop_condition_commands (command_id TEXT PRIMARY KEY,content_sha256 TEXT NOT NULL)')
        conn.execute('CREATE TABLE sop_condition_receive_watermarks (scope_key TEXT PRIMARY KEY,received_utc TEXT NOT NULL)')
    elif names!=required.keys():
        raise CalendarError('Condition evidence storage is incomplete; existing data was preserved.')
    for name,columns in required.items():
        info=conn.execute('PRAGMA table_info('+name+')').fetchall()
        primary={
            'sop_condition_meta':('singleton',),'sop_condition_facts':('scope_key',),
            'sop_condition_history':('scope_key','revision'),'sop_condition_observations':('sequence',),
            'sop_condition_commands':('command_id',),'sop_condition_receive_watermarks':('scope_key',),
        }
        types={row[1]:row[2].upper() for row in info}
        if (not columns <= types.keys()
                or tuple(row[1] for row in sorted(info,key=lambda r:r[5]) if row[5])!=primary[name]
                or any(types.get(field)!=('INTEGER' if field in {'singleton','version','revision','sequence'} else 'TEXT') for field in columns)):
            raise CalendarError('Condition evidence storage is incomplete; existing data was preserved.')
    unique=False
    for index in conn.execute('PRAGMA index_list(sop_condition_observations)').fetchall():
        if index[2] and not index[4]:
            fields=tuple(row[2] for row in conn.execute('PRAGMA index_info("'+index[1].replace('"','""')+'")'))
            unique=unique or fields==('scope_key','observation_id','fingerprint')
    if not unique or conn.execute('SELECT singleton,version FROM sop_condition_meta LIMIT 2').fetchall()!=[(1,1)]:
        raise CalendarError('Condition evidence requires a compatible reader.')
    return True


def _decode(row):
    if row is None:return None
    revision,body,digest=row
    if (type(revision) is not int or revision<1 or not isinstance(body,str)
            or len(body.encode('utf8'))>262144 or not isinstance(digest,str)
            or hashlib.sha256(body.encode('utf8')).hexdigest()!=digest):
        raise CalendarError('Condition evidence failed its integrity check.')
    try:fact=json.loads(body)
    except (ValueError,TypeError) as exc:raise CalendarError('Condition evidence failed its integrity check.') from exc
    if not _valid_fact(fact) or _hash(fact)!=digest or fact['revision']!=revision:
        raise CalendarError('Condition evidence failed its integrity check.')
    return fact


def _load(conn,key):
    sizes=conn.execute('SELECT TYPEOF(revision),LENGTH(CAST(content_json AS BLOB)),LENGTH(CAST(content_sha256 AS BLOB)) FROM sop_condition_facts WHERE scope_key=? LIMIT 2',(key,)).fetchall()
    if not sizes:return None
    if len(sizes)!=1 or sizes[0][0]!='integer' or sizes[0][1] is None or sizes[0][1]>262144 or sizes[0][2]!=64:
        raise CalendarError('Condition evidence exceeds supported bounds or needs review.')
    row=conn.execute('SELECT revision,content_json,content_sha256 FROM sop_condition_facts WHERE scope_key=?',(key,)).fetchone()
    fact=_decode(row)
    if fact is not None and _scope(fact['group'],fact['region'],fact['scope_kind'])!=key:
        raise CalendarError('Condition scope does not match its saved evidence.')
    latest=conn.execute("SELECT TYPEOF(revision),CASE WHEN TYPEOF(revision)='integer' THEN revision END FROM sop_condition_history WHERE scope_key=? ORDER BY revision DESC LIMIT 1",(key,)).fetchone()
    bounds=conn.execute('SELECT LENGTH(CAST(content_json AS BLOB)),LENGTH(CAST(content_sha256 AS BLOB)) FROM sop_condition_history WHERE scope_key=? AND revision=?',(key,row[0])).fetchone()
    if latest!=('integer',row[0]) or not bounds or bounds[0] is None or bounds[0]>262144 or bounds[1]!=64:
        raise CalendarError('The current condition head does not match its latest immutable evidence.')
    history=conn.execute('SELECT content_json,content_sha256 FROM sop_condition_history WHERE scope_key=? AND revision=?',(key,row[0])).fetchone()
    if history!=row[1:]:
        raise CalendarError('The current condition head does not match its retained evidence.')
    return fact


def _save(conn,key,fact):
    if not _valid_fact(fact):raise CalendarError('Condition evidence needs review before saving.')
    body,digest=_json(fact),_hash(fact)
    conn.execute('INSERT INTO sop_condition_history VALUES (?,?,?,?)',(key,fact['revision'],body,digest))
    conn.execute('INSERT INTO sop_condition_facts VALUES (?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET revision=excluded.revision,content_json=excluded.content_json,content_sha256=excluded.content_sha256',(key,fact['revision'],body,digest))


def load_fact(db_path,group,region,scope_kind):
    key=_scope(group,region,scope_kind)
    if not Path(db_path).is_file():return None
    with closing(packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        return _load(conn,key) if _schema(conn) else None


def _apply_fact_conn(conn,proposal,*,policy,sender,role_map=None):
    """Existing reducer/persistence inside the source owner's transaction.

    Internal plumbing only: callers must separately fence live source authority.
    No connection, transaction or commit is owned by this helper.
    """
    if not conn.in_transaction:
        raise CalendarError("An active caller-owned condition transaction is required.")
    checked=accept_fact(proposal,policy=policy,sender=sender,role_map=role_map)
    if checked['decision']=='rejected':
        # Rejected traffic cannot initialize a database or mutate accepted state.
        return checked
    key=_scope(proposal['group'],proposal['region'],proposal['scope_kind'])
    source={k:checked['fact'][k] for k in ('scope_kind','group','region','level','observation_id','received_utc','source_call','evidence_ref')}
    fingerprint=_hash(source)
    _schema(conn,create=True)
    previous=_load(conn,key)
    exact=conn.execute('SELECT 1 FROM sop_condition_observations WHERE scope_key=? AND observation_id=? AND fingerprint=?',(key,source['observation_id'],fingerprint)).fetchone()
    if exact:
        return dict(decision='duplicate',fact=previous,reasons=('Observation already processed; current state retained.',))
    seen=bool(conn.execute('SELECT 1 FROM sop_condition_observations WHERE scope_key=? AND observation_id=? LIMIT 1',(key,source['observation_id'])).fetchone())
    watermark=conn.execute('SELECT received_utc FROM sop_condition_receive_watermarks WHERE scope_key=?',(key,)).fetchone()
    # A locked arrival advanced receipt order without replacing the held
    # fact. An unseen equal-time receipt is not newly authoritative after
    # unlock; retain it for review instead of treating it as a fresh update.
    behind_held_watermark = bool(watermark and previous
        and watermark[0] > previous['received_utc'] and source['received_utc'] == watermark[0])
    if watermark and (source['received_utc']<watermark[0] or behind_held_watermark) and not seen:
        result=dict(decision='stale',fact=previous,reasons=('Older observation cannot replace already processed source evidence.',))
    else:
        result=accept_fact(proposal,policy=policy,sender=sender,role_map=role_map,previous=previous,prior_identity_conflict=seen)
    evidence=dict(source,authority_ref=checked['fact']['authority_ref'])
    conn.execute('INSERT INTO sop_condition_observations(scope_key,observation_id,fingerprint,content_json,content_sha256,decision) VALUES (?,?,?,?,?,?)',(key,source['observation_id'],fingerprint,_json(evidence),_hash(evidence),result['decision']))
    conn.execute('INSERT INTO sop_condition_receive_watermarks VALUES (?,?) ON CONFLICT(scope_key) DO UPDATE SET received_utc=max(received_utc,excluded.received_utc)',(key,source['received_utc']))
    if result['fact'] is not None and result['fact']!=previous:
        _save(conn,key,result['fact'])
    return result


def apply_fact(db_path,proposal,*,policy,sender,role_map=None):
    checked=accept_fact(proposal,policy=policy,sender=sender,role_map=role_map)
    if checked['decision']=='rejected':
        # Preserve the public no-create rejection contract.
        return checked
    with closing(packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        return _apply_fact_conn(conn,proposal,policy=policy,sender=sender,role_map=role_map)


def lock_fact(db_path,group,region,scope_kind,*,expected_revision,command_id,locked,actor,reason,recorded_at):
    key=_scope(group,region,scope_kind);command_id=_text(command_id,'Lock command')
    if type(expected_revision) is not int or expected_revision<1:
        raise CalendarError('Expected condition revision is required.')
    fingerprint=_hash(dict(scope_key=key,expected_revision=expected_revision,locked=locked,actor=actor,reason=reason,recorded_at=recorded_at))
    with closing(packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _schema(conn):raise CalendarError('No accepted condition fact is available.')
        previous=_load(conn,key)
        seen=conn.execute('SELECT content_sha256 FROM sop_condition_commands WHERE command_id=?',(command_id,)).fetchone()
        if seen:
            if seen!=(fingerprint,):raise CalendarError('Lock command identity has different intent.')
            return previous
        if previous is None or previous['revision']!=expected_revision:
            raise CalendarError('Condition changed since review; keep your draft and refresh.')
        result=set_fact_lock(previous,locked=locked,actor=actor,reason=reason,recorded_at=recorded_at)
        _save(conn,key,result)
        conn.execute('INSERT INTO sop_condition_commands VALUES (?,?)',(command_id,fingerprint))
        return result


def fact_history(db_path,group,region,scope_kind,*,after_revision=0,limit=100):
    key=_scope(group,region,scope_kind)
    if type(after_revision) is not int or after_revision<0 or type(limit) is not int or not 1<=limit<=500:
        raise CalendarError('Choose a bounded condition-history page.')
    if not Path(db_path).is_file():return dict(items=(),next_revision=None)
    with closing(packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):return dict(items=(),next_revision=None)
        rows=conn.execute('SELECT revision,content_json,content_sha256 FROM sop_condition_history WHERE scope_key=? AND revision>? ORDER BY revision LIMIT ?',(key,after_revision,limit+1)).fetchall()
        return dict(items=tuple(_decode(row) for row in rows[:limit]),next_revision=rows[limit-1][0] if len(rows)>limit else None)


def observation_history(db_path,group,region,scope_kind,*,after=0,limit=100):
    """Bounded accepted-source evidence, including conflicts and locked arrivals."""
    key=_scope(group,region,scope_kind)
    if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=500:
        raise CalendarError('Choose a bounded condition-evidence page.')
    if not Path(db_path).is_file():return dict(items=(),next_cursor=None)
    with closing(packages._connect(db_path,read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):return dict(items=(),next_cursor=None)
        rows=conn.execute('SELECT sequence,content_json,content_sha256,decision FROM sop_condition_observations WHERE scope_key=? AND sequence>? ORDER BY sequence LIMIT ?',(key,after,limit+1)).fetchall()
        items=[]
        for sequence,body,digest,decision in rows[:limit]:
            try:evidence=json.loads(body)
            except ValueError as exc:raise CalendarError('Condition source evidence failed its integrity check.') from exc
            if _hash(evidence)!=digest:raise CalendarError('Condition source evidence failed its integrity check.')
            items.append(dict(sequence=sequence,evidence=evidence,decision=decision))
        return dict(items=tuple(items),next_cursor=rows[limit-1][0] if len(rows)>limit else None)


def resolve_conflict(db_path,group,region,scope_kind,*,expected_revision,command_id,
                     observation_sequence,actor,reason,recorded_at,policy,sender):
    """Explicitly choose retained evidence after fresh authority review.

    The actor cannot invent a new level here: it must come from this scope's
    immutable source evidence and still satisfy the owning authority policy.
    Cross-owner policy/roster/auth revisions remain the adapter's commit fence.
    """
    from freqinout.core.sop_applicability import _instant
    key=_scope(group,region,scope_kind);command_id=_text(command_id,'Review command')
    actor,reason=_text(actor,'Review owner'),_text(reason,'Review reason')
    stamp=_instant(recorded_at).isoformat()
    if type(expected_revision) is not int or expected_revision<1 or type(observation_sequence) is not int or observation_sequence<1:
        raise CalendarError('Review the current fact revision and selected source.')
    fingerprint=_hash(dict(kind='resolve_conflict',scope_key=key,expected_revision=expected_revision,
        observation_sequence=observation_sequence,actor=actor,reason=reason,recorded_at=stamp))
    with closing(packages._connect(db_path)) as conn,conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _schema(conn):raise CalendarError('No conflict evidence is available.')
        current=_load(conn,key)
        seen=conn.execute('SELECT content_sha256 FROM sop_condition_commands WHERE command_id=?',(command_id,)).fetchone()
        if seen:
            if seen!=(fingerprint,):raise CalendarError('Review command identity has different intent.')
            return current
        if current is None or current['revision']!=expected_revision or current['authority']!='conflict':
            raise CalendarError('Condition evidence changed since review; refresh before resolving.')
        if current['locked']:raise CalendarError('Review and release the manual lock before resolving the conflict.')
        row=conn.execute('SELECT content_json,content_sha256 FROM sop_condition_observations WHERE scope_key=? AND sequence=?',(key,observation_sequence)).fetchone()
        if row is None:raise CalendarError('Select source evidence from this condition scope.')
        evidence=json.loads(row[0])
        if _hash(evidence)!=row[1]:raise CalendarError('Selected source evidence failed its integrity check.')
        proposal={k:evidence[k] for k in ('scope_kind','group','region','level','observation_id','received_utc')}
        selected=accept_fact(proposal,policy=policy,sender=sender)
        fact=selected['fact']
        if selected['decision']!='accepted' or fact['source_call']!=evidence['source_call'] or fact['evidence_ref']!=evidence['evidence_ref']:
            raise CalendarError('Selected evidence no longer has verified source authority; keep the conflict for review.')
        fact.update(revision=current['revision']+1,review_actor=actor,review_reason=reason,
                    reviewed_at=stamp,selected_observation_sequence=observation_sequence,
                    last_received_utc=max(current.get('last_received_utc',current['received_utc']),fact['received_utc']))
        watermark=conn.execute('SELECT received_utc FROM sop_condition_receive_watermarks WHERE scope_key=?',(key,)).fetchone()
        if watermark:fact['last_received_utc']=max(fact['last_received_utc'],watermark[0])
        _save(conn,key,fact)
        conn.execute('INSERT INTO sop_condition_commands VALUES (?,?)',(command_id,fingerprint))
        return fact
