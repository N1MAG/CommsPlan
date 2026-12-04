"""Exact operator text, conservative edit rebasing and worker-only handoff."""
from __future__ import annotations
from dataclasses import dataclass, field
from copy import deepcopy
import re

from freqinout.core.report_claims import finding_lines,sectioned

_FINDING = re.compile(r'^([^:\n]+): (.+) \[(F\d+)\]$', re.M)


def _paragraphs(preview):
    return {p['id']: p for s in preview.get('sections', ()) for p in s['paragraphs']}


def operator_notes(text):
    if text.splitlines().count('OPERATOR NOTES') > 1:
        raise ValueError('Use one OPERATOR NOTES section for commentary.')
    if '\nOPERATOR NOTES\n' not in text:return ''
    tail=text.split('\nOPERATOR NOTES\n',1)[1]
    return re.split(r'(?m)^\[COMPUTED COUNTS\]$|^end report de ',tail,maxsplit=1)[0].strip()


def _without_notes(text):
    return re.sub(r'(?ms)^OPERATOR NOTES\n.*?(?=^\[COMPUTED COUNTS\]$|^end report de )','',text)


def _insert_notes(text,notes):
    if not notes:return text
    marker='[COMPUTED COUNTS]' if '[COMPUTED COUNTS]' in text else 'end report de '
    return text.replace(marker,'OPERATOR NOTES\n'+notes+'\n\n'+marker,1)


def validate_text(preview, text):
    from freqinout.core.traffic_summary_store import validate_review
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    if not preview.get('snapshot'): raise ValueError('No report sources remain.')
    notes=operator_notes(text)
    from freqinout.core.impact_report_policy import enabled as impact_enabled
    if impact_enabled(preview['snapshot']) and estimate_airtime_seconds(text)>preview['target_minutes']*60:
        raise ValueError('This draft exceeds the applied target. Narrow the time frame, topics or other filters, shorten wording/comments, or choose a longer target; then Refresh report.')
    from freqinout.core.traffic_summary_brief import render_brief
    expected=render_brief(preview['snapshot'],target_minutes=preview['target_minutes'],rf_style=preview['rf_style'],notes=notes).text
    def structure(value):
        value=_without_notes(value)
        for topic,body,fid,line in finding_lines(value,sections=sectioned(preview['snapshot'])):
            value=value.replace(line,(topic+': ' if topic else '')+'<wording> ['+fid+']',1)
        return [line for line in value.splitlines() if line.strip()]

    if structure(text)!=structure(expected):
        raise ValueError('Keep report structure intact. Edit finding wording or add commentary under OPERATOR NOTES.')
    validate_review(preview['snapshot'], text, report_kind='rf', operator_notes=notes,
        target_minutes=preview['target_minutes'], rf_style=preview['rf_style'])
    return estimate_airtime_seconds(text)


@dataclass
class OperatorDraft:
    preview: dict
    text: str = ''
    conflicts: list = field(default_factory=list)
    history: list = field(default_factory=list)
    revision: int = 0

    def __post_init__(self):
        if not self.text: self.text = self.preview.get('text', '')

    def checkpoint(self):
        self.history.append((self.preview, self.text, deepcopy(self.conflicts)))
        self.history = self.history[-20:]
        self.revision += 1

    def edit(self, text):
        if len(text.encode('utf-8')) > 4 * 1024 * 1024:
            raise ValueError('Keep the report smaller than 4 MiB.')
        self.checkpoint(); self.text = text

    def regenerate(self, preview):
        self.checkpoint()
        old = self.preview; old_text = self.text
        old_pars, new_pars = _paragraphs(old), _paragraphs(preview)
        edits = {}
        actual = {fid: (topic, body) for topic,body,fid,_ in finding_lines(old_text,sections=bool(old.get('snapshot') and sectioned(old['snapshot'])))}
        for key, p in old_pars.items():
            match = actual.get(p['finding_id'])
            if match and match[1] != p['text']:
                edits[key] = match[1]
        conflicts = deepcopy(self.conflicts)
        text = preview.get('text', '')
        for key, body in edits.items():
            if key in new_pars and old_pars[key]['text'] == new_pars[key]['text']:
                p = new_pars[key]
                text = text.replace(p['line'], (body+' ['+p['finding_id']+']' if sectioned(preview['snapshot']) else re.sub(r': .+ \[F\d+\]$', lambda m: ': '+body+' ['+p['finding_id']+']',p['line'])), 1)
            else:
                conflicts.append({'text':body, 'reason':'Sources supporting edited wording changed.',
                                  'old_text':old_text})
        # Additional free prose is retained verbatim only while its complete
        # supporting set and generated structure remain unchanged. Otherwise it
        # is held for explicit reconciliation, never silently carried forward.
        expected_edited = old.get('text','')
        for key, body in edits.items():
            p=old_pars[key]
            expected_edited=expected_edited.replace(p['line'],(body+' ['+p['finding_id']+']' if sectioned(old['snapshot']) else re.sub(r': .+ \[F\d+\]$',lambda m: ': '+body+' ['+p['finding_id']+']',p['line'])),1)
        try:notes=operator_notes(old_text)
        except ValueError:
            notes=''
            conflicts.append({'text':old_text,'reason':'Earlier draft contains invalid commentary structure.','old_text':old_text})
        if _without_notes(old_text).strip() != expected_edited.strip():
            if old.get('text') == preview.get('text'):
                text=old_text
            else:
                conflicts.append({'text':old_text,'reason':'Additional edited prose needs review against the new report.', 'old_text':old_text})
        if notes:
            if old.get('collection',{}).get('expected_keys')==preview.get('collection',{}).get('expected_keys') and preview.get('snapshot'):
                text=_insert_notes(text,notes)
            else:conflicts.append({'text':notes,'reason':'Sources for operator commentary changed.','old_text':old_text})
        self.preview=preview; self.text=text; self.conflicts=conflicts

    def use_generated(self):
        self.checkpoint(); self.text=self.preview.get('text',''); self.conflicts=[]

    def undo(self):
        if not self.history: return False
        self.preview,self.text,self.conflicts=self.history.pop(); self.revision+=1; return True


def verify_scope_current(db_path, preview):
    """Re-evaluate filters on each included receipt, including current trust.

    This is deliberately a full current query, not a trust check borrowed from
    another copy. Query overflow fails closed rather than accepting a stale set.
    """
    from freqinout.core.message_intelligence_item_store import read_intelligence_review
    from freqinout.core.intelligence_collection import MAX_REPORT_SOURCES
    limit=MAX_REPORT_SOURCES if preview['filters'].get('report_mode') else 200
    result=read_intelligence_review(db_path,filters=preview['filters'],search=preview.get('search',''),priority_policy=preview.get('priority_policy',5),include_catalog=False,limit=limit)
    if result['has_more']: raise ValueError(f'Scope now exceeds {limit:,} reports. Refine and rebuild before Compose.')
    current={s['item_id'] for s in result['rows']}
    selected={s['item_id'] for s in preview['collection']['sources']}
    if not selected <= current:
        raise ValueError('Sender trust, roster, source or filter membership changed. Refresh and review the report.')


def finalize_operator_report(db_path, preview, text, *, review_confirmed=False):
    if not review_confirmed: raise ValueError('Review the exact report before Compose.')
    from freqinout.core.traffic_summary_products_v1 import verify_product_current
    from freqinout.core.traffic_summary import reviewed_text_hash
    seconds=validate_text(preview,text)
    verify_product_current(db_path,preview['snapshot'])
    notes=operator_notes(text)
    from freqinout.core.traffic_summary_brief import render_detailed
    return {'snapshot':preview['snapshot'],'rf':text,'detailed':render_detailed(preview['snapshot'],notes=notes),
        'continuations':preview['continuations'],'target_minutes':preview['target_minutes'],
        'rf_style':preview['rf_style'],'operator_notes':notes,'collection':preview['collection'],
        'editorial_review_hash':reviewed_text_hash(preview['snapshot'],text),'airtime_seconds':seconds}


def save_operator_report(db_path,preview,text,root):
    from freqinout.core.traffic_summary_store import save_summary_bundle
    result=finalize_operator_report(db_path,preview,text,review_confirmed=True)
    path=save_summary_bundle(root,result['snapshot'],result['rf'],result['detailed'],
        target_minutes=result['target_minutes'],continuations=result['continuations'],
        operator_notes=result['operator_notes'],intelligence_db_path=db_path,rf_style=result['rf_style'])
    return str(path)
