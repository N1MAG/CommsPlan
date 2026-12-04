"""Versioned preview coverage disclosure in generated products, no source I/O."""
def coverage_line(snapshot):
    if snapshot.item_diagnostics.get('operator_report_v1'):
        return ''
    policy = snapshot.item_diagnostics.get('report_preview_v1') or {}
    if policy.get('policy_version') != 1:
        return ''
    coverage = policy.get('coverage') or {}
    visible = int(coverage.get('visible_parents', 0))
    indexed = int(coverage.get('indexed_visible_parents', 0))
    partial = int(coverage.get('partial_parents', 0))
    if indexed >= visible and not partial:
        return ''
    return (f'COVERAGE / LIMITATION — Global index: {indexed}/{visible} retained messages; '
            f'{partial} incomplete bodies. Selected reportable sources only.')


def with_coverage(snapshot, text):
    line = coverage_line(snapshot)
    if not line:
        return text
    from freqinout.core.traffic_summary_status_v1 import _insert
    return _insert(text, [line])
