"""Pure display model for retained intelligence source content.

The caller provides cached source data; this module never reads an artifact or
changes the source text, its identity, its context, or report eligibility.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from types import SimpleNamespace

from freqinout.core.commstat_sitrep import COMMSTAT_STATUS_FIELD_LABELS, parse_commstat_message
from freqinout.core.gpg_tools import extract_clearsigned_text
from freqinout.core.intelligence_content import classify_retained_text
from freqinout.core.intelligence_report_text import readable_report_text
from freqinout.core.js8_spotter_decode import decode_spotter_form_text, split_spotter_form_text, summarize_spotter_form_text
from freqinout.core.condition_summary import condition_summary, condition_evidence_from_facets
from freqinout.core.inbox_content_evidence import content_evidence
from freqinout.core.message_projection_payload import ProjectedMessagePayload
from freqinout.core.message_semantics import message_row_kind_label
from freqinout.core.message_summary import message_source_label

_PGP_HEADER = '-----BEGIN PGP SIGNED MESSAGE-----'
_FILE_SUBJECT = re.compile(r'(?i)\.(?:b2s|k2s|txt|html?|xml|png|jpe?g|gif|pdf|zip|gz)$')
_GENERIC_SUBJECTS = frozenset({'', 'no', 'unknown', 'untitled', 'message', 'report', 'not reported'})
_STATUS_LABELS = {'1': 'Green', '2': 'Yellow', '3': 'Red', '4': 'Unknown'}


def _short(text, limit):
    value = ' '.join(str(text or '').split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + '…'


def _commstat_display(text):
    """Display only protocol-defined values; do not infer a place or units."""
    if not any(marker in text.upper() for marker in ('{&%}', '{&%3}', '{F%}', '{F%3}')):
        return None
    parsed = parse_commstat_message(text, asset_dir=None)
    if not parsed or parsed.get('subtype') not in ('COMMSTAT_12', 'COMMSTAT_FWD'):
        return None
    status = str((parsed.get('status_payload') or {}).get('status') or '')
    if len(status) != 12:
        return None
    parts = ['CommStat status report']
    if parsed.get('grid'): parts.append('Grid: ' + str(parsed['grid']))
    if parsed.get('scope'): parts.append('Scope: ' + str(parsed['scope']))
    report_id = str((parsed.get('raw_payload') or {}).get('sr_id') or '').strip()
    if report_id: parts.append('Report ID: ' + report_id)
    for label, code in zip(COMMSTAT_STATUS_FIELD_LABELS, status):
        parts.append(label + ': ' + _STATUS_LABELS.get(code, 'Unknown'))
    remarks = str((parsed.get('metadata') or {}).get('remarks_text') or '').strip()
    if remarks: parts.append('Remarks: ' + remarks)
    lead = ('Remarks: ' + remarks) if remarks else 'Overall: ' + _STATUS_LABELS.get(status[0], 'Unknown')
    return '\n'.join(parts), lead


def _spotter_display(text, evidence):
    # Detect only an explicit form token in the content, not generic numbers.
    if not re.match(r'^\s*(?:F!|MCF)\d{3}[A-Z]?\b', text, re.I):
        return None
    form, response, _, _ = split_spotter_form_text(text)
    if not form:
        return None
    decoded = decode_spotter_form_text(text)
    # CC is interpreted inconsistently by existing decoders (country vs area).
    # Retain its wire label rather than assert an unconfirmed geography.
    decoded = decoded.replace('\nCounty / Area: ', '\nCC: ')
    fid = form.removeprefix('F!')
    if fid in {'104', '301', '304', '701B', '701C'}:
        decoded += '\nReported status classification: ' + evidence.reported_condition.title()
    lead = summarize_spotter_form_text(text)
    return decoded, lead, form


def present_source(source: Mapping) -> dict:
    """Build bounded plain-text presentation from one already-retained item.

    `signature_state` reports only cached caller-provided state. Unwrapping a
    complete PGP envelope is explicitly not signature verification.
    """
    if not isinstance(source, Mapping):
        raise TypeError('Source must be a mapping')
    raw = source.get('text') or source.get('raw_text') or ''
    if raw is None: raw = ''
    if not isinstance(raw, str):
        raise TypeError('Retained source text must be a string')
    subject = str(source.get('subject') or '').strip()
    family = str(source.get('source_family') or '').strip()
    source_label = message_source_label(family) if family else str(source.get('source_label') or 'Not reported')
    payload = SimpleNamespace(source_family=family, display_type=str(source.get('display_type') or ''),
                              message_type=str(source.get('message_type') or ''),
                              artifact_kind=str(source.get('artifact_kind') or ''), body_preview='')
    kind_label = message_row_kind_label(SimpleNamespace(payload=payload, origin=family, title=''))
    declared = str(source.get('content_kind') or '')
    filename = str(source.get('filename') or subject)
    classification = classify_retained_text(raw, filename=filename, declared_kind=declared)
    auth = str(source.get('auth_state') or '').strip()
    signature_state = auth or 'Not reported'
    limitations = []
    if not classification['text_eligible']:
        reason = str(classification.get('reason') or 'Content is unavailable; inspect the original.')
        limitations.append(reason)
        label = 'Attachment' if classification['kind'] == 'attachment' else 'Content unavailable'
        return {'title': label, 'summary': reason, 'body': reason,
                'source_label': source_label, 'kind_label': label,
                'limitations': tuple(limitations), 'signature_state': signature_state, 'original': raw}
    body = str(classification['text'])
    signed_text = body.lstrip()
    clear = extract_clearsigned_text(signed_text) if signed_text.startswith(_PGP_HEADER) else None
    if signed_text.startswith(_PGP_HEADER):
        if clear is None:
            limitations.append('Signed envelope is incomplete or unsupported; inspect the retained original.')
            body = 'Signed message content is unavailable; inspect the retained original.'
        else:
            body = clear
            if not auth: signature_state = 'Not verified'
            limitations.append('Extracted signed text has not been verified by this display.')
    if body.lstrip().lower().startswith(('<blankform>', '<customform>')):
        body = '<flmsg>\n' + body.lstrip()
    body = readable_report_text(body)
    facets = source.get('reporting_facets')
    if isinstance(facets, Mapping) and facets:
        evidence = condition_evidence_from_facets(facets)
    else:
        evidence = content_evidence(ProjectedMessagePayload(
            message_id='', canonical_key='', source_family=family,
            message_type=str(source.get('message_type') or ''), body_preview=raw))
    lead = ''
    spotter = _spotter_display(body, evidence)
    if spotter:
        body, lead, form = spotter
        kind_label = 'MCF ' + form
    else:
        commstat = _commstat_display(body)
        if commstat:
            body, lead = commstat
            kind_label = 'CommStat status report'
        elif any(marker in body.upper() for marker in ('{&%}', '{&%3}', '{F%}', '{F%3}')):
            limitations.append('Structured status could not be decoded completely; inspect the retained original.')
    if not lead:
        lead = next((line.strip() for line in body.splitlines() if line.strip()), '')
    summary = _short(lead, 240) or 'No readable report text'
    candidate = _short(subject, 120)
    if (candidate.casefold() in _GENERIC_SUBJECTS or _FILE_SUBJECT.search(candidate)
            or candidate.startswith(_PGP_HEADER)):
        candidate = ''
    title = candidate or _short(lead, 120) or kind_label
    summary = condition_summary(summary, evidence)
    if evidence.conditions or evidence.evidence:
        title = _short(summary, 120)
    return {'title': title, 'summary': summary, 'body': body,
            'source_label': source_label, 'kind_label': kind_label,
            'limitations': tuple(limitations), 'signature_state': signature_state, 'original': raw}
