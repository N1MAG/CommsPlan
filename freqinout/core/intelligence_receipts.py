"""Protocol receipts are retained traffic, but not Intelligence report content."""
from __future__ import annotations

import re

_RRSR = re.compile(r'\bRRSR\b', re.IGNORECASE)


def contains_rrsr(*values):
    return any(_RRSR.search(str(value or '')) for value in values)


def receipt_free_scope(conn, *, alias='p', item_text=''):
    """Worker-only predicate, evaluated before a query's result limit.

    Only internal SQL aliases/expressions belong here, never user input.
    Full indexed source takes priority over possibly truncated previews.
    """
    if alias not in ('p',):
        raise ValueError('Unsupported projection alias')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(message_projection)')}
    parts = [alias + '.' + name for name in ('subject', 'summary', 'body_preview') if name in columns]
    if item_text:
        parts.append(item_text)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_intelligence_parents'").fetchone():
        parts.append('(SELECT source_text FROM message_intelligence_parents WHERE parent_id=' + alias + '.message_id)')
    conn.create_function('mi_rrsr', -1, contains_rrsr, deterministic=True)
    predicates = ['NOT mi_rrsr(' + ','.join(parts) + ')'] if parts else []
    # Legacy projections may not have an indexed parent and their previews can
    # be truncated. Resolve the same retained CommStat artifact references used
    # by the summary reader, before its LIMIT.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {'message_external_refs', 'message_sources', 'commstat_artifacts'} <= tables:
        refs = {r[1] for r in conn.execute('PRAGMA table_info(message_external_refs)')}
        sources = {r[1] for r in conn.execute('PRAGMA table_info(message_sources)')}
        artifacts = {r[1] for r in conn.execute('PRAGMA table_info(commstat_artifacts)')}
        if {'message_id', 'source_id', 'metadata_json'} <= refs and {'source_id', 'provenance_json'} <= sources and 'id' in artifacts:
            meta = "CASE WHEN json_valid(r.metadata_json) THEN r.metadata_json ELSE '{}' END"
            prov = "CASE WHEN json_valid(s.provenance_json) THEN s.provenance_json ELSE '{}' END"
            table = f"COALESCE(json_extract({meta},'$.source_table'),json_extract({prov},'$.source_table'))"
            row_id = f"COALESCE(json_extract({meta},'$.row_id'),json_extract({prov},'$.row_id'))"
            body = ['a.' + col for col in ('body_text', 'remarks_text') if col in artifacts]
            if body:
                row_text = f"TRIM(CAST({row_id} AS TEXT))"
                predicates.append(f"NOT EXISTS (SELECT 1 FROM message_external_refs r LEFT JOIN message_sources s ON s.source_id=r.source_id JOIN commstat_artifacts a ON a.id=CAST({row_id} AS INTEGER) WHERE r.message_id={alias}.message_id AND {table}='commstat_artifacts' AND {row_text}<>'' AND {row_text} NOT GLOB '*[^0-9]*' AND CAST({row_id} AS INTEGER)>0 AND mi_rrsr({','.join(body)}))")
    return ' AND '.join(predicates) if predicates else '1'


def incident_contains_receipt(conn, state):
    """An old incident's judgments may depend on any retained member."""
    for member in state.get('members', ()):
        evidence = member.get('evidence', {})
        if contains_rrsr(evidence.get('text')):
            return True
        parent = evidence.get('parent_id')
        if parent:
            predicate = receipt_free_scope(conn)
            row = conn.execute('SELECT 1 FROM message_projection p WHERE p.message_id=? AND NOT (' + predicate + ')', (parent,)).fetchone()
            if row:
                return True
            row = conn.execute('SELECT source_text FROM message_intelligence_parents WHERE parent_id=?', (parent,)).fetchone()
            if row and contains_rrsr(row[0]):
                return True
    return False
