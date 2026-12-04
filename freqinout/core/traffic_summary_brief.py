"""Version dispatch keeps saved report prose and validation reproducible."""
from freqinout.core.traffic_summary_brief_v4 import BriefResult,render_detailed_v4

def _render_brief_core(snapshot,*args,rf_style='standard',**kwargs):
    from freqinout.core.impact_report_policy import enabled as impact_enabled, render as render_impact
    if impact_enabled(snapshot):
        if kwargs.get('excluded_ids'):raise ValueError('Refresh the report after changing sources.')
        return render_impact(snapshot,target_minutes=kwargs.get('target_minutes',args[0] if args else 1.5),notes=kwargs.get('notes',''),rf_style=rf_style)
    from freqinout.core.operator_report_policy import enabled, render_operator_report
    if enabled(snapshot):
        if kwargs.get('excluded_ids'):
            raise ValueError('Regenerate the selected report after source changes')
        return render_operator_report(snapshot, target_minutes=kwargs.get('target_minutes', args[0] if args else 1.5),
            notes=kwargs.get('notes',''), rf_style=rf_style)
    from freqinout.core.traffic_summary_concise import validate_rf_style
    validate_rf_style(snapshot,rf_style)
    if rf_style != 'standard':
        if rf_style == 'concise-v2':
            from freqinout.core.traffic_summary_concise_v2 import concise_brief
        else:
            from freqinout.core.traffic_summary_concise import concise_brief
        canonical=_render_brief_core(snapshot,*args,**kwargs)
        target=kwargs.get('target_minutes',args[0] if args else 1.5)
        return concise_brief(snapshot,canonical,target_minutes=target,excluded_ids=kwargs.get('excluded_ids',()))
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import render_product_brief
        return render_product_brief(snapshot,*args,**kwargs)
    if snapshot.schema_version==6:
        from freqinout.core.traffic_summary_incidents_v1 import render_incident_brief
        return render_incident_brief(snapshot,*args,**kwargs)
    if snapshot.schema_version>=5:
        from freqinout.core.traffic_summary_narrative_v1 import render_narrative_brief
        return render_narrative_brief(snapshot,*args,**kwargs)
    from freqinout.core.traffic_summary_brief_v4 import render_brief as legacy
    return legacy(snapshot,*args,**kwargs)

def _render_detailed_core(snapshot,*args,**kwargs):
    from freqinout.core.impact_report_policy import enabled as impact_enabled,render_detailed as impact_detailed
    if impact_enabled(snapshot):return impact_detailed(snapshot,notes=kwargs.get('notes',args[0] if args else ''))
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import render_product_detailed
        return render_product_detailed(snapshot,*args,**kwargs)
    if snapshot.schema_version==6:
        from freqinout.core.traffic_summary_incidents_v1 import render_incident_detailed
        return render_incident_detailed(snapshot,*args,**kwargs)
    if snapshot.schema_version>=5:
        from freqinout.core.traffic_summary_narrative_v1 import render_narrative_detailed
        return render_narrative_detailed(snapshot,*args,**kwargs)
    return render_detailed_v4(snapshot,*args,**kwargs)


def render_brief(snapshot,*args,rf_style='standard',**kwargs):
    from freqinout.core.traffic_summary_status_v1 import status_brief
    result = _render_brief_core(snapshot,*args,rf_style=rf_style,**kwargs)
    from freqinout.core.impact_report_policy import enabled as impact_enabled
    if impact_enabled(snapshot):return result
    excluded_index = 1 if snapshot.schema_version == 6 else 2
    excluded = kwargs.get('excluded_ids', args[excluded_index] if len(args)>excluded_index else ())
    target = kwargs.get('target_minutes',args[0] if args else 1.5)
    operator_policy = snapshot.item_diagnostics.get('operator_report_v1') or {}
    if not operator_policy.get('topic') and not operator_policy.get('topics'):
        result = status_brief(snapshot,result,target_minutes=target,excluded_ids=excluded)
    from freqinout.core.intelligence_report_coverage import with_coverage
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    from dataclasses import replace
    text = with_coverage(snapshot, result.text)
    if text != result.text:
        if estimate_airtime_seconds(text) > target*60 and 'EXTENDED — exceeds target:' not in text:
            from freqinout.core.traffic_summary_status_v1 import _insert
            text = _insert(text, ['EXTENDED — exceeds target: report scope and coverage retained; refine the topic or period.'])
        result = replace(result, text=text, airtime_seconds=estimate_airtime_seconds(text))
    return result


def render_detailed(snapshot,*args,**kwargs):
    from freqinout.core.traffic_summary_status_v1 import status_detailed
    text = _render_detailed_core(snapshot,*args,**kwargs)
    from freqinout.core.impact_report_policy import enabled as impact_enabled
    if impact_enabled(snapshot):return text
    from freqinout.core.intelligence_report_coverage import with_coverage
    return with_coverage(snapshot, status_detailed(snapshot,text,excluded_ids=kwargs.get('excluded_ids',args[1] if len(args)>1 else ())))
