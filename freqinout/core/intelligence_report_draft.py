"""Report-local wording/comments with explicit regeneration reconciliation."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import re


def paragraphs(preview):
    return {p['id']: (section['topic'], p) for section in preview['sections'] for p in section['paragraphs']}


def _topic_support(preview, topic):
    ids = {sid for section in preview['sections'] if section['topic'] == topic
           for sid in section['source_ids']}
    return {sid: preview['available']['expected_keys'].get(sid) for sid in ids}


def _target(new, topic, ids):
    matches = [k for k, (t, p) in new.items() if t == topic and set(p['source_ids']) == set(ids)]
    return matches[0] if len(matches) == 1 else ''


@dataclass
class ReportDraft:
    preview: dict
    edits: dict = field(default_factory=dict)
    comments: dict = field(default_factory=dict)
    excluded_ids: set = field(default_factory=set)
    conflicts: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    revision: int = 0

    def checkpoint(self):
        self.history.append((self.preview, deepcopy(self.edits), deepcopy(self.comments), deepcopy(self.conflicts), set(self.excluded_ids)))
        self.history = self.history[-20:]
        self.revision += 1

    def edit(self, identity, text):
        current = paragraphs(self.preview)
        if identity not in current:
            raise ValueError('Choose a current report paragraph.')
        if len(str(text).encode()) > 32768:
            raise ValueError('Keep report wording within 32 KiB.')
        self.checkpoint()
        if text == current[identity][1]['text']: self.edits.pop(identity, None)
        else: self.edits[identity] = str(text)

    def comment(self, topic, text):
        if len(str(text).encode()) > 32768:
            raise ValueError('Keep commentary within 32 KiB per topic.')
        self.checkpoint()
        if str(text).strip(): self.comments[str(topic)] = str(text)
        else: self.comments.pop(str(topic), None)

    def regenerate(self, preview):
        self.checkpoint()
        old, new = paragraphs(self.preview), paragraphs(preview)
        retained = {}; conflicts = deepcopy(self.conflicts)
        topics = {s['topic'] for s in preview['sections']}
        for key, conflict in conflicts.items():
            if key.startswith('comment:'):
                conflict['target'] = key if conflict['topic'] in topics else ''
            else:
                conflict['target'] = _target(new, conflict['topic'], conflict.get('source_ids', ()))
                conflict['generated'] = new[conflict['target']][1]['text'] if conflict['target'] else ''
        for key, text in self.edits.items():
            topic, prior = old[key]
            if key in new and prior['text'] == new[key][1]['text']:
                retained[key] = text
            else:
                target = key if key in new else _target(new, topic, prior['source_ids'])
                conflicts[key] = {'topic': topic, 'text': text, 'target': target,
                    'source_ids': tuple(prior['source_ids']),
                    'previous': prior['text'], 'generated': new[target][1]['text'] if target else '',
                    'reason': 'Supporting sources or generated wording changed.'}
        for topic, text in self.comments.items():
            if _topic_support(self.preview, topic) != _topic_support(preview, topic) or topic not in topics:
                conflicts['comment:' + topic] = {'topic': topic, 'text': text,
                    'target': 'comment:' + topic if topic in topics else '',
                    'previous': text, 'generated': '', 'reason': 'Sources supporting this comment topic changed.'}
        self.preview = preview; self.edits = retained; self.conflicts = conflicts

    def set_included(self, item_id, included):
        self.checkpoint()
        if included: self.excluded_ids.discard(item_id)
        else: self.excluded_ids.add(item_id)

    def resolve(self, identity, *, keep_edit=False):
        conflict = self.conflicts[identity]
        if keep_edit and not conflict['target']:
            raise ValueError('This wording no longer has a supporting paragraph. Keep the old draft or use regenerated wording.')
        self.checkpoint()
        if identity.startswith('comment:'):
            if not keep_edit: self.comments.pop(conflict['topic'], None)
        elif keep_edit:
            if conflict['target'] not in paragraphs(self.preview):
                raise ValueError('Supporting paragraph changed again; regenerate before resolving.')
            self.edits[conflict['target']] = conflict['text']
        del self.conflicts[identity]

    def undo(self):
        if not self.history: return False
        self.preview, self.edits, self.comments, self.conflicts, self.excluded_ids = self.history.pop()
        self.revision += 1
        return True

    def notes(self):
        return '\n\n'.join(topic + ' — ' + text for topic, text in self.comments.items())


def render_draft(draft):
    """Worker rendering keeps computed blocks and source identities protected."""
    if draft.conflicts:
        raise ValueError('Resolve changed-source wording before finalizing.')
    from freqinout.core.traffic_summary_brief import render_brief, render_detailed
    from freqinout.core.traffic_summary_store import validate_review
    from freqinout.core.traffic_airtime import estimate_airtime_seconds
    preview = draft.preview; snapshot = preview['snapshot']; notes = draft.notes()
    baseline = render_brief(snapshot, target_minutes=preview['target_minutes'], rf_style=preview['rf_style'], notes=notes)
    rendered = baseline.text
    for key, (topic, paragraph) in paragraphs(preview).items():
        if key not in draft.edits: continue
        if baseline.text.count(paragraph['line']) != 1:
            raise ValueError('Generated wording changed while applying comments. Update preview and reconcile the edited paragraph.')
        if re.search(r'\[(?:F|R)\d+\]|COMMSPLAN-TRAFFIC-SUMMARY:|\[/?COMPUTED COUNTS\]', draft.edits[key]):
            raise ValueError('Edit wording only; report identities and source references are protected.')
        # Each controlled field is one finding; citations are never editable.
        replacement = f"{topic}: {' '.join(draft.edits[key].split())} [{paragraph['finding_id']}]"
        rendered = rendered.replace(paragraph['line'], replacement, 1)
    validate_review(snapshot, rendered, report_kind='rf', target_minutes=preview['target_minutes'],
        operator_notes=notes, rf_style=preview['rf_style'])
    return {'snapshot': snapshot, 'rf': rendered, 'detailed': render_detailed(snapshot, notes=notes),
        'collection': preview['collection'],
        'continuations': baseline.continuations, 'baseline_rf': baseline.text, 'operator_notes': notes,
        'target_minutes': preview['target_minutes'], 'rf_style': preview['rf_style'],
        'airtime_seconds': estimate_airtime_seconds(rendered)}


def finalize_draft(db_path, draft, *, review_confirmed=False):
    if not review_confirmed:
        raise ValueError('Review the exact draft and applied scope before finalizing.')
    from freqinout.core.traffic_summary_products_v1 import verify_product_current
    from freqinout.core.traffic_summary import reviewed_text_hash
    from freqinout.core.traffic_summary_store import require_editorial_review
    final = render_draft(draft)
    verify_product_current(db_path, final['snapshot'])
    final['editorial_review_hash'] = reviewed_text_hash(final['snapshot'], final['rf'])
    require_editorial_review(final['snapshot'], final['rf'], report_kind='rf',
        target_minutes=final['target_minutes'], operator_notes=final['operator_notes'],
        rf_style=final['rf_style'], editorial_review_hash=final['editorial_review_hash'])
    return final
