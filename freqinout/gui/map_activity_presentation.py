"""Human-readable activity presentation from the displayed value snapshot only."""
from __future__ import annotations

import datetime as dt
import html


def activity_detail_html(snapshot):
    parts=["<div class='fio-detail-section'><div class='fio-detail-heading'>Recorded activity in this map scope</div>"]
    events=snapshot.get('events') or []
    as_of=float(snapshot.get('as_of') or 0)
    if not events:
        parts.append('<p>No qualifying recorded activity in this displayed scope.</p>')
    for event in events[:8]:
        stamp=float(event.get('stamp') or 0)
        utc=dt.datetime.fromtimestamp(stamp,dt.timezone.utc).strftime('%d %b %Y %H:%M:%S UTC')
        age=max(0,as_of-stamp)
        age_text=f'{age/3600:.1f} hours' if age>=3600 else f'{int(age//60)} minutes'
        description=[event.get('event_label') or 'Unknown event',event.get('app_label') or 'Unknown mode/app',utc+' · '+age_text+' before snapshot']
        band=str(event.get('band') or '')
        try:frequency=float(event.get('freq') or 0)
        except (TypeError,ValueError):frequency=0
        if band or frequency:description.append(' · '.join(v for v in (band,f'{frequency/1_000_000:.3f} MHz' if frequency else '') if v))
        description.append('Source: '+str(event.get('source_label') or 'Not recorded'))
        description.append('Configured radio association: '+str(event.get('radio_label') or 'Not recorded'))
        if event.get('grid'):description.append('Reported grid: '+str(event['grid']))
        parts.append('<p>'+'<br>'.join(html.escape(str(line)) for line in description)+'</p>')
    if snapshot.get('position_basis'):
        parts.append('<p>Map location: '+html.escape(str(snapshot['position_basis']))+'</p>')
    if int(snapshot.get('event_groups') or 0)>len(events):
        parts.append('<p>Showing the latest eight matching activity records.</p>')
    parts.append('<p>Recorded history and configured source associations do not establish a current radio path or station availability.</p></div>')
    return ''.join(parts)


def activity_summary_text(summary):
    if not summary.get('enabled'):
        return 'Activity choices apply in the Stations view.'
    parts=[f"{summary.get('matching',0)} stations with matching activity; {summary.get('unlocated',0)} without a usable location."]
    names=summary.get('unlocated_calls') or []
    if names:
        parts.append('Unlocated: '+', '.join(names)+(f"; and {int(summary['unlocated'])-len(names)} more" if int(summary['unlocated'])>len(names) else '')+'.')
    if summary.get('country'):
        parts.append('Activity counts precede country clipping; unlocated records cannot be placed in a country.')
    if summary.get('pending'):parts.append('Beacon history is still filling in; coverage is incomplete.')
    if summary.get('capped'):parts.append('Activity limit reached. Refine the time window or filters.')
    if summary.get('unavailable'):parts.append('Some activity sources have no compatible history yet.')
    return '\n'.join(parts)
