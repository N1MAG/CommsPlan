"""Bounded display wording from the condition evidence used by filtering.

This is presentation only: originals, keywords, eligibility and receipt state
are never rewritten. Callers supply evidence from their existing read snapshot.
"""
from __future__ import annotations

import re
from freqinout.core.inbox_content_evidence import InboxContentEvidence
from freqinout.core.reported_condition import ADVERSE_REPORT_PRIORITIES


def condition_summary(summary: str, evidence: InboxContentEvidence) -> str:
    effective = next(iter(evidence.conditions), "unknown")
    fields = tuple(value for value in evidence.evidence
                   if not value.startswith("Declared precedence:"))
    if effective == "unknown" and not fields:
        if re.match(r"^F!\d{3}[A-Z]?\s*\|", str(summary), re.I) and re.search(
                r"\|\s*(?:Green / No significant issues|Non-green:[^|]*)\s*(?:\||$)", str(summary), re.I):
            return "Condition not reported"
        return str(summary or "")
    details = []
    if len(fields) == 1 and fields[0].startswith("Reported condition:") and summary:
        # Local NCS has an explicit condition alongside an authored headline;
        # keep that useful headline rather than repeat the condition twice.
        result = effective.title() + " — " + " ".join(str(summary).split())
        return result if len(result) <= 240 else result[:239].rstrip() + "…"
    if evidence.declared_priority in ADVERSE_REPORT_PRIORITIES and effective == "red":
        details.append("Declared precedence: " + evidence.declared_priority.title())
    # Put the field that explains an adverse aggregate before the form's
    # overall answer, which may legitimately be Green.
    ordered = sorted(enumerate(fields), key=lambda pair: (
        {"Red": 0, "Yellow": 1, "Green": 2}.get(pair[1].rsplit(": ", 1)[-1], 3), pair[0]))
    details.extend(value for _, value in ordered)
    if not fields and summary:
        details.append(" ".join(str(summary).split()))
    label = effective.title() if effective != "unknown" else "Condition not reported"
    result = label + (" — " + "; ".join(details) if details else "")
    return result if len(result) <= 240 else result[:239].rstrip() + "…"


def condition_evidence_from_facets(facets) -> InboxContentEvidence:
    """Adapt existing report facets without reinterpreting their source text."""
    status = facets.get("status", "unknown")
    priorities = facets.get("declared_priority") or ()
    if isinstance(priorities, str):
        priorities = (priorities,)
    fields = tuple(facets.get("condition_evidence") or ())
    # A form's own precedence and its carrier receipt can differ. The shared
    # resolver's evidence names the declaration that actually promoted Red.
    reasons = (re.fullmatch(r"Declared precedence: (\w+) \(Red filter\)", field)
               for field in fields)
    declared = next((match[1].lower() for match in reasons
                     if match and match[1].lower() in ADVERSE_REPORT_PRIORITIES), "")
    return InboxContentEvidence(
        conditions=(status,) if status in {"red", "yellow", "green"} else (),
        evidence=fields,
        reported_condition=facets.get("reported_status", "unknown"),
        declared_priority=declared or next((value for value in priorities if value in ADVERSE_REPORT_PRIORITIES), ""),
    )
