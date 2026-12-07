# Frozen schema-4 reporting rules. Add a new version; retain accepted draft validation.
"""Version 4 source-linked brief rendering from frozen selection evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import datetime as dt
import json
import re

from freqinout.core.traffic_airtime import estimate_airtime_seconds, estimate_airtime_counts
from freqinout.core.traffic_report_privacy import public_report_text, public_report_value
from freqinout.core.traffic_summary_selection_v1 import (
    build_fact_ledger, fact_ledger_from_dict, filter_fact_ledger, selection_accounting,
)


@dataclass(frozen=True)
class BriefResult:
    text: str
    continuations: tuple[str, ...]
    accounting: dict
    airtime_seconds: float


def _safe(value):
    return public_report_text(value).replace('\\', '\\\\').replace('\r', r'\r').replace('\n', r'\n')


def _source_lines(value, prefix='  | '):
    # Every source-controlled line has a fixed prefix, including blank lines.
    return [prefix + line for line in re.split(r'\r\n|\r|\n|\u2028|\u2029', public_report_text(value))]


def _stamp(timestamp):
    return dt.datetime.fromtimestamp(float(timestamp), dt.timezone.utc).strftime('%d %b %Y %H%M%SZ').upper()


def _ledger(snapshot, excluded_ids):
    data = getattr(snapshot, 'fact_ledger', None)
    if data:
        original = fact_ledger_from_dict(data)
        return original, filter_fact_ledger(original, excluded_ids)
    if getattr(snapshot, 'schema_version', 1) >= 4:
        raise ValueError('Frozen fact ledger is required for version 4 reports')
    original = build_fact_ledger(snapshot)
    return original, filter_fact_ledger(original, excluded_ids)


def _context(snapshot):
    return str(getattr(snapshot.scope, 'traffic_mode', 'normal'))


def _header(snapshot, ledger, title):
    from freqinout.core.traffic_summary import REPORT_MARKER
    report_id = str(snapshot.report_id)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', report_id):
        raise ValueError('Invalid report identity')
    mode = _context(snapshot)
    lines = []
    if mode == 'exercise':
        lines.append('EXERCISE EXERCISE EXERCISE')
    elif mode == 'all':
        lines.append('REVIEW ONLY — MIXED OR UNCERTAIN TRAFFIC')
    lines += [f'TRAFFIC SUMMARY DE {_safe(snapshot.station_callsign) or "Unknown"}', title,
              f'{_stamp(snapshot.scope.start_ts)} - {_stamp(snapshot.scope.end_ts)}']
    filters = []
    for field, label in (('groups', 'groups'), ('sources', 'sources'), ('radio_ids', 'radios'), ('states', 'states')):
        values = getattr(snapshot.scope, field, ()) or ()
        if values:
            filters.append(label + ' ' + ','.join(_safe(v) for v in values))
    if filters:
        lines.append('Scope: ' + '; '.join(filters))
    lines += [REPORT_MARKER + report_id, '[COMPUTED COUNTS]',
              f'Items {ledger.item_count}; parent messages {ledger.source_message_count}; source-critical items {len(ledger.critical_entry_ids)}.',
              f'Context {mode}; context-excluded items {len(getattr(snapshot, "context_exclusions", ()) or ())}.',
              '[/COMPUTED COUNTS]']
    return lines


def _unit_lines(unit, label, seen_fields=None):
    prefix = f'- {label} {_safe(unit.topic)}: '
    statement=unit.statement
    if unit.place and ',' not in unit.place and unit.place.casefold() not in statement.casefold():
        statement=f'{unit.place} — {statement}'
    lines = _source_lines(statement, prefix)
    if len(lines) > 1:
        lines = [lines[0]] + ['  | ' + line[len(prefix):] for line in lines[1:]]
    seen_fields = seen_fields if seen_fields is not None else set()
    source_labels = []
    for entry_id, field, value in unit.source_fields:
        key = (entry_id, field, value)
        if key not in seen_fields:
            seen_fields.add(key)
            source_labels.append(f'{_safe(field)}: {_safe(value)}')
    if source_labels:
        lines.append('  | Source labels: ' + '; '.join(source_labels) + '.')
    return lines


def _labels(original):
    return {unit.unit_id: f'F{index:03d}' for index, unit in enumerate(original.units, 1)}


def _overview_notice(missing, critical_count, parts):
    if not missing:
        return 'Mandatory coverage complete.'
    part_range = 'C1' if parts == 1 else f'C1-C{parts}'
    critical = [u for u in missing if u.priority >= 2 or not u.parsed]
    topics = ','.join(sorted({_safe(u.topic) for u in critical}))
    label = 'Overview — critical detail continues' if critical else 'Overview — detail continues'
    return f'{label}: {part_range}; {len(missing)} units, {critical_count} source-critical items' + (f'; {topics}.' if topics else '.')


def _main_text(snapshot, ledger, selected, labels, *, mode, part_count, notes, extended='', scan_limited=False):
    chosen = {u.unit_id for u in selected}
    missing = [u for u in ledger.units if u.mandatory and u.unit_id not in chosen]
    account = selection_accounting(ledger, chosen)
    critical_ids = set(ledger.critical_entry_ids)
    critical_missing = {entry_id for unit in missing for entry_id in unit.entry_ids if entry_id in critical_ids}
    title='QUICK BRIEF' if mode=='complete' else (('OVERVIEW — critical detail continues' if critical_missing or any(not u.parsed for u in missing) else 'OVERVIEW — detail continues') if missing else 'OVERVIEW')
    lines = _header(snapshot, ledger, title)
    if extended:
        lines.append('EXTENDED — exceeds target: ' + extended + '.')
    lines.append('Received claims; unverified.')
    coverage = _overview_notice(missing, len(critical_missing), part_count) if mode == 'overview' else 'Mandatory coverage complete.'
    deferred = (f'Deferred: {len(account["partial"])} partial, {len(account["deferred"])} items; '
                f'{account["deferred_known_facts"]} facts, {account["deferred_unresolved_spans"]} unresolved spans (unknown fact count).')
    counts_end = lines.index('[/COMPUTED COUNTS]')
    by_topic=sorted(account['deferred_by_topic'].items(),key=lambda pair:(-pair[1],pair[0]))
    inventory=', '.join(f'{_safe(t)} {n}' for t,n in by_topic[:2])
    if len(by_topic)>2:
        inventory+=f'; {sum(n for _,n in by_topic[2:])} in {len(by_topic)-2} other topics'
    lines[counts_end:counts_end] = [coverage, deferred]+(['Deferred items/topics: '+inventory+'.'] if inventory else [])
    start=lines.index('[COMPUTED COUNTS]'); end=lines.index('[/COMPUTED COUNTS]')+1
    counts=lines[start:end]; del lines[start:end]
    seen_fields = set()
    for unit in selected:
        lines.extend(_unit_lines(unit, labels[unit.unit_id], seen_fields))
    if notes:
        lines.append('OPERATOR NOTES')
        lines.extend(_source_lines(notes))
    lines.extend(counts)
    lines.append(f'end report de {_safe(snapshot.station_callsign) or "Unknown"}')
    return '\n'.join(lines) + '\n', account


def _continuation(snapshot, ledger, units, labels, part_name, *, extended=False):
    lines = _header(snapshot, ledger, f'CONTINUATION {part_name}')
    if extended:
        lines.append('EXTENDED — exceeds target: complete unit and required overhead.')
    lines.append('Received claims; unverified.')
    start=lines.index('[COMPUTED COUNTS]'); end=lines.index('[/COMPUTED COUNTS]')+1
    counts=lines[start:end]; del lines[start:end]
    seen_fields = set()
    for unit in units:
        lines.extend(_unit_lines(unit, labels[unit.unit_id], seen_fields))
    lines.extend(counts)
    lines.append(f'end report de {_safe(snapshot.station_callsign) or "Unknown"}')
    return '\n'.join(lines) + '\n'


def _mandatory_frames(mandatory, ledger):
    """Connected mandatory units share an atomic frame, even transitively."""
    parent = list(range(len(mandatory)))
    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index
    def union(first, second):
        a, b = find(first), find(second)
        if a != b:
            parent[b] = a
    first_by_entry = {}
    for index, unit in enumerate(mandatory):
        for entry_id in unit.entry_ids:
            if entry_id in first_by_entry:
                union(index, first_by_entry[entry_id])
            else:
                first_by_entry[entry_id] = index
    groups = {}
    for index, unit in enumerate(mandatory):
        groups.setdefault(find(index), []).append((index, unit))
    entry_order = {entry_id: index for index, entry_id in enumerate(ledger.entry_ids)}
    fact_order = {fact['fact_id']: (entry_order.get(fact['entry_id'], len(entry_order)), fact['start'])
                  for fact in ledger.facts}
    def source_key(pair):
        index, unit = pair
        fallback = (min((entry_order.get(entry, len(entry_order)) for entry in unit.entry_ids), default=len(entry_order)), 10**20)
        return (*min((fact_order.get(fact_id, fallback) for fact_id in unit.fact_ids), default=fallback), index)
    return tuple(tuple(unit for _, unit in sorted(group, key=source_key)) for group in groups.values())


def _pack_continuations(snapshot, ledger, frames, labels, budget):
    # Frames are indivisible; reserve a six-digit part index in the fit estimate.
    parts, current = [], []
    empty = _continuation(snapshot, ledger, [], labels, 'C100000')
    empty_bytes, empty_words = len(empty.encode('utf-8')), len(empty.split())
    current_bytes, current_words = empty_bytes, empty_words
    for frame in frames:
        # Ignoring source-field dedup here is conservative and keeps packing linear.
        delta = '\n'.join(line for unit in frame for line in _unit_lines(unit, labels[unit.unit_id])) + '\n'
        b, w = len(delta.encode('utf-8')), len(delta.split())
        if current and estimate_airtime_counts(current_words+w,current_bytes+b) > budget:
            parts.append(current)
            current = []
            current_bytes, current_words = empty_bytes, empty_words
        current.extend(frame)
        current_bytes += b
        current_words += w
    if current:
        parts.append(current)
    return parts


def render_brief(snapshot, target_minutes=1.5, notes='', excluded_ids=(), coverage_mode='complete'):
    if target_minutes not in (1.5, 3, 5, 10):
        raise ValueError('Choose Quick or 3, 5 or 10 minute planning guidance')
    if coverage_mode not in ('complete', 'overview'):
        raise ValueError('Choose complete or overview coverage')
    original, ledger = _ledger(snapshot, excluded_ids)
    labels = _labels(original)
    mandatory = [u for u in ledger.units if u.mandatory]
    # Raw routine/unparsed prose stays in Detailed; a preset never pads the
    # brief with low-value sentences merely because bytes remain.
    optional = [u for u in ledger.units if not u.mandatory and u.priority>0]
    frames = _mandatory_frames(mandatory, ledger)
    budget = float(target_minutes) * 60
    selected = []
    # The 128-fit-trial bound keeps dense-ledger selection bounded. All mandatory
    # units not selected for an overview remain in named continuations; optional
    # units beyond the bound remain in protected deferral counts and Detailed.
    trials = 0
    scan_limited = False
    if coverage_mode == 'complete':
        selected.extend(mandatory)
    else:
        for frame in frames:
            if trials >= 128:
                scan_limited = True
                break
            trials += 1
            proposed, _ = _main_text(snapshot, ledger, selected + list(frame), labels,
                                     mode='overview', part_count=100000, notes=notes,
                                     scan_limited=len(mandatory) + len(optional) > 128)
            if estimate_airtime_seconds(proposed) <= budget:
                selected.extend(frame)
    for unit in optional:
        if trials >= 128:
            scan_limited = True
            break
        trials += 1
        proposed, _ = _main_text(snapshot, ledger, selected + [unit], labels,
                                 mode=coverage_mode, part_count=100000, notes=notes,
                                 scan_limited=len(mandatory) + len(optional) > 128)
        if estimate_airtime_seconds(proposed) <= budget:
            selected.append(unit)
    chosen = {u.unit_id for u in selected}
    missing = [u for u in mandatory if u.unit_id not in chosen]
    missing_frames = [frame for frame in frames if frame[0].unit_id not in chosen]
    groups = _pack_continuations(snapshot, ledger, missing_frames, labels, budget)
    continuation_units = []
    continuations = []
    total_bytes = 0
    for index, units in enumerate(groups, 1):
        part = f'C{index}'
        draft = _continuation(snapshot, ledger, units, labels, part)
        if estimate_airtime_seconds(draft) > budget:
            draft = _continuation(snapshot, ledger, units, labels, part, extended=True)
        total_bytes += len(draft.encode('utf-8'))
        if total_bytes > 4 * 1024 * 1024:
            from freqinout.core.traffic_summary import SummaryLimitError
            raise SummaryLimitError('Brief and continuations exceed 4 MiB; narrow the period or filters.')
        continuations.append(draft)
        continuation_units.extend((part, u.unit_id) for u in units)
    text, accounting = _main_text(snapshot, ledger, selected, labels, mode=coverage_mode,
                                  part_count=len(groups), notes=notes, scan_limited=scan_limited)
    if estimate_airtime_seconds(text) > budget:
        empty, _ = _main_text(snapshot, ledger, [], labels, mode=coverage_mode,
                              part_count=len(groups), notes=notes, scan_limited=scan_limited)
        reason = 'required overhead' if estimate_airtime_seconds(empty) > budget else 'complete mandatory coverage'
        text, accounting = _main_text(snapshot, ledger, selected, labels, mode=coverage_mode,
                                      part_count=len(groups), notes=notes, extended=reason, scan_limited=scan_limited)
    if total_bytes + len(text.encode('utf-8')) > 4 * 1024 * 1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Brief and continuations exceed 4 MiB; narrow the period or filters.')
    accounting = {**accounting, 'selected_unit_ids': tuple(u.unit_id for u in selected),
                  'continuation_units': tuple(continuation_units), 'selection_scan_limited': scan_limited,
                  'target_seconds': budget, 'coverage_mode': coverage_mode}
    return BriefResult(text, tuple(continuations), accounting, estimate_airtime_seconds(text))


def render_detailed_v4(snapshot, notes='', excluded_ids=()):
    original, ledger = _ledger(snapshot, excluded_ids)
    labels = _labels(original)
    refs = dict(ledger.evidence_refs)
    included_ids = set(ledger.entry_ids)
    entries = {entry.message_id: entry for entry in snapshot.entries if entry.message_id in included_ids}
    lines = _header(snapshot, ledger, 'DETAILED REPORT')
    lines.append('Complete available included evidence; source claims are not independently verified.')
    lines.insert(lines.index('[/COMPUTED COUNTS]'),'Topic inventory: ' + (', '.join(f'{_safe(t)} {n}' for t, n in ledger.topic_counts) or 'none'))
    lines.append('FINDING REFERENCES')
    for unit in ledger.units:
        lines.append(f'- {labels[unit.unit_id]} {_safe(unit.topic)}: ' + ', '.join(refs[e] for e in unit.entry_ids))
    for entry_id, topic in ledger.entry_topics:
        entry = entries[entry_id]
        lines.append(f'\n{_safe(topic)} [{refs[entry_id]}]')
        data = asdict(entry)
        for field, value in data.items():
            if field == 'body_text':
                continue
            if field == 'source_refs':
                # Source paths are private; local R identifiers still retain mapping.
                value = [ref for ref in value if not re.search(r'(?:^|:)\s*(?:/|~[/\\]|[A-Za-z]:[/\\])|/[^\s/\[\]]+/|\\', ref)]
            text = json.dumps(public_report_value(value), ensure_ascii=False, sort_keys=True)
            lines.extend(_source_lines(f'{field}: {text}'))
        lines.append('  Source text:')
        lines.extend(_source_lines(entry.body_text or entry.excerpt or 'No stored narrative available.'))
        if not entry.body_complete:
            lines.append('  Stored preview; consult original for missing source content.')
    if notes:
        lines.append('OPERATOR NOTES')
        lines.extend(_source_lines(notes))
    lines.append(f'end report de {_safe(snapshot.station_callsign) or "Unknown"}')
    result = '\n'.join(lines) + '\n'
    if len(result.encode('utf-8')) > 4 * 1024 * 1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Detailed Report exceeds the 4 MiB editor limit; narrow the scope.')
    return result
