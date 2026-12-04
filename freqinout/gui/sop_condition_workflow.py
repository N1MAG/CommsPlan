"""Single-flight owner for the received-condition and policy review task."""
from copy import deepcopy
import threading
import uuid

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import QMessageBox

from freqinout.core import sop_condition_admission as admission
from freqinout.core import sop_condition_review_service as service
from freqinout.core.operating_group_identity import normalize_logical_group_name
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.sop_import_workflow import _error_text


def _key(criteria):
    return (normalize_logical_group_name(criteria.get('group') or ''),
            str(criteria.get('scope_kind') or '').strip().lower(), str(criteria.get('region') or '').strip().upper())


def _default(criteria):
    return dict(group=criteria.get('group',''), scope_kind=criteria.get('scope_kind','national'),
        region=criteria.get('region',''), name='', enabled=False, allowed_callsigns=[], allowed_roles=[], require_signed=False)


def _prepare(db, settings, observation_id, criteria, actor, line, cancelled):
    return admission.prepare_update(db, settings, observation_id, criteria['group'],
        scope_kind=criteria['scope_kind'], region=criteria['region'], review_id=str(uuid.uuid4()),
        actor=actor, line_number=line, cancelled=cancelled.is_set)


def _save(db, settings, reviewed, details, request_id):
    return service.save_policy(db, settings, reviewed, request_id=request_id,
                               actor=details['actor'], reason=details['reason'])


def _apply(db, settings, reviewed, details, request_id):
    return service.apply_source(db, settings, reviewed, details, request_id=request_id)


class SOPConditionWorkflow:
    def __init__(self, dialog, db_path, settings_db_path, *, initial_group=''):
        self.dialog, self.db, self.settings = dialog, str(db_path), str(settings_db_path)
        self.initial_group = str(initial_group or '')
        self.worker = SourceSaveWorker(dialog, isolated=True)
        self.generation = 0
        self.closed = self.committing = False
        self.pending = None
        self.cancel_prepare = None
        self.loaded_scope = None
        self.policy_record = None
        self.prepared = self.policy_review = self.policy_review_document = None
        self.drafts = {}
        dialog.refresh_requested.connect(self.refresh)
        dialog.source_selected.connect(self.select)
        dialog.prepare_requested.connect(self.prepare)
        dialog.apply_requested.connect(self.apply)
        dialog.scope_changed.connect(self.scope_changed)
        dialog.policy_edited.connect(self.policy_edited)
        dialog.policy_review_requested.connect(self.review_policy)
        dialog.policy_save_requested.connect(self.save_policy)
        dialog.policy_reset_requested.connect(self.reset_policy)
        dialog.set_close_guard(self.may_close)
        dialog.finished.connect(self.close)

    def open(self):
        self.request(service.metadata, (self.db,self.settings), 'metadata')

    def cache_draft(self):
        document = self.dialog.policy_document()
        # An unloaded placeholder is not the saved base of a cached draft.
        # Revisiting its scope must not discard the earlier unsaved form.
        if self.loaded_scope is None or _key(document) != _key(self.loaded_scope):
            return
        if self.dialog.policy_is_dirty():
            self.drafts[_key(document)] = dict(document=deepcopy(document), base=deepcopy(self.policy_record))
        else:
            self.drafts.pop(_key(document), None)

    def may_close(self):
        self.cache_draft()
        if not self.drafts:
            return True
        answer = QMessageBox.warning(self.dialog, 'Unsaved authority policy changes',
            f'Unsaved edits are retained for {len(self.drafts)} policy scope(s) in this window. Discard these edits and close?',
            QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel)
        return answer == QMessageBox.Discard

    def close(self, *_):
        self.closed = True
        self.generation += 1
        self.pending = None
        if self.cancel_prepare is not None:
            self.cancel_prepare.set()
        self.worker.close()

    def request(self, function, args, kind, *, commit=False, context=None):
        if self.closed or self.committing:
            return
        if self.cancel_prepare is not None:
            self.cancel_prepare.set()
        self.generation += 1
        self.pending = (self.generation,function,args,kind,commit,deepcopy(context))
        self.committing = commit
        self.dialog.set_busy(True, committing=commit)
        self.dialog.set_status('Applying reviewed condition…' if kind=='apply' else
            'Saving reviewed policy…' if kind=='save' else 'Preparing source review…' if kind=='prepare' else 'Loading review data…')
        self._drain()

    def _drain(self):
        if self.closed or self.worker.busy or self.pending is None:
            return
        generation,function,args,kind,commit,context = self.pending
        self.pending = None
        self.committing = commit
        self.dialog.set_busy(True, committing=commit)

        def done(result, error):
            if self.closed:
                return
            self.committing = bool(self.pending and self.pending[4])
            if generation == self.generation:
                self.dialog.set_busy(False)
                if error:
                    self.dialog.set_status(_error_text(error, 'complete this review operation'), error=True)
                else:
                    self.publish(kind, result, context)
            elif self.pending is None:
                self.dialog.set_busy(False)
            self._drain()

        self.worker.submit(function, args, done)

    def publish(self, kind, result, context):
        view = self.dialog
        if kind == 'metadata':
            view.set_metadata(result)
            with QSignalBlocker(view.group_combo):
                view.group_combo.setCurrentText(self.initial_group)
            self.scope_changed()
            view.set_status(result.get('policy_hold') or 'Choose the group, permitted scope and period, then Refresh. No condition is applied by viewing traffic.')
            return
        if kind == 'scope':
            if context != view.criteria():
                return
            self.loaded_scope = deepcopy(result['scope'])
            self.policy_record = result['policy']
            draft = self.drafts.get(_key(result['scope']))
            view.set_policy(draft['base'] if draft else result['policy'], default_document=result['default_policy'])
            if draft:
                self.policy_record = draft['base']
                view.set_policy_draft(draft['document'])
            view.set_candidates(result['candidates'], result['truncated'])
            view.set_posture(result['posture'])
            if result.get('policy_hold'):
                view.set_policy_hold(result['policy_hold'])
            suffix = ' More candidates exist; refine the received period.' if result['truncated'] else ''
            view.set_status(f"{len(result['candidates'])} candidates in the selected scope.{suffix}" + (' '+result['policy_hold'] if result.get('policy_hold') else '') +
                (' Unsaved policy edits restored; source review still uses the saved policy.' if draft else ' Select a report to inspect it.'))
        elif kind == 'source':
            if context != (view.selected_observation_id(), view.criteria()):
                return
            self.prepared = None
            view.set_source(result)
            view.set_status('Review the retained source, choose its declaration line and Prepare review.')
        elif kind == 'prepare':
            if context != (view.selected_observation_id(), view.criteria(), view.selected_line_number(), view.review_details()['actor']):
                return
            self.prepared = result
            view.set_prepared(result)
            view.set_status('Prepared source review. Confirm its permitted scope and current declaration before Apply.')
        elif kind == 'apply':
            self.prepared = None
            if _key(context) == _key(view.criteria()):
                view.set_outcome(result)
            else:
                view.set_status('Decision recorded for ' + context['group'] + '. Refresh the newly selected scope.')
        elif kind == 'policy_review':
            if context != view.policy_document():
                return
            self.policy_review, self.policy_review_document = result, deepcopy(context)
            view.set_policy_review(result)
            view.set_status('Review the saved-to-draft changes. Only Save reviewed policy changes authority settings.')
        elif kind == 'save':
            self.drafts.pop(_key(context), None)
            self.policy_review = self.policy_review_document = self.prepared = None
            view.clear_prepared()
            if _key(context) == _key(view.criteria()):
                self.policy_record = result
                view.set_policy(result)
                self.refresh()
            else:
                view.set_status('Policy saved for ' + context['group'] + '. Refresh the newly selected scope.')

    def scope_changed(self):
        if self.closed or self.committing:
            return
        self.cache_draft()
        if self.cancel_prepare is not None:
            self.cancel_prepare.set()
        self.generation += 1
        self.pending = None
        same_scope = self.loaded_scope is not None and _key(self.loaded_scope) == _key(self.dialog.criteria())
        self.prepared = None
        self.dialog.set_candidates([])
        if same_scope:
            self.dialog.set_status('Received period changed. Refresh matching traffic; the saved policy is unchanged.')
            if not self.worker.busy:
                self.dialog.set_busy(False)
            return
        self.loaded_scope = None
        self.policy_record = None
        self.prepared = self.policy_review = self.policy_review_document = None
        self.dialog.set_policy(None, default_document=_default(self.dialog.criteria()))
        self.dialog.policy_revision.setText('Policy not loaded · Refresh this scope to load its saved policy.')
        self.dialog.set_posture({})
        self.dialog.set_status('Scope changed. Refresh to load matching traffic and saved authority policy.')
        if not self.worker.busy:
            self.dialog.set_busy(False)

    def refresh(self):
        self.cache_draft()
        self.prepared = self.policy_review = self.policy_review_document = None
        self.dialog.clear_prepared()
        self.dialog.clear_policy_review()
        criteria = deepcopy(self.dialog.criteria())
        self.request(service.load_scope, (self.db,self.settings,criteria), 'scope', context=criteria)

    def select(self, identity):
        self.prepared = None
        if not identity:
            return
        criteria = deepcopy(self.dialog.criteria())
        if _key(criteria) != _key(self.loaded_scope or {}):
            self.dialog.set_status('Refresh this scope before reviewing a source.', error=True)
            return
        self.request(service.inspect_source, (self.db,self.settings,identity,criteria), 'source', context=(identity,criteria))

    def prepare(self):
        criteria = deepcopy(self.dialog.criteria())
        identity, line, actor = self.dialog.selected_observation_id(), self.dialog.selected_line_number(), self.dialog.review_details()['actor']
        if not identity or not line or not actor or _key(criteria) != _key(self.loaded_scope or {}):
            self.dialog.set_status('Load a source and select its declaration line and reviewer first.', error=True)
            return
        self.prepared = None
        self.dialog.clear_prepared()
        event = threading.Event()
        # request() cancels an earlier Prepare, never the new one.
        self.request(_prepare, (self.db,self.settings,identity,criteria,actor,line,event), 'prepare', context=(identity,criteria,line,actor))
        self.cancel_prepare = event

    def apply(self):
        details = self.dialog.review_details()
        if (not self.prepared or self.dialog.prepared_review_id() != self.prepared['review_id']
                or not details['confirms_scope'] or not details['confirms_current_declaration']):
            self.dialog.set_status('Prepare and confirm the selected source before Apply.', error=True)
            return
        self.request(_apply, (self.db,self.settings,deepcopy(self.prepared),deepcopy(details),str(uuid.uuid4())),
                     'apply', commit=True, context=deepcopy(self.prepared['scope']))

    def policy_edited(self):
        self.policy_review = self.policy_review_document = None
        self.cache_draft()

    def review_policy(self):
        document = deepcopy(self.dialog.policy_document())
        if _key(document) != _key(self.loaded_scope or {}):
            self.dialog.set_status('Refresh this policy scope before reviewing changes.', error=True)
            return
        self.policy_review = self.policy_review_document = None
        self.request(service.review_policy, (self.db,self.settings,document,self.policy_record['revision'] if self.policy_record else 0),
                     'policy_review', context=document)

    def save_policy(self):
        if not self.policy_review or self.policy_review_document != self.dialog.policy_document():
            self.dialog.set_status('Review the current policy changes before Save.', error=True)
            return
        details = deepcopy(self.dialog.policy_review_details())
        self.request(_save, (self.db,self.settings,deepcopy(self.policy_review),details,str(uuid.uuid4())),
                     'save', commit=True, context=deepcopy(self.policy_review['document']))

    def reset_policy(self):
        self.drafts.pop(_key(self.dialog.policy_document()), None)
        self.policy_review = self.policy_review_document = None
        self.dialog.set_policy(self.policy_record, default_document=_default(self.dialog.criteria()))
        self.refresh()


def open_review(parent, *, db_path=None, settings_db_path=None, initial_group=''):
    from freqinout.gui.sop_condition_review import SOPConditionReview
    existing = getattr(parent, '_condition_review_dialog', None)
    if existing is not None:
        try:
            if existing.isVisible():
                existing.raise_(); existing.activateWindow()
                return existing
        except RuntimeError:
            pass
    db = db_path if db_path is not None else parent.manager.db_path
    settings = settings_db_path if settings_db_path is not None else parent.settings.db_path
    dialog = SOPConditionReview(parent)
    controller = SOPConditionWorkflow(dialog, db, settings, initial_group=initial_group)
    dialog._condition_controller = controller
    parent._condition_review_dialog = dialog

    def finished(*_):
        controller.close()
        if getattr(parent, '_condition_review_dialog', None) is dialog:
            parent._condition_review_dialog = None
        dialog.deleteLater()

    dialog.finished.connect(finished)
    dialog.destroyed.connect(controller.close)
    dialog.setWindowModality(Qt.WindowModal)
    controller.open()
    dialog.open()
    return dialog
