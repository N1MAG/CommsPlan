"""Read-only item expansion for a pre-scoped Station Traffic Summary population.

Counts in the returned diagnostics describe item selection, not canonical
traffic or independent reporters. No source database is opened or written here.
"""
from __future__ import annotations

from dataclasses import replace

from freqinout.core.message_intelligence_items import TrafficContext, classify_traffic_context, intelligence_eligible
from freqinout.core.message_intelligence_item_store import query_intelligence_items
from freqinout.core.traffic_summary import Exclusion, SummaryCancelled


def _check_cancel(cancelled):
    if cancelled and cancelled():
        raise SummaryCancelled('Report item selection cancelled')


def _reason(context):
    if context.conflicted:
        return 'conflicting_context'
    return context.kind if context.kind in ('exercise', 'test') else 'outside_exercise_mode'


def expand_summary_entries(conn, entries, *, exercise_mode=False, include_excluded=False, cancelled=None):
    """Expand indexed parents after canonical scope/lineage filtering.

    The supplied connection owns the read snapshot. Exclusions here are item
    eligibility decisions, separate from the canonical population exclusions.
    An unindexed parent's retained text is classified without splitting it.
    """
    result, exclusions = [], []
    diagnostics = {'indexed_parents': 0, 'legacy_parents': 0, 'total_items': 0, 'excluded_items': 0}
    _check_cancel(cancelled)
    indexed = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_intelligence_parents'").fetchone())
    for parent in entries:
        _check_cancel(cancelled)
        row = conn.execute('SELECT is_bulletin,source_text FROM message_intelligence_parents WHERE parent_id=?',
                           (parent.message_id,)).fetchone() if indexed else None
        from freqinout.core.intelligence_receipts import contains_rrsr
        if contains_rrsr(parent.body_text, parent.excerpt, row[1] if row else ''):
            exclusions.append(Exclusion(parent.message_id, 'protocol_receipt'))
            continue
        if row is None:
            diagnostics['legacy_parents'] += 1
            context = classify_traffic_context(parent.body_text or parent.excerpt)
            if include_excluded or intelligence_eligible(context, exercise_mode=exercise_mode):
                result.append(replace(parent, parent_message_id=parent.message_id,
                                      traffic_context=context.kind, context_conflicted=context.conflicted))
            else:
                exclusions.append(Exclusion(parent.message_id, 'legacy_' + _reason(context)))
            continue
        diagnostics['indexed_parents'] += 1
        items = query_intelligence_items(conn, parent_id=parent.message_id,
                                         include_excluded=True, include_archived=True)
        expected = conn.execute('SELECT COUNT(*) FROM message_intelligence_items WHERE parent_id=?',
                                (parent.message_id,)).fetchone()[0]
        # The query deliberately hides deleted/invisible canonical parents.
        visible = conn.execute('SELECT deleted,inbox_visible FROM message_projection WHERE message_id=?',
                               (parent.message_id,)).fetchone()
        if visible is None or visible[0] or not visible[1]:
            continue
        if len(items) != expected or not items:
            raise ValueError('Indexed parent item population is incomplete')
        for item in items:
            _check_cancel(cancelled)
            diagnostics['total_items'] += 1
            context = TrafficContext(**item['context'])
            item_id = item['item_id']
            if not include_excluded and (not item['body_complete'] or not intelligence_eligible(context, exercise_mode=exercise_mode)):
                diagnostics['excluded_items'] += 1
                exclusions.append(Exclusion('item:' + item_id, 'incomplete_source' if not item['body_complete'] else _reason(context)))
                continue
            split = bool(row[0])
            state = item['state'] if split else item['state'] or parent.reported_state
            grid = item['grid'] if split else item['grid'] or parent.grid
            topics = tuple(item['topics']) if split else tuple(dict.fromkeys((*parent.topics, *item['topics'])))
            text = item['text']
            kwargs = dict(message_id='item:' + item_id, parent_message_id=parent.message_id,
                          item_id=item_id, traffic_context=context.kind,
                          context_conflicted=context.conflicted, source_start=item['start'],
                          source_end=item['end'], body_text=text, excerpt=text,
                          body_complete=bool(item['body_complete']), topics=topics,
                          reported_state=state, grid=grid,
                          source_refs=tuple(parent.source_refs) + ('item:' + item_id,))
            if split:
                kwargs.update(severity='unknown', sector_status=(), event_ts=0,
                              event_places=(state,) if state else (), report_scope='')
            result.append(replace(parent, **kwargs))
    return tuple(result), tuple(exclusions), diagnostics
