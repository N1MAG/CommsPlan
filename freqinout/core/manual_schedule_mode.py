"""Pure presentation of successfully published schedule inputs, never authority."""
from collections.abc import Mapping


def classify_schedule_mode(lane):
    lane = lane if isinstance(lane, Mapping) else {}
    def result(state, label, detail):
        return dict(state=state, label=label, detail=detail)
    error = lane.get('schedule_source_error')
    if error or lane.get('schedule_evaluation_failed'):
        return result('unavailable', 'Schedule unavailable', str(error or 'Schedule evaluation failed. Automatic tuning is held.'))
    if lane.get('schedule_projection_pending'):
        return result('checking', 'Checking schedule', 'Waiting for current schedule inputs; automatic tuning remains guarded.')
    review = lane.get('schedule_review', {})
    choices = lane.get('source_choices', {})
    if not isinstance(review, Mapping) or not isinstance(choices, Mapping):
        return result('review_required', 'Schedule needs review', 'Schedule configuration evidence is invalid.')
    if review.get('model_scheduling_enabled') is False:
        return result('off', 'Scheduling off', 'The assigned Operating Model disables automatic scheduling. Manual operation remains available.')
    if review.get('operator_paused'):
        return result('off', 'Scheduling paused', 'The operator paused this radio. Use its existing Hold/Resume controls when ready.')
    if choices.get('routine_schedule_enabled') is False and choices.get('sop_tuning_enabled') is False:
        return result('off', 'Schedule sources off', 'Daily/net and SOP tuning are both off for this radio. Safety monitoring remains active.')
    current = lane.get('current_entry')
    if current is not None and not isinstance(current, Mapping):
        return result('review_required', 'Schedule needs review', 'The current occurrence is invalid.')
    sop_active = bool(isinstance(current, Mapping) and current and str(lane.get('current_source') or current.get('source') or '').upper() == 'SOP')
    counts = lane.get('row_counts') or {}
    if lane.get('plan_scheduling_disabled') and not sop_active:
        if current or (isinstance(counts, Mapping) and type(counts.get('sop')) is int and counts['sop'] == 0):
            future_sop = isinstance(counts, Mapping) and bool(counts.get('sop'))
            return result('off', 'Daily/net plan off' if future_sop else 'Scheduling off',
                          'The assigned routine plan is disabled. SOP tuning retains its independent permission and occurrence checks.')
    if current:
        return result('scheduled', 'Scheduled', 'A schedule occurrence is active; existing permission and safety checks still own every command.')
    if lane.get('schedule_inputs_known'):
        configured = lane.get('configured_row_counts')
        counts = lane.get('row_counts')
        def complete(values):
            return isinstance(values, Mapping) and all(type(values.get(key)) is int and values[key] >= 0 for key in ('hf', 'net', 'sop'))
        if not complete(configured) or not complete(counts):
            return result('review_required', 'Schedule needs review', 'Complete source coverage is unavailable.')
        if any(counts[key] > configured[key] for key in ('hf', 'net', 'sop')):
            return result('review_required', 'Schedule needs review', 'Source coverage is inconsistent.')
        if not any(configured.values()) and not any(counts.values()) and lane.get('has_assigned_plan') is False and review.get('model_scheduling_enabled') is True:
            # Missing assignment alone is expected for manual users. Other
            # validation/read failures still need their own explanation.
            issues = review.get('structured_issues') or ()
            blocking = any(item.get('severity', 'error') != 'info' and item.get('code') != 'assignment.missing'
                           for item in issues if isinstance(item, Mapping))
            if review.get('issues') and not issues:
                blocking = True
            if not blocking:
                return result('unconfigured', 'Manual · no schedule', 'No HF, net or SOP tuning entries are configured for this radio. Its current frequency is retained.')
        if any(counts.get(key, 0) for key in ('hf', 'net', 'sop')) and review.get('valid'):
            return result('gap', 'Schedule gap', 'No occurrence is active now. Keep the current frequency until the next explicit scheduled change.')
    return result('review_required', 'Schedule needs review', str(review.get('label') or 'Current schedule inputs could not establish a manual state or a valid gap.'))
