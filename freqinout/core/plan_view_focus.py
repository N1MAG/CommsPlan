"""Pure display classification/time bounds; never scheduler or source authority."""
from __future__ import annotations
import datetime as dt

UTC = dt.timezone.utc
_DAYS = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')


def activity_categories(source, *, sop_id=None):
    source = str(source or '').strip().upper()
    categories = set()
    if source in {'NET', 'NET_RESOURCE', 'LOCAL'}:
        categories.add('nets')
    if source == 'SOP':
        categories.add('sop')
    # LocalNetSchedule.sop_id is an existing explicit SOP relationship.
    # A conflict policy, title or coincident frequency is not such a link.
    try:
        linked = source == 'LOCAL' and type(sop_id) is not bool and int(sop_id or 0) > 0
    except (ValueError, TypeError, OverflowError):
        linked = False
    if linked:
        categories.add('sop')
    return frozenset(categories)


def matches_categories(categories, *, nets=False, sop=False):
    return bool(not (nets or sop) or (nets and 'nets' in categories) or (sop and 'sop' in categories))


def _utc(value):
    try:
        value = dt.datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value
        if not isinstance(value, dt.datetime) or value.utcoffset() is None:
            return None
        return value.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def utc_window(start, end):
    start, end = _utc(start), _utc(end)
    return (start, end) if start is not None and end is not None and start < end else None


def window_contains(start, end, now):
    bounds, now = utc_window(start, end), _utc(now)
    return bool(bounds and now is not None and bounds[0] <= now < bounds[1])


def segment_window(segment, week_start):
    try:
        day = _DAYS.index(str(segment.day_utc).title())
        begin, end = segment.start_minute, segment.end_minute
        if type(begin) is not int or type(end) is not int or not (0 <= begin < 1440 and 0 <= end <= 1440):
            return None
        date = week_start + dt.timedelta(days=day)
        start = dt.datetime.combine(date, dt.time.min, UTC) + dt.timedelta(minutes=begin)
        finish = dt.datetime.combine(date, dt.time.min, UTC) + dt.timedelta(minutes=end)
        if finish <= start:
            finish += dt.timedelta(days=1)
        return start, finish
    except (AttributeError, ValueError, TypeError, OverflowError):
        return None


def cell_segments(cell):
    """Return the real display owners, not matching words in their captions."""
    if isinstance(cell, dict):
        return ()
    primary = getattr(cell, 'segment', None)
    if primary is not None:
        return (primary,)
    entries = getattr(cell, 'entries', None)
    if entries is not None:
        return tuple(entries)
    return tuple(s for name in ('hf_segments','net_segments','sop_segments') for s in getattr(cell, name, ()))


def cell_categories(cell):
    if isinstance(cell, dict):
        return activity_categories(cell.get('source'))
    return frozenset(kind for segment in cell_segments(cell) for kind in activity_categories(getattr(segment,'source',None)))


def cell_windows(cell, week_start):
    if isinstance(cell, dict):
        # Radio Windows carry pattern refs; their exact dated recurrence is
        # not established by the rendered row, so do not invent a Now marker.
        return ()
    out = []
    for segment in cell_segments(cell):
        bounds = segment_window(segment, week_start)
        if bounds is None:
            # Operational entries are already projected to this concrete week.
            try:
                day = _DAYS.index(str(segment.day_utc).title())
                start = dt.datetime.combine(week_start + dt.timedelta(days=day), dt.time.fromisoformat(segment.start_utc), UTC)
                end_time = dt.time.fromisoformat(segment.end_utc) if segment.end_utc != '24:00' else dt.time.min
                end = dt.datetime.combine(start.date(), end_time, UTC)
                if end <= start: end += dt.timedelta(days=1)
                bounds = start, end
            except (AttributeError, TypeError, ValueError):
                continue
        # A grid cell only represents its own hour; clip longer entries.
        cell_bounds = utc_window(getattr(cell,'start_utc',None),getattr(cell,'end_utc',None))
        if cell_bounds:
            bounds = max(bounds[0],cell_bounds[0]),min(bounds[1],cell_bounds[1])
        if bounds[0] < bounds[1]:out.append(bounds)
    return tuple(out)


def categorized_cell_windows(cell, week_start):
    """Keep each exact interval attached to its real owner for mixed grids."""
    from types import SimpleNamespace
    return tuple((bounds, activity_categories(getattr(segment,'source',None)))
                 for segment in cell_segments(cell)
                 for bounds in cell_windows(SimpleNamespace(segment=segment,
                     start_utc=getattr(cell,'start_utc',None),end_utc=getattr(cell,'end_utc',None)),week_start))


def entry_display_label(entry, *, show_band=True):
    label = str(getattr(entry,'display_label',None) or getattr(entry,'label','') or getattr(entry,'source',''))
    detail = str(getattr(entry,'band','') if show_band else getattr(entry,'frequency',''))
    return ' '.join(part for part in (label, detail if detail not in label else '') if part)


def focus_key(cell):
    """Keys identify a published display cell, never an editable source owner."""
    if isinstance(cell, dict):
        return ('ref',str(cell.get('source')),str(cell.get('source_key')),str(cell.get('day_utc')),
                str(cell.get('start_utc')),str(cell.get('end_utc')),str(cell.get('target_device_profile_id')),str(cell.get('radio_id')))
    segment = getattr(cell,'segment',None)
    if segment is not None:
        return ('effective',segment.source,segment.row_signature,segment.day_utc,segment.start_minute,segment.end_minute,
                segment.band,segment.frequency,segment.group_name,segment.net_name,segment.profile_name)
    return ('grid',getattr(cell,'lane_key',''),getattr(cell,'day_utc',''),getattr(cell,'hour_utc',-1))


def _merged_windows(windows):
    merged=[]
    for start,end in sorted(set(windows)):
        if merged and start <= merged[-1][1]:
            merged[-1]=(merged[-1][0],max(end,merged[-1][1]))
        else:merged.append((start,end))
    return tuple(merged)


def prepare_focus_descriptor(cell, week_start):
    """Worker-prepared per-filter intervals/text; a clock checks merged bounds."""
    windows=categorized_cell_windows(cell,week_start)
    entries=cell_segments(cell)
    choices={}
    for nets,sop in ((False,False),(True,False),(False,True),(True,True)):
        matching=[entry for entry in entries if matches_categories(activity_categories(getattr(entry,'source',None)),nets=nets,sop=sop)]
        labels=[]
        for show_band in (True,False):
            names=tuple(dict.fromkeys(entry_display_label(entry,show_band=show_band) for entry in matching))
            text=' / '.join(names[:3])
            if len(names)>3:text+=f' / +{len(names)-3} more'
            labels.append(text)
        choices[(nets,sop)]=(_merged_windows(bounds for bounds,categories in windows
                                            if matches_categories(categories,nets=nets,sop=sop)),tuple(labels))
    return cell_categories(cell),choices


def prepare_focus_descriptors(projection, window_cells, week_start):
    cells=tuple(window_cells)+tuple(getattr(projection,'cells',()))
    if isinstance(projection,dict):cells=tuple(projection.get('refs',()))
    return {focus_key(cell):prepare_focus_descriptor(cell,week_start) for cell in cells}
