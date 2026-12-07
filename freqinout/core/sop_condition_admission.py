"""Explicit, source-fenced SOP condition review and admission.

Worker service only. Review is not authority, and Apply never changes legacy
condition settings, schedules, radios or transport state. Settings stays locked
but unwritten during the operational nets-only commit.
"""
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import wraps
import json
import math
from pathlib import Path
import re
import sqlite3

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_authority_source_epochs as epochs
from freqinout.core import sop_condition_policy_store as policies
from freqinout.core import sop_condition_source_preview as sources
from freqinout.core import sop_condition_store as facts
from freqinout.core import sop_import_service as packages
from freqinout.core.condition_alerts import (normalize_condition_alert_rule, condition_alert_rule_to_settings,
    ALLOWED_SENDER_MODES, AUTH_REQUIREMENTS, ACTION_MODES, _first_group)
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.sop_condition_rule_worker import bounded_declarations as bounded_match
from freqinout.core.sop_applicability import evaluate_posture
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import utc


_DDL = {
    'sop_condition_admission_meta': 'CREATE TABLE sop_condition_admission_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)',
    'sop_condition_reviews': 'CREATE TABLE sop_condition_reviews(review_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,document_json TEXT NOT NULL,document_sha256 TEXT NOT NULL)',
    'sop_condition_admissions': 'CREATE TABLE sop_condition_admissions(evidence_id TEXT PRIMARY KEY,scope_key TEXT NOT NULL,document_json TEXT NOT NULL,document_sha256 TEXT NOT NULL)',
    'sop_condition_admission_commands': 'CREATE TABLE sop_condition_admission_commands(request_id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_sha256 TEXT NOT NULL,result_json TEXT NOT NULL,result_sha256 TEXT NOT NULL)',
}


def _now(value):
    return utc(value if value is not None else datetime.now(timezone.utc))


def _error(message='Condition evidence changed; keep your draft and review the source again.'):
    return CatalogError(message)


def _safe_review(function):
    @wraps(function)
    def run(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except CatalogError:
            raise
        except (sqlite3.Error, OSError, KeyError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
            # The owning transaction context has already rolled back. Corrupt
            # saved evidence is a review state, not an application exception.
            raise _error('Condition evidence or profile storage needs review; existing records were preserved.') from None
    return run


def _triggers():
    result = {}
    for table in tuple(_DDL)[1:]:
        for operation in ('UPDATE', 'DELETE'):
            name = table + '_immutable_' + operation.lower()
            result[name] = ('CREATE TRIGGER ' + name + ' BEFORE ' + operation + ' ON ' + table
                + " BEGIN SELECT RAISE(ABORT,'Condition review evidence is immutable.'); END")
    return result


def _schema(conn, *, create=False):
    existing = dict(conn.execute("SELECT name,CASE WHEN LENGTH(CAST(sql AS BLOB))<=4096 THEN sql END FROM sqlite_master WHERE type='table' AND name IN (" + ','.join('?' for _ in _DDL) + ')', tuple(_DDL)))
    if not existing:
        if not create:
            return False
        for sql in _DDL.values():
            conn.execute(sql)
        conn.execute('INSERT INTO sop_condition_admission_meta VALUES(1,1)')
        for sql in _triggers().values():
            conn.execute(sql)
        existing = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN (" + ','.join('?' for _ in _DDL) + ')', tuple(_DDL)))
    if existing != _DDL:
        raise _error('Condition review storage needs compatibility review; existing records were preserved.')
    if conn.execute('SELECT singleton,version FROM sop_condition_admission_meta LIMIT 2').fetchall() != [(1, 1)]:
        raise _error('Condition review storage needs a compatible reader.')
    definitions = _triggers()
    actual = dict(conn.execute("SELECT name,CASE WHEN LENGTH(CAST(sql AS BLOB))<=4096 THEN sql END FROM sqlite_master WHERE type='trigger' AND name IN (" + ','.join('?' for _ in definitions) + ')', tuple(definitions)))
    if actual != definitions:
        raise _error('Condition review history is incomplete; existing records were preserved.')
    return True


def _profiles(db, settings):
    try:
        paths = [Path(p).resolve(strict=True) for p in (db, settings)]
    except (OSError, TypeError, ValueError):
        raise _error('Both databases must already exist in the confirmed profile.') from None
    if paths[0] == paths[1] or paths[0].parent != paths[1].parent or not all(p.is_file() for p in paths):
        raise _error('Choose the traffic and Settings databases from the same confirmed profile.')
    root = paths[0].parent.parent if paths[0].parent.name == 'config' else paths[0].parent
    if (root / '.commsplan-copy-incomplete').exists():
        raise _error('This profile copy is incomplete; keep its condition updates pending.')
    identity = [[p.stat().st_dev, p.stat().st_ino] for p in paths]
    if identity[0] == identity[1]:
        raise _error('Traffic and Settings must be distinct databases in the confirmed profile.')
    return paths, identity


@contextmanager
def _connection(db, settings, *, write=False):
    paths, identity = _profiles(db, settings)
    mode = 'rw' if write else 'ro'
    with closing(sqlite3.connect(paths[0].as_uri() + '?mode=' + mode, uri=True, timeout=0.5)) as conn:
        conn.execute('ATTACH DATABASE ? AS authority_settings', (paths[1].as_uri() + '?mode=' + mode,))
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            # No SettingsManager constructor, cache, migration or value writer.
            yield conn, identity
            if _profiles(db, settings)[1] != identity:
                raise _error('The selected profile changed during review; refresh it before Apply.')
            if write:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _read_document(conn, table, key_name, key, columns):
    # Only fixed internal table/column names call this helper.
    sizes = conn.execute('SELECT ' + ','.join('LENGTH(CAST(' + c + ' AS BLOB))' for c in columns)
                         + ' FROM ' + table + ' WHERE ' + key_name + '=? LIMIT 2', (key,)).fetchall()
    if not sizes:
        return None
    if len(sizes) != 1 or any(n is None or n > (64 if c.endswith('sha256') else 262144)
                             for n, c in zip(sizes[0], columns)):
        raise _error('Condition review evidence is incomplete or exceeds its bounded size.')
    values = conn.execute('SELECT ' + ','.join(columns) + ' FROM ' + table + ' WHERE ' + key_name + '=?', (key,)).fetchone()
    return [owners._decode(values[i], values[i + 1]) for i in range(0, len(values), 2)]


def _rules(conn, rule_id):
    sizes = conn.execute("SELECT LENGTH(CAST(value AS BLOB)) FROM authority_settings.kv WHERE key='condition_alert_rules' LIMIT 2").fetchall()
    if len(sizes) != 1 or sizes[0][0] is None or sizes[0][0] > 524288:
        raise _error('Review and save the condition rule for this message before Apply.')
    raw = conn.execute("SELECT value FROM authority_settings.kv WHERE key='condition_alert_rules'").fetchone()[0]
    value = sources._json(raw, limit=524288)
    for _ in range(4):
        if not isinstance(value, dict):
            break
        if 'condition_alert_rules' in value:
            value = value['condition_alert_rules']
        elif 'rules' in value:
            value = value['rules']
        else:
            value = [value]
            break
    if not isinstance(value, list) or len(value) > 256:
        raise _error('The saved condition-rule collection needs review.')
    selected, seen = None, set()
    for row in value:
        if not isinstance(row, dict):
            raise _error('The saved condition-rule collection needs review.')
        if row.get('enabled') is not None and type(row['enabled']) is not bool:
            raise _error('A saved rule has an ambiguous enabled state; review the condition rules.')
        identity = row.get('id') or row.get('rule_id')
        if not identity and row.get('enabled') is False:
            continue  # An unrelated disabled unfinished rule does not block this one.
        if not isinstance(identity, str) or not identity.strip() or len(identity) > 128:
            raise _error('Condition rule identities are missing or duplicated; review the saved rules.')
        identity = identity.strip()
        if identity in seen:
            raise _error('Condition rule identities are missing or duplicated; review the saved rules.')
        seen.add(identity)
        if identity == rule_id:
            selected = row
    if selected is None or selected.get('enabled') is not True:
        raise _error('The rule for this message is no longer enabled.')
    known = {'id', 'rule_id', 'enabled', 'name', 'label', 'operating_group', 'group',
        'source_families', 'target_groups', 'target_callsigns', 'allowed_sender_mode',
        'allowed_senders', 'required_auth_state', 'match_mode', 'pattern', 'fixed_level',
        'condition_level', 'level_capture_group', 'level_capture', 'action', 'scope', 'notes'}
    if set(selected) - known:
        raise _error('This declaration rule contains unsupported fields; review it before Apply.')
    for key, allowed, default in (
            ('allowed_sender_mode', ALLOWED_SENDER_MODES, 'any sender'),
            ('required_auth_state', AUTH_REQUIREMENTS, 'none'),
            ('action', ACTION_MODES, 'prompt-to-apply')):
        requirement = selected.get(key, default)
        if not isinstance(requirement, str) or requirement.strip().lower() not in allowed:
            raise _error('The saved declaration rule has an unknown authority or action requirement.')
    if 'scope' in selected and not isinstance(selected['scope'], str):
        raise _error('The declaration rule scope needs review.')
    if (not isinstance(selected.get('pattern'), str) or not selected['pattern'] or len(selected['pattern']) > 2048
            or selected.get('match_mode', 'regex') not in {'contains', 'whole-word', 'regex', 'template'}):
        raise _error('The saved declaration rule is incomplete.')
    for key in ('fixed_level', 'condition_level'):
        fixed = selected.get(key)
        if fixed is not None and (type(fixed) is not int or not 1 <= fixed <= 5):
            raise _error('The declaration rule must use a condition level from 1 through 5.')
    rule = condition_alert_rule_to_settings(normalize_condition_alert_rule(selected))
    if rule['required_auth_state'] != 'none':
        raise _error('The signature required by this rule is not proved by this received source.')
    all_rules = [condition_alert_rule_to_settings(normalize_condition_alert_rule(row))
                 for row in value if row.get('enabled') is True]
    return rule, owners._hash(value), all_rules


def _declaration(source, line_number):
    lines = source['text'].splitlines()
    choices = [index + 1 for index, line in enumerate(lines) if source['matched_text'] in line]
    if line_number is None:
        if len(choices) != 1:
            raise _error('Choose the exact declaration line from the retained report.')
        line_number = choices[0]
    if type(line_number) is not int or line_number not in choices:
        raise _error('Choose a current declaration line from this report.')
    text = lines[line_number - 1]
    if not text.strip() or len(text.encode('utf8')) > 2048:
        raise _error('Select a short, complete declaration line for review.')
    if re.search(r'\b(if|when|unless|would|could|might|proposed|planned|pending|example|'
                 r'not|never|previously|formerly|expired|cancelled|canceled|'
                 r'trigger|triggers|exercise|drill|testing|test|demo)\b|\bno\s+longer\b|\b(?:NOT|NO)\s*MAGCON', text, re.I):
        raise _error('This line needs further review before it can be used as a current declaration.')
    if len(set(re.findall(r'\bMAGCON\s*\+?\s*L?\s*([1-5])\b', text, re.I))) > 1:
        raise _error('This line names competing conditions; choose one clear current declaration.')
    # A declaration under a trigger heading is still conditional even if its
    # own short line contains no "if". Do not interpret a prospective list.
    headings = [line for line in lines[:line_number - 1] if line.strip().endswith(':')]
    if headings and re.search(r'\btriggers?\b', headings[-1], re.I):
        raise _error('This statement belongs to a trigger list, not a current-condition declaration.')
    return dict(line_number=line_number, text=text)


def _clock(source, now):
    if (not source['receiver_capture_available'] or source['receive_time_basis'] not in
            {'js8_api_utc', 'js8_api_event_time', 'js8_directed_log_utc'}):
        raise _error('The original received-from record and source clock must be available before Apply.')
    stamp = datetime.fromisoformat(source['source_timestamp_for_policy_review'])
    processed = source['local_processed_timestamp']
    if (stamp > now + timedelta(minutes=5) or type(processed) not in (int, float)
            or not math.isfinite(processed) or processed <= 0
            or processed > now.timestamp() + 300 or stamp.timestamp() > processed + 300):
        raise _error('The source or local processing clock needs review before Apply.')


def _bindings(conn, source, observation_id, semantic):
    native_id = source['source_ref'].split(':', 1)[1].split('#', 1)[0]
    base = 'spotter_traffic:' + native_id
    receipt = semantic['receipt']
    keys = [('candidate', observation_id), ('operator', source['recorded_sender']), ('native', native_id),
            ('canonical_manifest', source['parent_id']), ('parent', source['parent_id']),
            ('item', source['parent_id']), ('receipt_ref', owners._json([receipt[k] for k in ('source_id', 'external_kind', 'external_key')])),
            ('link', base), ('context', source['item_id']), ('grouping', source['parent_id']),
            ('receive', native_id), ('source_index', base)]
    ordinary = conn.execute("SELECT o.observation_id FROM intelligence_observation_sources s JOIN observation_projection o ON o.observation_id=s.observation_id WHERE s.source_ref=? AND o.source_family='spotter' AND o.source_ref=? LIMIT 3", (base, base)).fetchall()
    if len(ordinary) > 2:
        raise _error('The ordinary source bridge is ambiguous; refresh the source index.')
    keys += [('bridge', row[0]) for row in ordinary]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='js8spotter_import_log'").fetchone():
        keys.append(('import', native_id))
    return sorted(keys)


def _scope_qualifiers(text, matched_text):
    qualifiers = set()
    for occurrence in re.finditer(re.escape(matched_text), text):
        qualifier = re.search(r'\b(national|regional)(?:\s*(?:/|&|and)\s*(national|regional))?'
                              r'\s*(?:condition\s*)?[\s:()—–-]*$', text[:occurrence.start()], re.I)
        if qualifier:
            qualifiers.update(word.lower() for word in qualifier.groups() if word)
    return sorted(qualifiers)


def _snapshot(conn, identity, observation_id, scope, line_number, now, *, install=False):
    reviewed, policy, semantic = sources._review_conn(conn, observation_id, scope, with_evidence=True)
    if not reviewed.get('sender_policy_match') or reviewed['state'] != 'Ready for source review':
        raise _error('; '.join(reviewed['requirements']))
    source, sender = reviewed['source'], reviewed['sender']
    _clock(source, now)
    declaration = _declaration(source, line_number)
    rule, rules_hash, all_rules = _rules(conn, source['rule_id'])
    rule_group = rule['operating_group'] or _first_group(rule['target_groups'], semantic['native_groups'], semantic['native']['to_call'])
    if normalize_logical_group_name(rule_group) != policy['document']['group']:
        raise _error('The current saved rule belongs to a different operating group.')
    geographic = policy['document']['scope_kind']
    if rule['scope'] in {'national', 'regional'} and rule['scope'] != geographic:
        raise _error('The saved rule explicitly names a different geographic scope.')
    qualifiers = set(_scope_qualifiers(declaration['text'], source['matched_text']))
    if len(qualifiers) > 1:
        raise _error('This declaration names more than one geographic scope; keep it pending for review.')
    if qualifiers and qualifiers != {geographic}:
        raise _error('The selected line explicitly names a different geographic scope.')
    relevant = []
    for item in all_rules:
        item_group = item['operating_group'] or _first_group(item['target_groups'], semantic['native_groups'], semantic['native']['to_call'])
        if (normalize_logical_group_name(item_group) == policy['document']['group']
                and (item['scope'] not in {'national', 'regional'} or item['scope'] == geographic)):
            relevant.append({k: v for k, v in item.items() if k not in {'name', 'notes'}})
    if install:
        _schema(conn, create=True)
        facts._schema(conn, create=True)
        # Standard owner, empty bookkeeping only: no import or legacy backfill.
        from freqinout.core.js8spotter_importer import _ensure_import_log_table
        _ensure_import_log_table(conn)
    keys = _bindings(conn, source, observation_id, semantic)
    main = epochs.watch(conn, keys) if install else epochs.read(conn, keys)
    settings = (epochs.watch(conn, [('rule', 'condition_alert_rules')], db='authority_settings') if install
                else epochs.read(conn, [('rule', 'condition_alert_rules')], db='authority_settings'))
    doc = policy['document']
    scope_value = {key: doc[key] for key in ('group', 'scope_kind', 'region')}
    message = dict(source_family='JS8SPOTTER', source_ref=source['source_ref'],
        from_call=sender['callsign'], to_target=semantic['native']['to_call'], groups=semantic['native_groups'],
        text=declaration['text'], trusted_operator=sender['trusted'], operator_groups=sender['groups'],
        operator_roles=[sender['role']] if sender['role'] else [], operator_tiers=[],
        auth_state='', trusted_state='', effective_context=semantic['context'])
    public_source = {k: v for k, v in source.items() if k not in {'text', 'receiver_requirements'}}
    snapshot = dict(observation_id=observation_id, source_sha256=reviewed['source_sha256'], source_text=source['text'],
        scope=scope_value, source=public_source, sender=sender, policy=policy,
        rule=rule, match_rules=relevant, rules_sha256=rules_hash, declaration=declaration, message=message,
        profile_identity=identity, epochs_main=main, epochs_settings=settings,
        bindings=[list(row) for row in keys])
    return snapshot


def _saved_snapshot(snapshot):
    value = deepcopy(snapshot)
    value.pop('source_text', None)  # The retained source owns the full body, not each review receipt.
    return value


def _public(review_id, document, *, source_text=None):
    snapshot = document['snapshot']
    source = deepcopy(snapshot['source'])
    if source_text is not None:
        source['text'] = source_text
    return dict(review_version=1, review_id=review_id, scope=deepcopy(snapshot['scope']),
        source=source, sender=deepcopy(snapshot['sender']),
        rule=dict(id=snapshot['rule']['id'], name=snapshot['rule']['name']),
        declaration=deepcopy(snapshot['declaration']), proposed_level=document['match']['level'],
        source_scope_qualifiers=_scope_qualifiers(snapshot['declaration']['text'], document['match']['matched_text']),
        prepared_utc=document['prepared_utc'], state='Awaiting scope confirmation',
        mode='reminder_only', commandable=False)


@_safe_review
def prepare_update(db, settings_db, observation_id, group, *, scope_kind, region='',
                   review_id, actor, line_number=None, now_utc=None, cancelled=None):
    packages._uuid(review_id)
    actor = owners._text(actor, 'Review owner')
    observation_id = owners._text(observation_id, 'Condition candidate')
    scope = facts._scope(group, region, scope_kind)
    now = _now(now_utc)
    intent = dict(observation_id=observation_id, scope_key=scope, actor=actor, line_number=line_number)
    with _connection(db, settings_db, write=True) as (conn, identity):
        snapshot = _snapshot(conn, identity, observation_id, scope, line_number, now, install=True)
    # No profile transaction is held while a custom expression executes.
    all_matches = bounded_match(snapshot['match_rules'], snapshot['message'], cancelled=cancelled)
    if len({m['level'] for m in all_matches}) > 1:
        raise _error('Current rules find competing conditions in this line; keep it pending for review.')
    matches = [m for m in all_matches if m['rule_id'] == snapshot['rule']['id']]
    if (not matches or matches[0]['level'] != snapshot['source']['candidate_level']
            or matches[0]['matched_text'] != snapshot['source']['matched_text']):
        raise _error('The current saved rule no longer matches this declaration and received sender.')
    match = {k: matches[0][k] for k in ('rule_id', 'level', 'matched_text')}
    document = dict(review_id=review_id, snapshot=_saved_snapshot(snapshot), match=match, prepared_utc=now.isoformat(), actor=actor)
    with _connection(db, settings_db, write=True) as (conn, identity):
        if cancelled is not None and cancelled():
            raise _error('Condition review was cancelled; no condition was applied.')
        current = _snapshot(conn, identity, observation_id, scope, line_number, now)
        if current != snapshot:
            raise _error()
        prior = _read_document(conn, 'sop_condition_reviews', 'review_id', review_id,
            ('intent_json', 'intent_sha256', 'document_json', 'document_sha256'))
        if prior is not None:
            if prior[0] != intent or prior[1]['snapshot'] != _saved_snapshot(snapshot) or prior[1]['match'] != match:
                raise _error('This review identity already belongs to different evidence; start a fresh review.')
            return _public(review_id, prior[1], source_text=snapshot['source_text'])
        if cancelled is not None and cancelled():
            raise _error('Condition review was cancelled; no condition was applied.')
        conn.execute('INSERT INTO sop_condition_reviews VALUES(?,?,?,?,?)',
            (review_id, owners._json(intent), owners._hash(intent), owners._json(document), owners._hash(document)))
        return _public(review_id, document, source_text=snapshot['source_text'])


def _stable_snapshot(snapshot):
    value = _saved_snapshot(snapshot)
    for key in ('epochs_main', 'epochs_settings'):
        value[key].pop('schema_cookie', None)
    return value


def _current_snapshot(conn, identity, document, now, *, historical=False):
    saved = document['snapshot']
    current = _saved_snapshot(_snapshot(conn, identity, saved['observation_id'], facts._scope(**saved['scope']),
                        saved['declaration']['line_number'], now))
    if historical:
        # New unrelated tables cannot revoke an already accepted condition.
        # Exact watched dependency schemas/triggers/generations still must match.
        current = _stable_snapshot(current)
        saved = _stable_snapshot(saved)
    if current != saved:
        raise _error()
    return current


@_safe_review
def apply_update(db, settings_db, review_id, *, request_id, actor, reason,
                 confirmed_scope, confirms_current_declaration, now_utc=None):
    packages._uuid(review_id)
    packages._uuid(request_id)
    actor, reason = owners._text(actor, 'Review owner'), owners._text(reason, 'Review reason')
    now = _now(now_utc)
    if confirms_current_declaration is not True or not isinstance(confirmed_scope, dict):
        raise _error('Confirm that this message declares the current condition and select its authorized scope.')
    intent = dict(review_id=review_id, actor=actor, reason=reason,
                  confirmed_scope=deepcopy(confirmed_scope), confirms_current_declaration=True)
    with _connection(db, settings_db, write=True) as (conn, identity):
        if not _schema(conn):
            raise _error('Prepare this source for review before Apply.')
        replay = _read_document(conn, 'sop_condition_admission_commands', 'request_id', request_id,
                               ('intent_json', 'intent_sha256', 'result_json', 'result_sha256'))
        if replay is not None:
            if replay[0] != intent:
                raise _error('This Apply command already has different intent.')
            return dict(replay[1], replayed=True)
        prior = _read_document(conn, 'sop_condition_reviews', 'review_id', review_id,
            ('intent_json', 'intent_sha256', 'document_json', 'document_sha256'))
        if prior is None:
            raise _error('Prepare this source for review before Apply.')
        document = prior[1]
        snapshot = _current_snapshot(conn, identity, document, now)
        if confirmed_scope != snapshot['scope']:
            raise _error('The confirmed scope differs from the reviewed permitted scope.')
        if now < datetime.fromisoformat(document['prepared_utc']):
            raise _error('The local clock precedes this review; refresh before Apply.')
        from freqinout.core import sop_adoption_condition as conditional_work
        work_context = conditional_work.before_update(conn, identity, snapshot['scope'], now)
        # Evidence identity is independent of actor/comment/Prepare request ID.
        evidence_id = owners._hash(dict(snapshot=_stable_snapshot(snapshot), match=document['match']))
        evidence_ref = 'sop-condition:' + evidence_id
        sender = snapshot['sender']
        source = snapshot['source']
        scope_key = facts._scope(**snapshot['scope'])
        previous = facts._load(conn, scope_key)
        proposal = dict(snapshot['scope'], level=document['match']['level'],
            observation_id='sop-review:' + review_id, received_utc=source['source_timestamp_for_policy_review'])
        if previous is not None and previous['evidence_ref'] == evidence_ref:
            qualified = _qualified_fact(conn, identity, snapshot['scope']['group'], snapshot['scope']['region'],
                                        snapshot['scope']['scope_kind'], now)
            if qualified is None:
                raise _error('The current condition does not match its retained authority evidence; review its history before Apply.')
            result = dict(decision='duplicate', fact=previous, reasons=('This exact reviewed source was already processed.',))
        else:
            # The accepted observation is an explicit operator review decision,
            # not a fabricated second radio receipt. Its source UTC stays intact.
            result = facts._apply_fact_conn(conn, proposal, policy=policies.reducer_policy(snapshot['policy']),
                sender=dict(callsign=sender['callsign'], roles=[sender['role']] if sender['role'] else [],
                            trusted=sender['trusted'], signed=False, evidence_ref=evidence_ref))
        existing = _read_document(conn, 'sop_condition_admissions', 'evidence_id', evidence_id,
                                 ('document_json', 'document_sha256'))
        if existing is None:
            recorded = dict(document, application=dict(actor=actor, reason=reason, request_id=request_id,
                recorded_utc=now.isoformat(), decision=result['decision']))
            conn.execute('INSERT INTO sop_condition_admissions VALUES(?,?,?,?)',
                (evidence_id, scope_key, owners._json(recorded), owners._hash(recorded)))
        elif (_stable_snapshot(existing[0]['snapshot']) != _stable_snapshot(snapshot)
              or existing[0]['match'] != document['match']):
            raise _error('Condition evidence identity has conflicting content.')
        work = conditional_work.after_update(conn, identity, work_context, request_id=request_id, now=now)
        response = dict(decision=result['decision'], fact=result['fact'], reasons=list(result['reasons']),
                        work=work,
                        review_id=review_id, replayed=False, mode='reminder_only', commandable=False)
        conn.execute('INSERT INTO sop_condition_admission_commands VALUES(?,?,?,?,?)',
            (request_id, owners._json(intent), owners._hash(intent), owners._json(response), owners._hash(response)))
        return response


def _qualified_fact(conn, identity, group, region, scope_kind, now):
    try:
        if not facts._schema(conn):
            return None
        fact = facts._load(conn, facts._scope(group, region, scope_kind))
        if fact is None:
            return None
        ref = fact.get('evidence_ref', '')
        if not _schema(conn) or not re.fullmatch(r'sop-condition:[a-f0-9]{64}', ref):
            return None
        saved = _read_document(conn, 'sop_condition_admissions', 'evidence_id', ref.split(':', 1)[1],
                               ('document_json', 'document_sha256'))
        if saved is None:
            return None
        document = saved[0]
        if document.get('application', {}).get('decision') != 'accepted':
            return None
        stored_scope = conn.execute('SELECT CASE WHEN LENGTH(CAST(scope_key AS BLOB))=64 THEN scope_key END FROM sop_condition_admissions WHERE evidence_id=?', (ref.split(':', 1)[1],)).fetchone()
        if stored_scope != (facts._scope(group, region, scope_kind),):
            return None
        evidence_id = owners._hash(dict(snapshot=_stable_snapshot(document['snapshot']), match=document['match']))
        if ref != 'sop-condition:' + evidence_id:
            return None
        current = _current_snapshot(conn, identity, document, now, historical=True)
        if (facts._scope(**current['scope']) != facts._scope(group, region, scope_kind)
                or fact['authority_ref'] != str(current['policy']['policy_id']) + ':' + str(current['policy']['revision'])
                or fact['source_call'] != current['sender']['callsign']
                or fact['observation_id'] != 'sop-review:' + document['review_id']
                or fact['level'] != document['match']['level']
                or fact['received_utc'] != current['source']['source_timestamp_for_policy_review']):
            return None
        return fact
    except (CatalogError, sqlite3.Error, KeyError, AttributeError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _posture_conn(conn, identity, group, region, now):
    raw, current, missing = {}, {}, []
    scopes = [('national', '')] + ([('regional', region)] if region else [])
    try:
        available = facts._schema(conn)
    except (sqlite3.Error, ValueError):
        available = False
        missing.append('Condition evidence storage needs review.')
    if available:
        for kind, area in scopes:
            try:
                raw[kind] = facts._load(conn, facts._scope(group, area, kind))
            except (sqlite3.Error, ValueError, TypeError, RecursionError):
                missing.append(kind.capitalize() + ' condition evidence needs review.')
                continue
            current[kind] = _qualified_fact(conn, identity, group, area, kind, now)
            if raw[kind] is not None and current[kind] is None:
                missing.append(kind.capitalize() + ' source authority is unavailable or changed; review it before using conditional guidance.')
    result = evaluate_posture(group, region, national=current.get('national'), regional=current.get('regional'))
    # Presentation must not infer a national floor from a regional/effective
    # value. Publish only separately qualified accepted scope levels.
    for kind in ('national', 'regional'):
        fact = current.get(kind)
        result[kind + '_level'] = fact['level'] if fact and fact['authority'] == 'accepted' else None
    if missing:
        result.update(state='Applicability needs review', effective_level=None, national_complete=False,
                      reasons=tuple(dict.fromkeys([*result['reasons'], *missing])))
    # A typed retained fact can preserve caution, but cannot grant a duty when
    # its live authority proof is missing. Do not silently relax protection.
    protective = [f['protective_level'] for f in raw.values() if f is not None]
    if result['protective_level'] is not None:
        protective.append(result['protective_level'])
    result['protective_level'] = min(protective) if protective else None
    return result


@_safe_review
def review_posture(db, settings_db, group, region='', *, now_utc=None):
    now = _now(now_utc)
    with _connection(db, settings_db) as (conn, identity):
        return _posture_conn(conn, identity, group, region, now)
