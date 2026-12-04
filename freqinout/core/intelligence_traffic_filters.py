"""Read-only identity scope for retained traffic discovery (worker use only)."""
from __future__ import annotations

from freqinout.core.message_status import message_status_choices, message_status_label

import math
import sqlite3

from freqinout.core.group_utils import normalize_group_name
from freqinout.core.operator_groups import _row_groups
from freqinout.core.operator_identity import canonical_callsign


def normalize_filters(filters=None):
    raw = dict(filters or {})
    trusted_only = raw.get('trusted_only', False)
    if type(trusted_only) is not bool:
        raise ValueError('Trusted-only must be a boolean')
    values = {key: str(raw.get(key) or '').strip() for key in
              ('from_call', 'message_group', 'operator_group', 'role')}
    if any(len(value) > 512 for value in values.values()):
        raise ValueError('Traffic filter values must be 512 characters or fewer')
    values['from_call'] = values['from_call'].upper()
    values['trusted_only'] = trusted_only
    if 'keyword_match' in raw:
        mode=str(raw['keyword_match']).strip().lower()
        if mode not in ('any','all','literal'):raise ValueError('Choose Any keyword, All keywords or Exact phrase.')
        values['keyword_match']=mode
    for key in ('message_group', 'operator_group'):
        values[key] = normalize_group_name(values[key])
    values['match'] = str(raw.get('match') or 'all').lower()
    if values['match'] not in ('all', 'any'):
        raise ValueError('Choose Match all or Match any')
    for key in ('start_ts', 'end_ts'):
        if raw.get(key) not in (None, ''):
            try:
                stamp = float(raw[key])
            except (TypeError, ValueError):
                raise ValueError('Choose a valid traffic date range') from None
            if not math.isfinite(stamp):
                raise ValueError('Choose a valid traffic date range')
            values[key] = stamp
    if 'start_ts' in values and 'end_ts' in values and values['start_ts'] >= values['end_ts']:
        raise ValueError('Traffic range end must follow its start')
    for key in ('source', 'topic', 'area', 'traffic_type', 'operator_state', 'fema_region', 'operator_grid', 'message_type', 'status'):
        value = str(raw.get(key) or '').strip()
        if len(value) > 512:
            raise ValueError('Traffic filter values must be 512 characters or fewer')
        if value:
            values[key] = value.upper() if key in ('area', 'operator_state', 'fema_region', 'operator_grid') else value
    for key in ('sources', 'topics', 'operator_states', 'message_statuses'):
        if key in raw:
            selected = raw[key]
            if not isinstance(selected, (tuple, list, set, frozenset)):
                raise ValueError('Choose a list of sources or topics')
            if len(selected) > 500 or any(not isinstance(item, str) or not item.strip() or len(item.strip()) > 512 for item in selected):
                raise ValueError('Choose at most 500 valid sources or topics')
            values[key] = tuple(sorted({item.strip().upper() if key == 'operator_states' else item.strip() for item in selected}))
    if values.get('status'):
        values['status'] = message_status_label(values['status'])
    if 'message_statuses' in values:
        values['message_statuses'] = message_status_choices(values['message_statuses'])
    if 'operator_states' in values and values.get('operator_state'):
        raise ValueError('Choose either operator states or the legacy operator state')
    if 'message_statuses' in values and values.get('status'):
        raise ValueError('Choose either message statuses or the legacy status')
    from freqinout.core.regional_intelligence import FEMA_REGIONS
    if values.get('fema_region') and values['fema_region'] not in FEMA_REGIONS:
        raise ValueError('Choose a valid operator FEMA region')
    if values.get('traffic_type') and values['traffic_type'] not in ('Normal', 'Exercise', 'Test', 'Needs review'):
        raise ValueError('Choose a valid traffic type')
    report_mode = raw.get('report_mode', False)
    if type(report_mode) is not bool:
        raise ValueError('Report mode must be a boolean')
    if report_mode:
        from freqinout.core.impact_report_categories import CATEGORIES
        from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
        values['report_mode'] = True
        include = raw.get('include_exercises', False)
        if type(include) is not bool: raise ValueError('Include exercises must be a boolean')
        values['include_exercises'] = include
        for key, valid in (('report_categories', CATEGORIES), ('reported_states', STATE_TO_FEMA_REGION)):
            if key in raw:
                selected = raw[key]
                if not isinstance(selected, (tuple, list, set, frozenset)) or any(not isinstance(v, str) for v in selected):
                    raise ValueError('Choose a list of valid report categories or states')
                selected = tuple(sorted({v.strip().upper() if key == 'reported_states' else v.strip() for v in selected}))
                if any(v not in valid for v in selected): raise ValueError('Choose a valid report category or state')
                values[key] = selected
        for key, allowed in (('report_priority', ('all', 'priority', 'routine')), ('report_status', ('all', 'red', 'yellow', 'green'))):
            value = str(raw.get(key) or 'all').strip().lower()
            if value not in allowed: raise ValueError('Choose a valid report priority or status')
            values[key] = value
        region = str(raw.get('reported_region') or '').strip().upper()
        if region and region not in FEMA_REGIONS: raise ValueError('Choose a valid reported region')
        if region: values['reported_region'] = region
        for key, valid in (('reported_regions', FEMA_REGIONS),
                           ('report_statuses', ('red', 'yellow', 'green'))):
            if key not in raw:
                continue
            selected = raw[key]
            if not isinstance(selected, (tuple, list, set, frozenset)) or any(not isinstance(v, str) for v in selected):
                raise ValueError('Choose a list of valid reported regions or conditions')
            selected = tuple(sorted({v.strip().upper() if key == 'reported_regions' else v.strip().lower() for v in selected}))
            if any(v not in valid for v in selected):
                raise ValueError('Choose a valid reported region or condition')
            values[key] = selected
        if 'reported_regions' in values and region:
            raise ValueError('Choose either reported regions or the legacy reported region')
        if 'report_statuses' in values and values['report_status'] != 'all':
            raise ValueError('Choose either conditions or the legacy condition')
    return values


def _roster(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(operator_checkins)')}
    roster = {}
    if 'callsign' in columns:
        names = ('callsign', 'group1', 'group2', 'group3', 'groups_json', 'group_role', 'state', 'grid', 'trusted')
        fields = ','.join(name if name in columns else "'' AS " + name for name in names)
        rows = conn.execute('SELECT ' + fields + ' FROM operator_checkins LIMIT 50001').fetchall()
        if len(rows) > 50000:
            raise ValueError('Operator roster exceeds traffic lookup limit')
        for row in rows:
            record = dict(zip(names, row))
            call = canonical_callsign(record['callsign'])
            if call:
                roster.setdefault(call, []).append((_row_groups(record), str(record['group_role'] or '').strip(),
                    str(record['state'] or '').strip().upper(), str(record['grid'] or '').strip().upper(),
                    record['trusted'] in (1, '1')))
    return roster, 'trusted' in columns


def _roster_match(record, filters, *, require_trusted=False):
    from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION
    group, role = filters['operator_group'], filters['role'].casefold()
    state, region, grid = (filters.get(key, '') for key in ('operator_state', 'fema_region', 'operator_grid'))
    states = filters.get('operator_states')
    return ((not require_trusted or record[4]) and (not group or group in record[0])
            and (not role or role in record[1].casefold()) and (not state or record[2] == state)
            and (states is None or record[2] in states)
            and (not region or STATE_TO_FEMA_REGION.get(record[2]) == region)
            and (not grid or record[3].startswith(grid)))


def trusted_sender_matches(conn, from_call, filters=None):
    """Check trust and geography, with group/role required in Match all mode.

    This checks trust regardless of the trusted_only flag; callers decide whether
    the report scope requires it. Match any needs the full scope predicate to
    validate which identity alternative matched. The supplied sender must be
    received metadata.
    """
    normalized = normalize_filters(filters)
    roster, _ = _roster(conn)
    trust_filters = normalized if normalized['match'] == 'all' else {**normalized, 'operator_group': '', 'role': ''}
    return any(_roster_match(record, trust_filters, require_trusted=True)
               for record in roster.get(canonical_callsign(from_call), ()))


def install_scope(conn, filters, *, priority_policy=5, include_catalog=True):
    """Resolve roster predicates once; return bound SQL predicates before LIMIT.

    Current roster geography describes the operator, not the event. Match any
    joins identity alternatives only; dates and structured scope always narrow it.
    This function never writes the retained database.
    """
    if priority_policy not in (2, 3, 4, 5, 6, 7):
        raise ValueError('Unsupported report priority policy')
    from freqinout.core.regional_intelligence import STATE_TO_FEMA_REGION, FEMA_REGIONS
    roster, trust_available = _roster(conn)
    group, role = filters['operator_group'], filters['role'].casefold()
    state, region = filters.get('operator_state', ''), filters.get('fema_region', '')
    grid = filters.get('operator_grid', '')
    states = filters.get('operator_states')

    def geographic_match(record):
        stored = record[2]
        return (not state or stored == state) and (states is None or stored in states) and (not region or STATE_TO_FEMA_REGION.get(stored) == region) and (not grid or record[3].startswith(grid))

    def membership(values, expression):
        values = tuple(sorted(set(values)))
        if not values:
            return '0', ()
        # Keep all values rather than silently truncating a scope. Supported
        # SQLite builds expose their bound-variable limit; reserve other keys.
        limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) if hasattr(conn, 'getlimit') else 999
        if len(values) > max(1, (limit - 32) // 3):
            raise ValueError('Traffic identity scope is too broad; refine filters')
        return expression + ' IN (' + ','.join('?' for _ in values) + ')', values

    visible = 'deleted=0 AND archived=0 AND inbox_visible=1'
    raw_groups = conn.execute('SELECT DISTINCT group_name FROM message_projection WHERE ' + visible).fetchall()
    normalized_groups = {}
    for row in raw_groups:
        normalized = normalize_group_name(row[0])
        if not normalized:
            normalized_groups.setdefault('UNASSIGNED', []).append(row[0])
        if normalized:
            normalized_groups.setdefault(normalized, []).append(row[0])
    conditions, args, constraints, bound = [], [], [], []
    if filters['from_call']:
        conditions.append("UPPER(TRIM(COALESCE(p.from_call,''))) = ?")
        args.append(filters['from_call'])
    if filters['message_group'] == 'UNASSIGNED':
        conditions.append("TRIM(COALESCE(p.group_name,''))=''")
    elif filters['message_group']:
        clause, params = membership(normalized_groups.get(filters['message_group'], ()), 'p.group_name')
        conditions.append(clause); args.extend(params)
    if group or role or state or states is not None or region or grid or filters.get('trusted_only', False):
        # Portable calls continue to share roster metadata, while From itself
        # remains exact. Resolve the actual stored sender spellings once.
        senders = conn.execute("SELECT DISTINCT UPPER(TRIM(COALESCE(from_call,''))) FROM message_projection WHERE " + visible).fetchall()
        operator_senders, geographic_senders, trusted_senders = [], [], []
        trust_filters = {**filters, 'operator_group': '', 'role': ''}
        for (sender,) in senders:
            records = roster.get(canonical_callsign(sender), ())
            if any(geographic_match(record) for record in records):
                geographic_senders.append(sender)
            if any(_roster_match(record, filters, require_trusted=filters.get('trusted_only', False)) for record in records):
                operator_senders.append(sender)
            if any(_roster_match(record, trust_filters, require_trusted=True) for record in records):
                trusted_senders.append(sender)
        expression = "UPPER(TRIM(COALESCE(p.from_call,'')))"
        if group or role:
            clause, params = membership(operator_senders, expression)
            conditions.append(clause); args.extend(params)
        if state or states is not None or region or grid:
            clause, params = membership(geographic_senders, expression)
            constraints.append(clause); bound.extend(params)
        if filters.get('trusted_only', False):
            clause, params = membership(trusted_senders, expression)
            constraints.append(clause); bound.extend(params)
    clause = (' AND (' + (' OR ' if filters['match'] == 'any' else ' AND ').join(conditions) + ')') if conditions else ''
    if constraints:
        clause += ' AND ' + ' AND '.join(constraints)
    if not include_catalog:
        # Report regeneration needs source aliases, not the global UI catalog.
        # Keep per-query roster/trust predicates live; never cache those.
        sources = tuple(row[0] for row in conn.execute('SELECT DISTINCT source_family FROM message_projection WHERE ' + visible + ' ORDER BY source_family') if row[0])
        return clause, tuple(args + bound), {'sources': sources}, len(normalized_groups) > 1000
    choices = {
        'message_groups': tuple(sorted(normalized_groups)[:1000]),
        'operator_groups': tuple(sorted({g for records in roster.values() for groups, _, _, _, _ in records for g in groups})),
        'roles': tuple(sorted({r for records in roster.values() for _, r, _, _, _ in records if r})),
        'operator_states': tuple(sorted({s for records in roster.values() for _, _, s, _, _ in records if s})),
        'operator_grids': tuple(sorted({g for records in roster.values() for _, _, _, g, _ in records if g})),
        'trust_available': trust_available,
        'fema_regions': tuple(FEMA_REGIONS),
        'areas': tuple(sorted(STATE_TO_FEMA_REGION)) + ('__UNREPORTED__',),
        'traffic_types': ('Normal', 'Exercise', 'Test', 'Needs review'),
    }
    projection_columns = {row[1] for row in conn.execute('PRAGMA table_info(message_projection)')}
    choices['from_calls'] = tuple(row[0] for row in conn.execute("SELECT DISTINCT UPPER(TRIM(COALESCE(from_call,''))) FROM message_projection WHERE " + visible + " AND TRIM(COALESCE(from_call,''))<>'' ORDER BY 1")) if 'from_call' in projection_columns else ()
    choices['sources'] = tuple(row[0] for row in conn.execute('SELECT DISTINCT source_family FROM message_projection WHERE ' + visible + ' ORDER BY source_family') if row[0]) if 'source_family' in projection_columns else ()
    choices['source_labels'] = {}
    if 'local_report' in choices['sources'] and 'primary_source_id' in projection_columns:
        other_local = conn.execute("SELECT 1 FROM message_projection WHERE " + visible + " AND source_family='local_report' AND COALESCE(primary_source_id,'')!='local_ncs:reports' LIMIT 1").fetchone()
        if not other_local:
            choices['source_labels']['local_report'] = 'Local NCS'
    from freqinout.core.impact_report_categories import CATEGORIES
    from freqinout.core.message_summary import normalize_message_source_family
    choices['reporting_sources'] = tuple(sorted({normalize_message_source_family(value) for value in choices['sources']}))
    choices['report_categories'] = CATEGORIES
    for key, column in (('message_types', 'message_type'), ('statuses', 'status')):
        choices[key] = tuple(row[0] for row in conn.execute('SELECT DISTINCT '+column+' FROM message_projection WHERE '+visible+' ORDER BY '+column) if row[0]) if column in projection_columns else ()
        if key == 'statuses':
            choices[key] = message_status_choices(choices[key])
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_intelligence_item_topics'").fetchone():
        from freqinout.core.intelligence_content_scope import text_source_scope
        choices['topics'] = tuple(row[0] for row in conn.execute('SELECT DISTINCT t.topic FROM message_intelligence_item_topics t JOIN message_intelligence_items i ON i.item_id=t.item_id JOIN message_projection p ON p.message_id=i.parent_id WHERE p.deleted=0 AND p.archived=0 AND p.inbox_visible=1 AND ' + text_source_scope(conn) + ' ORDER BY t.topic'))
    else:
        choices['topics'] = ()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_intelligence_items'").fetchone():
        grids = {str(row[0]).strip().upper() for row in conn.execute("SELECT DISTINCT json_extract(data_json,'$.grid') FROM message_intelligence_items WHERE COALESCE(json_extract(data_json,'$.state'),'')='' AND COALESCE(json_extract(data_json,'$.grid'),'')<>''") if row[0]}
        choices['areas'] = tuple(sorted(set(choices['areas']) | grids))
    return clause, tuple(args + bound), choices, len(normalized_groups) > 1000
