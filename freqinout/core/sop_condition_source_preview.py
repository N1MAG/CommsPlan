"""Read-only retained Spotter source review; never condition admission.

Alert summaries, body origin names and report trust do not establish authority.
Current declaration-rule/scope/time admission remains a separate owning gate.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
import re
import sqlite3

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_condition_policy_store as policies
from freqinout.core import sop_condition_store as facts
from freqinout.core import sop_import_service as packages
from freqinout.core.sop_applicability import accept_fact
from freqinout.core.intelligence_receipt_context import resolve_item_context
from freqinout.core.message_canonical_identity import canonical_station_message_id
from freqinout.core.message_intelligence import analyze_spotter_text
from freqinout.core.message_intelligence_items import prepare_intelligence_items, automation_eligible, TrafficContext, PARSER_VERSION
from freqinout.core.message_intelligence_item_store import ITEM_POLICY_VERSION
from freqinout.core.message_traffic_policy import source_context_from_metadata
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.core.operator_roles import normalize_operator_role
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.spotter_receive_evidence import read_receive_evidence, ReceiveEvidenceError

_MAX_SOURCE_BYTES = 1024 * 1024
_READ_FIELDS = {
    'observation_projection': ('observation_id', 'source_family', 'source_ref', 'received_utc', 'from_call', 'provenance_json', 'groups_json'),
    'operator_checkins': ('callsign', 'operator_id', 'groups_json', 'group1', 'group2', 'group3', 'roster_parent_group', 'roster_region', 'group_role', 'trusted'),
    'spotter_traffic': ('id', 'raw_text', 'decoded_text', 'from_call', 'to_call', 'form_id', 'utc_ts', 'utc_str', 'relay_via', 'source_radio_id', 'js8_instance_id', 'ingested_ts'),
    'message_external_refs': ('message_id', 'source_id', 'external_kind', 'external_key', 'metadata_json'),
    'intelligence_receipt_links': ('source_ref', 'parent_id'),
    'message_projection': ('message_id', 'deleted', 'archived', 'inbox_visible', 'intelligence_json'),
    'message_intelligence_parents': ('parent_id', 'body_complete', 'is_bulletin', 'source_text', 'parent_revision', 'parser_version', 'policy_version'),
    'message_intelligence_items': ('item_id', 'parent_id', 'parent_revision', 'ordinal', 'context_kind', 'context_conflicted', 'data_json'),
    'intelligence_segmentation_overrides': ('revision', 'parent_revision', 'spans_json'),
    'intelligence_item_context_overrides': ('revision', 'kind', 'reason'),
}
_FIELD_LIMITS = {
    'raw_text': _MAX_SOURCE_BYTES, 'decoded_text': _MAX_SOURCE_BYTES, 'source_text': _MAX_SOURCE_BYTES,
    'intelligence_json': 8 * _MAX_SOURCE_BYTES, 'provenance_json': 65536,
    'metadata_json': 65536, 'groups_json': 65536,
    'data_json': 2 * _MAX_SOURCE_BYTES, 'spans_json': 65536, 'reason': 65536,
}


class _NeedsReview(ValueError):
    pass


def _bounded_rows(conn, table, where, values, *, limit=2, order=''):
    fields = _READ_FIELDS[table]
    # Check byte lengths in SQLite before materializing a corrupt/oversized
    # value. Only selected evidence columns are loaded, never unrelated blobs.
    suffix = ' FROM ' + table + ' WHERE ' + where + (' ORDER BY ' + order if order else '') + ' LIMIT ' + str(limit)
    sizes = conn.execute('SELECT ' + ','.join('LENGTH(CAST(' + name + ' AS BLOB))' for name in fields)
                         + suffix, values).fetchall()
    if any(size is not None and size > _FIELD_LIMITS.get(name, 512) for row in sizes for name, size in zip(fields, row)):
        raise _NeedsReview('Retained source details exceed the bounded review limit.')
    cursor = conn.execute('SELECT ' + ','.join(fields) + suffix, values)
    rows = cursor.fetchall()
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in rows]


def _one(conn, table, where, values):
    rows = _bounded_rows(conn, table, where, values)
    if len(rows) != 1:
        raise _NeedsReview('A unique retained source or operator record could not be confirmed.')
    return rows[0]


def _latest(conn, table, key, value):
    rows = _bounded_rows(conn, table, key + '=? AND revision=(SELECT MAX(revision) FROM ' + table + ' WHERE ' + key + '=?)', (value, value))
    if not rows:
        return None
    if len(rows) != 1 or type(rows[0]['revision']) is not int or rows[0]['revision'] < 1:
        raise _NeedsReview('The latest source review record is ambiguous or incompatible.')
    return rows[0]


def _json(raw, *, limit=_MAX_SOURCE_BYTES * 2):
    if not isinstance(raw, str) or len(raw.encode('utf8')) > limit:
        raise _NeedsReview('Source details are incomplete or exceed the review limit.')
    # Reuse strict duplicate-key/non-finite JSON handling; a checksum here is
    # only a snapshot integrity tool, never authentication of the source.
    return owners._decode(raw, hashlib.sha256(raw.encode('utf8')).hexdigest())


def _call(value):
    value = str(value or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9/-]{0,31}', value):
        raise _NeedsReview('The recorded sender identity needs review.')
    return value


def _roster(conn, call, policy):
    row = _one(conn, 'operator_checkins', 'callsign=? COLLATE NOCASE', (call,))
    required = {'operator_id', 'groups_json', 'group1', 'group2', 'group3', 'roster_parent_group',
                'roster_region', 'group_role', 'trusted'}
    if not required <= row.keys() or not isinstance(row['operator_id'], str) or not row['operator_id'].strip():
        raise _NeedsReview('HF operator identity and authority details need review.')
    groups = _json(row['groups_json'] or '[]', limit=65536)
    if not isinstance(groups, list) or len(groups) > 200:
        raise _NeedsReview('HF operator group membership needs review.')
    groups = [*groups, *(row[key] for key in ('group1', 'group2', 'group3', 'roster_parent_group'))]
    membership = set()
    for value in groups:
        if value in (None, ''):
            continue
        if not isinstance(value, str) or len(value) > 120 or not value.isprintable():
            raise _NeedsReview('HF operator group membership needs review.')
        normalized = normalize_logical_group_name(value)
        if normalized:
            membership.add(normalized)
    role = normalize_operator_role(row['group_role'])
    region = str(row['roster_region'] or '').strip().upper()
    if len(region) > 120 or (region and not region.isprintable()):
        raise _NeedsReview('HF operator region needs review.')
    doc = policy['document']
    reasons = []
    if doc['group'] not in membership:
        reasons.append('The recorded sender is not an explicit member of this operating group.')
    if doc['scope_kind'] == 'regional' and region != doc['region']:
        reasons.append('The recorded sender does not match this regional authority scope.')
    trusted = type(row['trusted']) is int and row['trusted'] == 1
    return dict(operator_id=row['operator_id'].strip(), callsign=call, groups=sorted(membership),
                region=region, role=role, trusted=trusted), reasons


def _complete_items(conn, parent, index, text):
    """Verify the writer's full prepared manifest, including manual grouping.

    The compact canonical snapshot retains every item identity/span even when
    display text is shortened. A surviving selected row alone proves neither
    completeness nor uniqueness after an interrupted/corrupt index update.
    """
    metadata = _json(parent['intelligence_json'], limit=8 * _MAX_SOURCE_BYTES)
    prepared = metadata.get('items_v1') if isinstance(metadata, dict) else None
    if (not isinstance(prepared, dict) or prepared.get('parent_id') != parent['message_id']
            or prepared.get('parent_revision') != index['parent_revision']
            or prepared.get('parser_version') != index['parser_version']
            or index['parser_version'] != PARSER_VERSION or index['policy_version'] != ITEM_POLICY_VERSION
            or prepared.get('body_complete') is not True
            or type(prepared.get('is_bulletin')) is not bool
            or bool(prepared.get('is_bulletin')) != bool(index['is_bulletin'])):
        raise _NeedsReview('The complete canonical preparation snapshot needs review.')
    expected = prepared.get('items')
    if (not isinstance(expected, list) or not 0 < len(expected) <= 200
            or any(not isinstance(item, dict) for item in expected)):
        raise _NeedsReview('The complete canonical item manifest needs review.')
    rows = _bounded_rows(conn, 'message_intelligence_items', 'parent_id=?', (parent['message_id'],),
                         limit=201, order='ordinal,item_id')
    if len(rows) != len(expected):
        raise _NeedsReview('The canonical report item set is incomplete or changed.')
    result, layout = {}, []
    for ordinal, (row, manifest) in enumerate(zip(rows, expected), 1):
        data = _json(row['data_json'])
        if (not isinstance(data, dict) or row['item_id'] in result
                or type(row['ordinal']) is not int or row['ordinal'] != ordinal
                or type(data.get('ordinal')) is not int or data['ordinal'] != ordinal
                or type(manifest.get('ordinal')) is not int or manifest['ordinal'] != ordinal
                or row['parent_revision'] != index['parent_revision']
                or data.get('item_id') != row['item_id']
                or data.get('parent_id') != parent['message_id']
                or data.get('parent_revision') != index['parent_revision']
                or data.get('body_complete') is not True):
            raise _NeedsReview('The canonical item lineage is incomplete or changed.')
        fields = ('item_id', 'parent_id', 'parent_revision', 'ordinal', 'start', 'end', 'heading', 'context', 'body_complete')
        if any(data.get(field) != manifest.get(field) for field in fields):
            raise _NeedsReview('The canonical item and its preparation manifest disagree.')
        context = data.get('context')
        if (not isinstance(context, dict) or type(context.get('conflicted')) is not bool
                or row['context_kind'] != context.get('kind')
                or row['context_conflicted'] != int(context['conflicted'])):
            raise _NeedsReview('The canonical context index and source evidence disagree.')
        begin, end = data.get('start'), data.get('end')
        if (type(begin) is not int or type(end) is not int or not 0 <= begin < end <= len(text)
                or data.get('text') != text[begin:end].replace('\\n', '\n')
                or manifest.get('text') != data['text'][:1200]):
            raise _NeedsReview('The canonical item no longer matches its retained source span.')
        result[row['item_id']] = dict(row=row, data=data)
        layout.append({field: data[field] for field in fields})
    grouping = _latest(conn, 'intelligence_segmentation_overrides', 'parent_id', parent['message_id'])
    if grouping:
        spans = _json(grouping['spans_json'], limit=65536)
        if (prepared.get('segmentation_revision') != grouping['revision']
                or grouping['parent_revision'] != index['parent_revision']
                or spans != [[item['start'], item['end']] for item in expected]):
            raise _NeedsReview('The report grouping changed; refresh its source review.')
    elif prepared.get('segmentation_revision') is not None:
        raise _NeedsReview('The retained report grouping evidence is unavailable.')
    return result, owners._hash(dict(items=layout, grouping_revision=grouping['revision'] if grouping else None))


def _source(conn, observation_id):
    observation = _one(conn, 'observation_projection', 'observation_id=?', (observation_id,))
    if observation['source_family'] != 'condition_alert':
        raise _NeedsReview('Choose a condition-alert candidate linked to a retained report.')
    provenance = _json(observation['provenance_json'], limit=65536)
    if not isinstance(provenance, dict) or provenance.get('source_type') != 'condition_alert':
        raise _NeedsReview('The candidate declaration needs source review.')
    level, matched, rule = (provenance.get(key) for key in ('condition_level', 'matched_text', 'rule_id'))
    if type(level) is not int or not 1 <= level <= 5 or not isinstance(matched, str) or not 0 < len(matched) <= 2048 or not isinstance(rule, str) or not rule:
        raise _NeedsReview('The candidate declaration needs source review.')
    owners._text(rule, 'Candidate rule identity')
    source_ref = str(observation['source_ref'] or '')
    if provenance.get('source_ref') != source_ref:
        raise _NeedsReview('The candidate source references disagree.')
    candidate_groups = _json(observation['groups_json'], limit=65536)
    if (not isinstance(candidate_groups, list) or not 0 < len(candidate_groups) <= 200
            or not isinstance(candidate_groups[0], str) or not candidate_groups[0].isprintable()):
        raise _NeedsReview('The candidate operating group needs review.')
    candidate_group = normalize_logical_group_name(candidate_groups[0])
    if not candidate_group:
        raise _NeedsReview('The candidate operating group needs review.')
    found = re.fullmatch(r'spotter_traffic:([1-9][0-9]*)(?:#item:([a-f0-9]{64}))?', source_ref)
    if not found:
        raise _NeedsReview('This source family needs a qualified retained-source adapter.')
    native_id, child_id = found.groups()
    base = 'spotter_traffic:' + native_id
    native = _one(conn, 'spotter_traffic', 'id=?', (int(native_id),))
    raw = str(native['raw_text'] or '').strip()
    decoded = str(native['decoded_text'] or '').strip() or raw
    if not raw or max(len(raw.encode('utf8')), len(decoded.encode('utf8'))) > _MAX_SOURCE_BYTES:
        raise _NeedsReview('The retained report is incomplete or exceeds the source review limit.')
    claimed = _call(native['from_call'])
    if _call(observation['from_call']) != claimed or str(observation['received_utc'] or '') != str(native['utc_str'] or ''):
        raise _NeedsReview('Candidate sender or source time changed; refresh the source review.')
    source_key = str(native.get('js8_instance_id') or '').strip() or str(native.get('source_radio_id') or '').strip() or 'legacy'
    source_id = 'spotter:' + source_key
    receipt = _one(conn, 'message_external_refs', 'source_id=? AND external_kind=? AND external_key=?',
                   (source_id, 'spotter_message', native_id))
    metadata = _json(receipt['metadata_json'], limit=65536)
    if not isinstance(metadata, dict) or metadata.get('source_table') != 'spotter_traffic' or str(metadata.get('row_id')) != native_id:
        raise _NeedsReview('The retained receipt link needs review.')
    if metadata.get('receipt_source_kind') != 'fio_spotter_receive':
        raise _NeedsReview('Imported source timing and sender provenance require separate review.')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='js8spotter_import_log'").fetchone():
        if conn.execute("SELECT 1 FROM js8spotter_import_log WHERE imported_kind='spotter_traffic' AND CAST(imported_id AS TEXT)=? LIMIT 1", (native_id,)).fetchone():
            raise _NeedsReview('Imported source timing and sender provenance require separate review.')
    utc_ts = float(native['utc_ts'] or 0)
    if not math.isfinite(utc_ts):
        raise _NeedsReview('The source timestamp needs review.')
    form = str(native['form_id'] or '').strip()
    form = form if form.startswith('F!') else 'F!' + form if form else ''
    parent_id = canonical_station_message_id('spotter', event_ts=utc_ts, from_call=native['from_call'],
        to_call=native['to_call'], payload=raw or decoded, message_type=form,
        durable_id=source_id + ':' + native_id if utc_ts <= 0 else '')
    alias = _one(conn, 'intelligence_receipt_links', 'source_ref=?', (base,))
    if receipt['message_id'] != parent_id or alias['parent_id'] != parent_id:
        raise _NeedsReview('The source was relinked or its canonical identity changed.')
    parent = _one(conn, 'message_projection', 'message_id=?', (parent_id,))
    if parent['deleted'] or parent['archived'] or not parent['inbox_visible']:
        raise _NeedsReview('The canonical report is hidden or no longer available for new source review.')
    index = _one(conn, 'message_intelligence_parents', 'parent_id=?', (parent_id,))
    if (index['body_complete'] != 1 or index['source_text'] != decoded
            or index['parent_revision'] != hashlib.sha256(decoded.encode('utf8')).hexdigest()):
        raise _NeedsReview('The report index is incomplete or changed; refresh the source review.')
    count = conn.execute('SELECT COUNT(*) FROM (SELECT 1 FROM message_intelligence_items WHERE parent_id=? LIMIT 201)', (parent_id,)).fetchone()[0]
    if not 0 < count <= 200:
        raise _NeedsReview('The canonical report has an incomplete or excessive item set.')
    size = conn.execute('SELECT SUM(LENGTH(CAST(data_json AS BLOB))) FROM message_intelligence_items WHERE parent_id=?', (parent_id,)).fetchone()[0]
    if not isinstance(size, int) or size > 8 * _MAX_SOURCE_BYTES:
        raise _NeedsReview('The canonical item details exceed the source review limit.')
    complete, layout_revision = _complete_items(conn, parent, index, decoded)
    info = analyze_spotter_text(raw, form_name='MCF' + str(native['form_id'] or ''),
                                from_call=native['from_call'], to_call=native['to_call'])
    prepared = prepare_intelligence_items(base, raw, subject=info.subject,
                                         source_context=source_context_from_metadata(info.metadata))
    candidates = [item for item in prepared.items if item.item_id == child_id] if child_id else list(prepared.items) if not prepared.is_bulletin else []
    if len(candidates) != 1:
        raise _NeedsReview('The candidate no longer identifies one exact native report item.')
    native_item = candidates[0]
    if matched not in native_item.text and matched not in raw[native_item.start:native_item.end]:
        raise _NeedsReview('The candidate declaration is no longer present in that source item.')
    # A real ordinary native observation may prove the raw/decoded whole-row
    # bridge. Do not fabricate the saved span/revision of an alert summary.
    native_rows = conn.execute('''SELECT CASE WHEN LENGTH(CAST(o.provenance_json AS BLOB))<=? THEN o.provenance_json END
        FROM intelligence_observation_sources s JOIN observation_projection o ON o.observation_id=s.observation_id
        WHERE s.source_ref=? AND o.source_family='spotter' AND o.source_ref=? LIMIT 2''',
        (2 * _MAX_SOURCE_BYTES, base, base)).fetchall()
    ordinary = None
    if len(native_rows) == 1:
        try:
            saved = _json(native_rows[0][0])
            if isinstance(saved, dict):
                ordinary = dict(source_family='spotter', source_ref=base, provenance=saved)
        except (CatalogError, _NeedsReview):
            # Exact current item text may prove the link without this older
            # observation. A raw/decoded bridge still requires valid evidence.
            pass
    # The shared resolver reads a latest override. Fence its byte size before
    # it materializes any candidate's reason text; only numeric maxima cross
    # this read boundary, even for a corrupt oversized override.
    override_sizes = conn.execute('''SELECT MAX(LENGTH(CAST(o.kind AS BLOB))),MAX(LENGTH(CAST(o.reason AS BLOB)))
        FROM intelligence_item_context_overrides o JOIN message_intelligence_items i ON i.item_id=o.item_id
        WHERE i.parent_id=? AND o.revision=(SELECT MAX(x.revision) FROM intelligence_item_context_overrides x WHERE x.item_id=o.item_id)''', (parent_id,)).fetchone()
    if any(size is not None and size > limit for size, limit in zip(override_sizes, (512, 65536))):
        raise _NeedsReview('The current context review exceeds the bounded source limit.')
    resolved = resolve_item_context(conn, source_ref, native_item, native_observation=ordinary)
    if not resolved or resolved['parent_id'] != parent_id or not resolved['item_id']:
        raise _NeedsReview('A unique current canonical source item could not be proved.')
    context = TrafficContext(**resolved['context'])
    if not automation_eligible(context):
        raise _NeedsReview('Exercise, test or conflicting traffic cannot supply this condition source.')
    selected = complete.get(resolved['item_id'])
    if selected is None:
        raise _NeedsReview('The resolved source item is no longer in the complete report.')
    item, data = selected['row'], selected['data']
    override = _latest(conn, 'intelligence_item_context_overrides', 'item_id', item['item_id'])
    semantic = dict(observation_id=observation_id,
        candidate=dict(rule_id=rule, condition_level=level, matched_text=matched,
                       scope=provenance.get('scope'), group=candidate_group), source_ref=source_ref,
        native_groups=list(info.groups),
        native={key: native.get(key) for key in ('id', 'utc_str', 'utc_ts', 'from_call', 'to_call', 'raw_text', 'decoded_text', 'relay_via', 'source_radio_id', 'js8_instance_id')},
        receipt={key: receipt[key] for key in ('message_id', 'source_id', 'external_kind', 'external_key', 'metadata_json')},
        parent_id=parent_id, parent_revision=index['parent_revision'], parser_version=index['parser_version'],
        policy_version=index['policy_version'], layout_revision=layout_revision,
        item=data, context=resolved['context'], context_override=override)
    relay = str(native.get('relay_via') or '').strip().upper()
    capture, capture_requirements = None, []
    sender = relay  # Legacy nonempty receiver-side evidence remains reviewable.
    try:
        capture = read_receive_evidence(conn, int(native_id))
        if capture is not None:
            supported = ((capture['source_kind'] == 'js8-api' and capture['frame_kind'] == 'RX.DIRECTED')
                         or (capture['source_kind'] == 'directed' and capture['frame_kind'] == 'DIRECTED.TXT'))
            if not supported:
                sender = ''
                capture_requirements.append('The captured frame is not a qualified directed receive frame.')
            else:
                sender = capture['transport_sender']
                if relay and relay != sender:
                    sender = ''
                    capture_requirements.append('The native relay and original receiver capture disagree.')
    except (ReceiveEvidenceError, sqlite3.Error, TypeError, KeyError, RecursionError):
        sender = ''
        capture_requirements.append('Original receiver evidence is incomplete or changed; review this source.')
    semantic['receiver_capture'] = capture
    semantic['receiver_capture_needs_review'] = bool(capture_requirements)
    processed = native.get('ingested_ts')
    processed = float(processed) if type(processed) in (int, float) and math.isfinite(processed) else None
    return dict(parent_id=parent_id, item_id=item['item_id'], source_ref=source_ref, claimed_origin=claimed,
                recorded_relay=relay, recorded_sender=sender, source_time=str(native['utc_str'] or ''),
                source_timestamp_for_policy_review=datetime.fromtimestamp(utc_ts, timezone.utc).isoformat() if utc_ts > 0 else None,
                time_basis='Source log/message time; not an independently verified arrival time.',
                receive_time_basis=capture['time_basis'] if capture is not None else 'unknown',
                receive_frame_kind=capture['frame_kind'] if capture is not None else '',
                receiver_capture_available=capture is not None and not capture_requirements,
                receiver_requirements=capture_requirements,
                local_processed_timestamp=processed,
                context_label='Unmarked' if context.kind == 'unknown' else context.kind.capitalize(),
                text=str(data.get('text') or ''), candidate_group=candidate_group,
                candidate_level=level, matched_text=matched, rule_id=rule), semantic


def _review_conn(conn, observation_id, scope, *, with_evidence=False):
    """Existing read-only review on the caller's consistent transaction."""
    result = dict(review_version=1, state='Needs review', candidate_only=True, accepted=False,
                  commandable=False, requirements=[], source=None, sender=None, source_sha256=None)
    policy = semantic = None
    try:
        source, semantic = _source(conn, observation_id)
        result['source'] = source
        policy = None
        if policies._schema(conn):
            lengths = conn.execute('''SELECT LENGTH(CAST(p.policy_id AS BLOB)),LENGTH(CAST(p.revision AS BLOB)),
                LENGTH(CAST(p.content_json AS BLOB)),LENGTH(CAST(p.content_sha256 AS BLOB)),
                LENGTH(CAST(h.content_json AS BLOB)),LENGTH(CAST(h.content_sha256 AS BLOB))
                FROM sop_condition_policies p LEFT JOIN sop_condition_policy_history h
                ON h.policy_id=p.policy_id AND h.revision=p.revision WHERE p.scope_key=? LIMIT 2''', (scope,)).fetchall()
            limits = (512, 512, 8 * _MAX_SOURCE_BYTES, 512, 8 * _MAX_SOURCE_BYTES, 512)
            if any(size is not None and size > limit for row in lengths for size, limit in zip(row, limits)):
                raise _NeedsReview('The authority policy exceeds the bounded review limit.')
            latest_type = conn.execute('''SELECT TYPEOF(revision) FROM sop_condition_policy_history
                WHERE policy_id=(SELECT policy_id FROM sop_condition_policies WHERE scope_key=?)
                ORDER BY revision DESC LIMIT 1''', (scope,)).fetchone()
            if latest_type and latest_type[0] != 'integer':
                raise _NeedsReview('The authority policy history revision needs review.')
            policy = policies._load(conn, scope)
        if policy is None:
            raise _NeedsReview('Review and save an authority policy for this operating group and scope.')
        result['policy'] = dict(policy_id=policy['policy_id'], revision=policy['revision'], name=policy['document']['name'])
        reasons = list(source['receiver_requirements'])
        if source['candidate_group'] != policy['document']['group']:
            reasons.append('The candidate declaration belongs to a different operating group.')
        if source['recorded_sender']:
            sender, authority_reasons = _roster(conn, _call(source['recorded_sender']), policy)
            result['sender'] = sender
            reasons.extend(authority_reasons)
            if source['source_timestamp_for_policy_review'] is None:
                reasons.append('Source time needs review before sender-policy evaluation.')
            else:
                # Reuse the qualified authority rules, not a second role
                # engine. Discard its hypothetical fact: this only checks
                # the sender against policy. It does not accept the claim,
                # qualify its declaration scope or certify arrival time.
                decision = accept_fact(dict(scope_kind=policy['document']['scope_kind'],
                    group=policy['document']['group'], region=policy['document']['region'],
                    level=source['candidate_level'], observation_id=observation_id,
                    received_utc=source['source_timestamp_for_policy_review']),
                    policy=policies.reducer_policy(policy), sender=dict(callsign=sender['callsign'],
                    roles=[sender['role']] if sender['role'] else [], trusted=sender['trusted'],
                    signed=False, evidence_ref=source['source_ref']))
                if decision['decision'] != 'accepted':
                    reasons.extend(decision['reasons'])
        else:
            sender = None
            reasons.append('The actual receiver-side sender is not proved; the body origin alone is insufficient.')
        result['source_sha256'] = owners._hash(dict(source=semantic, policy=policy, sender=sender))
        result['sender_policy_match'] = not reasons
        result['requirements'] = reasons + ['Review the current declaration rule, declared scope and source time before condition admission.']
        result['state'] = 'Ready for source review' if not reasons else 'Needs review'
    except (_NeedsReview, CatalogError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
        # No repairs, schema assurance or source mutation are allowed here.
        # Keep any successfully read human source view while remaining inert.
        result['requirements'] = [str(error) if isinstance(error, (_NeedsReview, CatalogError)) else 'Retained source details are incomplete or need a compatible source adapter.']
    return (result, policy, semantic) if with_evidence else result


def review_candidate_source(db_path, observation_id, group, *, scope_kind, region=''):
    """Review source evidence only; no caller can accept a fact through this API."""
    observation_id = owners._text(observation_id, 'Condition candidate')
    scope = facts._scope(group, region, scope_kind)
    if not Path(db_path).is_file():
        return dict(review_version=1, state='Needs review', candidate_only=True, accepted=False,
                    commandable=False, requirements=['No retained station source is available.'],
                    source=None, sender=None, source_sha256=None)
    try:
        with closing(packages._connect(db_path, read_only=True)) as conn:
            conn.execute('BEGIN')
            return _review_conn(conn, observation_id, scope)
    except sqlite3.Error:
        return dict(review_version=1, state='Needs review', candidate_only=True, accepted=False,
                    commandable=False, requirements=['Retained source details are incomplete or need a compatible source adapter.'],
                    source=None, sender=None, source_sha256=None)
