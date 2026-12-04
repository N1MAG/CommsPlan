"""Opt-in RF presentation policy 1; frozen source/narrative policy is unchanged.

Retains all substantive canonical lines, finding IDs and source-detail parts.
Only enumerated transport inventories and generic boilerplate are condensed.
"""
from dataclasses import replace
import re

from freqinout.core.traffic_airtime import estimate_airtime_seconds
from freqinout.core.traffic_report_privacy import public_report_text

RF_STYLES = ('standard', 'concise', 'concise-v2')


def validate_rf_style(snapshot, style):
    if style not in RF_STYLES:
        raise ValueError('Choose Standard or Concise RF style')
    if style != 'standard' and snapshot.schema_version not in (5, 6, 7):
        raise ValueError('Concise RF style requires a current narrative snapshot; upgrade or generate a new report')


def concise_brief(snapshot, canonical, *, target_minutes=1.5, excluded_ids=()):
    """Called on a worker after normal canonical rendering and validation."""
    validate_rf_style(snapshot, 'concise')
    from freqinout.core.traffic_summary_narrative_v1 import _population
    from freqinout.core.traffic_summary_brief_v4 import _safe
    if snapshot.schema_version == 6 or (snapshot.schema_version == 7 and snapshot.analyst_context.get('product') == 'incident'):
        frames = snapshot.incident_context['frames']
    else:
        _, frames = _population(snapshot, excluded_ids)
    entries = {entry.message_id: entry for entry in snapshot.entries}
    senders = {}
    for frame in frames:
        if not frame['entry_ids']:
            continue
        names = tuple(dict.fromkeys(re.sub(r'\s+', ' ', _safe(entries[key].from_call or entries[key].source_family or 'unreported'))
                                    for key in frame['entry_ids']))
        senders[frame['finding_id']] = ', '.join(names)
    skip = {
        'PRODUCT SCOPE — public-handling analyst material; selected sources only.',
        'COVERAGE / LIMITATION — Stored times do not prove RF acquisition; analyst entries use creation time.',
        'COVERAGE / LIMITATION — Selected eligible items/parents only; needs and broader current conditions remain unconfirmed.',
    }
    lines = []; counts = False
    for line in canonical.text.splitlines():
        if line == '[COMPUTED COUNTS]':
            counts = True; continue
        if line == '[/COMPUTED COUNTS]':
            counts = False; continue
        if counts and line.startswith('Original source detail: '):
            names = line.partition('. ')[0].removeprefix('Original source detail: ')
            lines.append(f'SOURCE DETAIL — {names}; original wording and unresolved details remain unverified.')
        if counts or line in skip or line.startswith('EXTENDED — exceeds target:'):
            continue
        if line == 'Received claims; unverified.':
            lines.append('Received claims; unverified. Selected traffic only; stored times are not confirmed receipt.')
            continue
        match = re.fullmatch(r'([^:\n]+): (.+) \[(F\d+)\]', line)
        if match and match[3] in senders:
            line = f'{match[1]}: {match[2]} (source: {senders[match[3]]}) [{match[3]}]'
        lines.append(line)
    text = public_report_text('\n'.join(lines) + '\n')
    if estimate_airtime_seconds(text) > target_minutes * 60:
        # Retain every material development; the normal scope-refinement gate applies.
        marker = next(n for n, line in enumerate(lines) if line.startswith('COMMSPLAN-TRAFFIC-SUMMARY:'))
        lines.insert(marker + 1, 'EXTENDED — exceeds target: substantive developments retained; narrow topic or period.')
        text = public_report_text('\n'.join(lines) + '\n')
    if sum(len(part.encode('utf-8')) for part in (text,*canonical.continuations)) > 4*1024*1024:
        from freqinout.core.traffic_summary import SummaryLimitError
        raise SummaryLimitError('Concise report and source detail exceed 4 MiB; narrow scope')
    return replace(canonical, text=text, airtime_seconds=estimate_airtime_seconds(text))
