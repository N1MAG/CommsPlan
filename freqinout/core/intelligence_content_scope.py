"""Worker-only, read-only content eligibility before search limits.

Legacy topic assignments and artifacts are never rewritten by this overlay.
"""
from __future__ import annotations

import json
from freqinout.core.intelligence_content import classify_retained_text


def _eligible(text, entities):
    try:
        metadata = json.loads(entities or '{}')
    except (ValueError, TypeError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    if metadata.get('report_text_eligible') is False:
        return 0
    return int(classify_retained_text(str(text or ''),
        filename=metadata.get('path', ''),
        declared_kind=metadata.get('content_kind', ''))['text_eligible'])


def text_source_scope(conn, *, alias='p', item_text=''):
    """Internal SQL only; no artifact reads, writes or per-source caches."""
    if alias != 'p':
        raise ValueError('Unsupported projection alias')
    columns = {r[1] for r in conn.execute('PRAGMA table_info(message_projection)')}
    candidates = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_intelligence_parents'").fetchone():
        candidates.append('(SELECT NULLIF(source_text,\'\') FROM message_intelligence_parents WHERE parent_id=p.message_id)')
    if item_text:
        candidates.append('NULLIF(' + item_text + ", '')")
    candidates.extend("NULLIF(p." + name + ",'')" for name in ('body_preview', 'summary', 'subject') if name in columns)
    candidates.append("''")
    entities = "p.entities_json" if 'entities_json' in columns else "'{}'"
    conn.create_function('mi_text_eligible', 2, _eligible, deterministic=True)
    return 'mi_text_eligible(COALESCE(' + ','.join(candidates) + '),' + entities + ')'


def require_text_source(conn, parent_id):
    predicate = text_source_scope(conn)
    if not conn.execute('SELECT 1 FROM message_projection p WHERE p.message_id=? AND ' + predicate,
                        (parent_id,)).fetchone():
        raise ValueError('Source does not contain supported report text; inspect the original message')
