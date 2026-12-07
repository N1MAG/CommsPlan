"""Explicit worker-side occurrence/evidence commands, independent of RF profiles.

All writes are one nets-database transaction. No active adoption reader exists
here: callers must already own reviewed definitions and authorized condition
facts. This ledger grants no tool, scheduler, role, network or TX authority.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from freqinout.core import sop_import_service as packages
from freqinout.core.sop_occurrence_model import (CalendarError, checked_identity,
    entry_transition, make_occurrence, utc, _text)


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


_TABLES = {'sop_occurrence_meta', 'sop_occurrences', 'sop_occurrence_events',
           'sop_occurrence_entry_state', 'sop_occurrence_observations', 'sop_occurrence_source_reviews',
           'sop_occurrence_linked_heads'}


def _schema(conn, *, create=False):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} & _TABLES
    if not present and not create:
        return False
    if present:
        if present != _TABLES:
            raise CalendarError('Occurrence storage is incomplete; existing evidence was preserved.')
        required = {
            'sop_occurrence_meta': {'singleton','version'},
            'sop_occurrences': {'occurrence_id','due_utc','window_end_utc','linked_source_id','linked_source_revision','content_json','content_sha256'},
            'sop_occurrence_events': {'sequence','event_id','occurrence_id','kind','content_json','content_sha256'},
            'sop_occurrence_entry_state': {'identity_key','inside','last_observed_utc'},
            'sop_occurrence_observations': {'identity_key','observation_id','content_sha256'},
            'sop_occurrence_source_reviews': {'request_id','content_json','content_sha256'},
            'sop_occurrence_linked_heads': {'source_id','revision','request_id','observed_at'},
        }
        for table, fields in required.items():
            if not fields <= {r[1] for r in conn.execute('PRAGMA table_info('+table+')')}:
                raise CalendarError('Occurrence storage is incomplete; existing evidence was preserved.')
        if conn.execute('SELECT version FROM sop_occurrence_meta WHERE singleton=1').fetchone() != (1,):
            raise CalendarError('Occurrence storage needs a compatible reader.')
        return True
    conn.execute('CREATE TABLE sop_occurrence_meta (singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
    conn.execute('INSERT INTO sop_occurrence_meta VALUES (1,1)')
    conn.execute('CREATE TABLE sop_occurrences (occurrence_id TEXT PRIMARY KEY,due_utc TEXT NOT NULL,window_end_utc TEXT,linked_source_id TEXT,linked_source_revision TEXT,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)')
    conn.execute('CREATE INDEX sop_occurrence_due ON sop_occurrences(due_utc,occurrence_id)')
    conn.execute('CREATE INDEX sop_occurrence_linked_source ON sop_occurrences(linked_source_id,occurrence_id)')
    conn.execute('CREATE TABLE sop_occurrence_events (sequence INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT NOT NULL UNIQUE,occurrence_id TEXT NOT NULL,kind TEXT NOT NULL,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)')
    conn.execute('CREATE INDEX sop_occurrence_event_order ON sop_occurrence_events(occurrence_id,sequence)')
    conn.execute('CREATE INDEX sop_occurrence_event_kind ON sop_occurrence_events(occurrence_id,kind,sequence DESC)')
    conn.execute('CREATE TABLE sop_occurrence_entry_state (identity_key TEXT PRIMARY KEY,inside INTEGER,last_observed_utc TEXT NOT NULL)')
    conn.execute('CREATE TABLE sop_occurrence_observations (identity_key TEXT NOT NULL,observation_id TEXT NOT NULL,content_sha256 TEXT NOT NULL,PRIMARY KEY(identity_key,observation_id))')
    conn.execute('CREATE TABLE sop_occurrence_source_reviews (request_id TEXT PRIMARY KEY,content_json TEXT NOT NULL,content_sha256 TEXT NOT NULL)')
    conn.execute('CREATE TABLE sop_occurrence_linked_heads (source_id TEXT PRIMARY KEY,revision TEXT,request_id TEXT NOT NULL,observed_at TEXT NOT NULL)')
    return True


def _checked_occurrence(row):
    fields = {'occurrence_id','identity','kind','slot_key','due_utc','window_end_utc','metadata'}
    if not isinstance(row, dict) or set(row) != fields or not isinstance(row['metadata'], dict):
        raise CalendarError('A complete immutable occurrence snapshot is required.')
    try:
        due = datetime.fromisoformat(row['due_utc'])
        end = datetime.fromisoformat(row['window_end_utc']) if row['window_end_utc'] is not None else None
    except (ValueError, TypeError) as exc:
        raise CalendarError('Occurrence due time is invalid.') from exc
    if any(not isinstance(k,str) or k in {'identity','kind','slot_key','due_aware','window_end'} for k in row['metadata']):
        raise CalendarError('Unsupported occurrence metadata keys.')
    checked = make_occurrence(row['identity'], row['kind'], row['slot_key'], due, window_end=end, **row['metadata'])
    if checked != row:
        raise CalendarError('Occurrence identity or UTC time does not match its snapshot.')
    if row['kind'] == 'linked_occurrence':
        source = [_text(row['metadata'].get(k), k) for k in ('source_id','source_revision')]
        if source != [row['metadata']['source_id'],row['metadata']['source_revision']]:
            raise CalendarError('Linked source metadata must use its canonical identity.')
        if row['slot_key'] != json.dumps(source,separators=(',', ':')):
            raise CalendarError('Linked source identity does not match the reviewed slot.')
    return checked


def _insert(conn, row):
    row = _checked_occurrence(row)
    encoded, digest = _json(row), _digest(row)
    prior = conn.execute('SELECT content_json,content_sha256 FROM sop_occurrences WHERE occurrence_id=?', (row['occurrence_id'],)).fetchone()
    if prior:
        if prior != (encoded, digest):
            raise CalendarError('Occurrence already exists with different content; history was preserved.')
        return False
    source = row['metadata'] if row['kind'] == 'linked_occurrence' else {}
    if source:
        head = conn.execute('SELECT revision FROM sop_occurrence_linked_heads WHERE source_id=?',(source['source_id'],)).fetchone()
        if head and head[0] != source['source_revision']:
            raise CalendarError('Linked source changed or was cancelled; refresh before registering work.')
    conn.execute('INSERT INTO sop_occurrences VALUES (?,?,?,?,?,?,?)', (row['occurrence_id'],row['due_utc'],row['window_end_utc'],source.get('source_id'),source.get('source_revision'),encoded,digest))
    return True


def record_occurrences(db_path, occurrences):
    # Validate the whole batch before opening a write connection. A malformed
    # later row cannot leave even lazy schema changes partially committed.
    rows = []
    for row in occurrences:
        if len(rows) == 1000:
            raise CalendarError('Record at most 1000 occurrences per batch.')
        rows.append(_checked_occurrence(row))
    if not rows:
        return dict(inserted=0, existing=0)
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE'); _schema(conn, create=True)
        inserted = sum(_insert(conn, row) for row in rows)
        return dict(inserted=inserted, existing=len(rows)-inserted)


def _decode(content, digest):
    try:
        value = json.loads(content)
    except (ValueError, TypeError) as exc:
        raise CalendarError('Occurrence evidence failed its integrity check.') from exc
    if _digest(value) != digest:
        raise CalendarError('Occurrence evidence failed its integrity check.')
    return value


def _indexed_event(raw, occurrence_id):
    """Validate every published event, including non-tail history rows."""
    sequence, event_id, indexed_occurrence, kind, content, digest = raw
    value = _decode(content, digest)
    try:
        checked = _event(value['event_id'], value['occurrence_id'], value['kind'],
            actor=value['actor'], attempt_id=value['attempt_id'],
            recorded_at=datetime.fromisoformat(value['recorded_at']), reason=value['reason'],
            source=value['source'], evidence_ref=value['evidence_ref'])
    except (KeyError, TypeError, ValueError) as exc:
        raise CalendarError('Occurrence outcome history needs an integrity review.') from exc
    if (checked != value or indexed_occurrence != occurrence_id
            or (event_id, indexed_occurrence, kind) !=
            (value['event_id'], value['occurrence_id'], value['kind'])):
        raise CalendarError('Occurrence outcome history does not match its index.')
    return value


_STATES = {'in_progress':'In progress', 'prepared':'Prepared', 'performed':'Performed',
           'deferred':'Deferred', 'skipped':'Skipped', 'superseded':'Superseded',
           'review_required':'Applicability needs review', 'failed':'Failed'}
_KINDS = set(_STATES) | {'reopened','delivery_confirmed','source_deleted'}


def _load(conn, occurrence_id, now, *, event_limit=100, event_after=0):
    raw = conn.execute('SELECT content_json,content_sha256 FROM sop_occurrences WHERE occurrence_id=?', (occurrence_id,)).fetchone()
    if raw is None:
        raise CalendarError('Occurrence is unavailable.')
    row = _checked_occurrence(_decode(*raw))
    raw_events = (conn.execute('SELECT sequence,event_id,occurrence_id,kind,content_json,content_sha256 FROM sop_occurrence_events WHERE occurrence_id=? AND sequence>? ORDER BY sequence LIMIT ?', (occurrence_id,event_after,event_limit+1)).fetchall() if event_limit else [])
    events = tuple(_indexed_event(r, occurrence_id) for r in raw_events[:event_limit])
    # One indexed tail per event kind: a page never materializes an unbounded
    # append-only history just to obtain its current state or outcome flags.
    tails = []
    for kind in _KINDS:
        last = conn.execute('SELECT sequence,event_id,occurrence_id,kind,content_json,content_sha256 FROM sop_occurrence_events WHERE occurrence_id=? AND kind=? ORDER BY sequence DESC LIMIT 1',(occurrence_id,kind)).fetchone()
        if last:
            event = _indexed_event(last, occurrence_id)
            if event['kind'] != kind:
                raise CalendarError('Occurrence evidence index does not match its snapshot.')
            tails.append((last[0],event))
    tails.sort(key=lambda item:item[0])
    evidence = [event for _,event in tails]
    due = datetime.fromisoformat(row['due_utc'])
    end = datetime.fromisoformat(row['window_end_utc']) if row['window_end_utc'] else None
    temporal = 'Upcoming' if now < due else 'Overdue' if end is not None and now >= end else 'Due'
    status = temporal
    for event in evidence:
        if event['kind'] in _STATES:
            status = _STATES[event['kind']]
        elif event['kind'] == 'reopened':
            status = temporal
    return dict(row, events=events, next_event_cursor=raw_events[event_limit-1][0] if len(raw_events)>event_limit else None,
        status=status, temporal_status=temporal,
        prepared=any(e['kind']=='prepared' for e in evidence),
        performed=any(e['kind']=='performed' for e in evidence),
        delivered=any(e['kind']=='delivery_confirmed' for e in evidence),
        deleted=any(e['kind']=='source_deleted' for e in evidence))


def load_occurrence(db_path, occurrence_id, *, now=None, event_limit=100, event_after=0):
    now = utc(now or datetime.now(timezone.utc))
    if type(event_limit) is not int or not 1 <= event_limit <= 500 or type(event_after) is not int or event_after < 0:
        raise CalendarError('Choose a bounded evidence page and a valid event cursor.')
    if not Path(db_path).is_file():
        raise CalendarError('No occurrence evidence is saved.')
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):
            raise CalendarError('No occurrence evidence is saved.')
        return _load(conn, occurrence_id, now, event_limit=event_limit, event_after=event_after)


def _event(event_id, occurrence_id, kind, *, actor, attempt_id,
           recorded_at, reason='', source='operator', evidence_ref=''):
    if not isinstance(kind,str) or kind not in _KINDS or not isinstance(source,str) or source not in {'operator','adapter'}:
        raise CalendarError('Unsupported outcome or evidence source.')
    if not isinstance(reason, str) or len(reason) > 4000:
        raise CalendarError('Outcome reason exceeds the supported bound.')
    if kind == 'delivery_confirmed' and (source != 'adapter' or not evidence_ref):
        raise CalendarError('Delivery needs correlated adapter receipt evidence; preparation is not delivery.')
    if evidence_ref:
        evidence_ref = _text(evidence_ref, 'Evidence reference')
    return dict(event_id=_text(event_id, 'Event identity'), occurrence_id=_text(occurrence_id, 'Occurrence identity'),
                 kind=kind,actor=_text(actor, 'Actor'),attempt_id=_text(attempt_id, 'Attempt identity'),
                 recorded_at=utc(recorded_at).isoformat(),reason=reason,source=source,evidence_ref=evidence_ref)


def _append(conn, event, *, _source_review=None):
    event_id, occurrence_id, kind = (event[k] for k in ('event_id','occurrence_id','kind'))
    frozen = conn.execute('SELECT content_json,content_sha256 FROM sop_occurrences WHERE occurrence_id=?',(occurrence_id,)).fetchone()
    if frozen is None:
        raise CalendarError('Cannot record an outcome without its immutable occurrence.')
    existing = conn.execute('SELECT content_json,content_sha256 FROM sop_occurrence_events WHERE event_id=?', (event_id,)).fetchone()
    encoded, digest = _json(event), _digest(event)
    if existing:
        if existing != (encoded, digest):
            raise CalendarError('Event identity already has different evidence; nothing was replaced.')
        return False
    occurrence = _checked_occurrence(_decode(*frozen))
    if 'adopted_source' in occurrence['metadata']:
        # Adopted calendar work has a source-owner boundary even when callers
        # use this public generic ledger rather than its contextual adapter.
        from freqinout.core.sop_adoption_calendar import _check_event
        _check_event(conn, event, source_review=_source_review)
    conn.execute('INSERT INTO sop_occurrence_events(event_id,occurrence_id,kind,content_json,content_sha256) VALUES (?,?,?,?,?)', (event_id,occurrence_id,kind,encoded,digest))
    if 'adopted_source' in occurrence['metadata']:
        from freqinout.core.sop_adoption_calendar import _event_recorded
        _event_recorded(conn, event)
    return True


def append_event(db_path, event_id, occurrence_id, kind, *, actor, attempt_id,
                 recorded_at, reason='', source='operator', evidence_ref=''):
    event = _event(event_id,occurrence_id,kind,actor=actor,attempt_id=attempt_id,
                   recorded_at=recorded_at,reason=reason,source=source,evidence_ref=evidence_ref)
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE'); _schema(conn, create=True)
        _append(conn,event)
    return event


def page_occurrences(db_path, *, now, limit=100, after=None, overdue_only=False):
    now = utc(now)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise CalendarError('Choose a page size from 1 through 500.')
    if type(overdue_only) is not bool:
        raise CalendarError('Overdue selection must be explicit.')
    where, args = [], []
    if after is not None:
        if (not isinstance(after,(tuple,list)) or len(after)!=2
                or any(not isinstance(v,str) or not v for v in after)):
            raise CalendarError('Invalid occurrence cursor.')
        where.append('(due_utc,occurrence_id) > (?,?)'); args.extend(after)
    if overdue_only:
        where.append('window_end_utc <= ?'); args.append(now.isoformat())
        # Each MAX is an indexed tail lookup for one fixed kind. Avoid walking
        # arbitrarily many receipt events to find the last lifecycle outcome.
        tails = ','.join("COALESCE((SELECT MAX(sequence) FROM sop_occurrence_events e WHERE e.occurrence_id=sop_occurrences.occurrence_id AND e.kind='"+kind+"'),0)" for kind in sorted(set(_STATES)|{'reopened'}))
        where.append("COALESCE((SELECT kind FROM sop_occurrence_events WHERE sequence=max("+tails+")),'') NOT IN ('performed','skipped','superseded')")
    if not Path(db_path).is_file():
        return dict(items=(),next_cursor=None)
    with closing(packages._connect(db_path, read_only=True)) as conn:
        conn.execute('BEGIN')
        if not _schema(conn):
            return dict(items=(),next_cursor=None)
        sql = 'SELECT due_utc,occurrence_id FROM sop_occurrences'
        if where: sql += ' WHERE ' + ' AND '.join(where)
        rows = conn.execute(sql+' ORDER BY due_utc,occurrence_id LIMIT ?',(*args,limit+1)).fetchall()
        selected = rows[:limit]
        items = tuple(_load(conn,row[1],now,event_limit=0) for row in selected)
        # Deferred/prepared work can remain overdue; explicitly closed work is
        # excluded unless reopened. No short horizon hides older obligations.
        return dict(items=items,next_cursor=list(selected[-1]) if len(rows)>limit else None)


def _accept_entry_transition_conn(conn, identity, *, level, applicable_set, observation_id, observed_at,
                                  _reset_baseline=False, _decorate=None):
    """Existing entry ledger in a caller-owned transaction; no authority grant."""
    if not conn.in_transaction:
        raise CalendarError("An active caller-owned occurrence transaction is required.")
    identity = checked_identity(identity)
    stamp = utc(observed_at).isoformat()
    observation_id = _text(observation_id, 'Accepted observation identity')
    # Validate before touching storage, including the Unknown case.
    entry_transition(None,level,applicable_set)
    key = _digest(identity)
    evidence = _digest(dict(level=level, applicable_set=sorted(applicable_set), observed_at=stamp))
    _schema(conn,create=True)
    seen = conn.execute('SELECT content_sha256 FROM sop_occurrence_observations WHERE identity_key=? AND observation_id=?',(key,observation_id)).fetchone()
    if seen:
        if seen != (evidence,):
            raise CalendarError('Accepted observation identity has conflicting facts.')
        return None
    prior = conn.execute('SELECT inside,last_observed_utc FROM sop_occurrence_entry_state WHERE identity_key=?',(key,)).fetchone()
    conn.execute('INSERT INTO sop_occurrence_observations VALUES (?,?,?)',(key,observation_id,evidence))
    if prior and stamp <= prior[1]:
        return None  # late/duplicate reception cannot re-enter a posture
    previous = bool(prior[0]) if prior and prior[0] is not None and not _reset_baseline else None
    inside, create = entry_transition(previous,level,applicable_set)
    conn.execute('INSERT INTO sop_occurrence_entry_state VALUES (?,?,?) ON CONFLICT(identity_key) DO UPDATE SET inside=excluded.inside,last_observed_utc=excluded.last_observed_utc',(key,None if inside is None else int(inside),stamp))
    if not create:
        return None
    row = make_occurrence(identity,'on_entry',observation_id,observed_at,
                          accepted_level=level,applicable_set=sorted(applicable_set))
    if _decorate is not None:
        # Private owning adapters attach immutable provenance before insertion.
        # No public ledger API accepts a decorator or grants source authority.
        _decorate(row)
        _checked_occurrence(row)
    _insert(conn,row)
    return row


def accept_entry_transition(db_path, identity, *, level, applicable_set, observation_id, observed_at):
    # Keep validation before database creation, including Unknown level.
    identity = checked_identity(identity)
    utc(observed_at)
    _text(observation_id, 'Accepted observation identity')
    entry_transition(None,level,applicable_set)
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return _accept_entry_transition_conn(conn,identity,level=level,
            applicable_set=applicable_set,observation_id=observation_id,observed_at=observed_at)


def reconcile_linked_source(db_path, source_id, *, current_revision, actor, observed_at, request_id, limit=100, after=None):
    """Record a source-owner's explicit edit/cancel, never expand recurrence.

    Caller must fence the source revision it reviewed before issuing this command.
    New source occurrences are registered separately from that owner's expansion.
    Active/prepared work keeps its original snapshot and requires review; finished
    outcomes remain history. Cancellation adds a tombstone rather than deleting.
    """
    source_id = _text(source_id, 'Linked source')
    if current_revision is not None:
        current_revision = _text(current_revision, 'Linked revision')
    actor = _text(actor, 'Actor'); request_id = _text(request_id, 'Source review request')
    observed_at = utc(observed_at)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise CalendarError('Choose a linked-source page size from 1 through 500.')
    if after is not None:
        after = _text(after, 'Linked-source cursor')
    review = dict(source_id=source_id,current_revision=current_revision,actor=actor,observed_at=observed_at.isoformat())
    with closing(packages._connect(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        # An explicit source command must establish its stale-writer barrier
        # even before the first occurrence arrives. Read APIs still never DDL.
        _schema(conn,create=True)
        # Generic source reconciliation is not the owner of adopted Local Net
        # evidence. Check before journal/head writes, including closed-only
        # histories where the loop below would append no lifecycle event.
        from freqinout.core.sop_adoption_calendar import _schema as adopted_schema
        if adopted_schema(conn):
            protected = conn.execute('SELECT 1 FROM sop_occurrences o JOIN sop_adoption_calendar_bindings b ON b.occurrence_id=o.occurrence_id WHERE o.linked_source_id=? LIMIT 1',(source_id,)).fetchone()
            if protected:
                raise CalendarError('This source belongs to an adopted procedure; use its reviewed source owner.')
        prior = conn.execute('SELECT content_json,content_sha256 FROM sop_occurrence_source_reviews WHERE request_id=?',(request_id,)).fetchone()
        frozen = (_json(review),_digest(review))
        if prior and prior != frozen:
            raise CalendarError('Source review request already has different revision facts.')
        if not prior:
            conn.execute('INSERT INTO sop_occurrence_source_reviews VALUES (?,?,?)',(request_id,*frozen))
        head = conn.execute('SELECT revision,request_id,observed_at FROM sop_occurrence_linked_heads WHERE source_id=?',(source_id,)).fetchone()
        if head and head[1] != request_id:
            if prior or observed_at.isoformat() <= head[2]:
                raise CalendarError('A newer source review owns reconciliation; refresh before continuing.')
        conn.execute('INSERT INTO sop_occurrence_linked_heads VALUES (?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET revision=excluded.revision,request_id=excluded.request_id,observed_at=excluded.observed_at',(source_id,current_revision,request_id,observed_at.isoformat()))
        changed = 0
        rows = conn.execute('SELECT occurrence_id FROM sop_occurrences WHERE linked_source_id=? AND occurrence_id>? ORDER BY occurrence_id LIMIT ?',(source_id,after or '',limit+1)).fetchall()
        for (occurrence_id,) in rows[:limit]:
            row = _load(conn,occurrence_id,observed_at,event_limit=1)
            if row['metadata']['source_revision'] == current_revision:
                continue
            kinds = ['source_deleted'] if current_revision is None else []
            if row['status'] not in {'Performed','Skipped','Superseded'}:
                kinds.append('review_required' if row['prepared'] or row['status'] in {'In progress','Deferred','Applicability needs review'} else 'superseded')
            for kind in kinds:
                event = _event(_digest([request_id,occurrence_id,kind]),occurrence_id,kind,
                    actor=actor,attempt_id=request_id,recorded_at=observed_at,
                    reason='Linked source cancelled.' if current_revision is None else f'Linked source changed to revision {current_revision}; original work retained.')
                changed += _append(conn,event)
        return dict(changed=changed,next_cursor=rows[limit-1][0] if len(rows)>limit else None)
