"""Owned source-update review; original editor and drafts remain separate."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog
from shiboken6 import isValid

from freqinout.core import sop_import_service as packages
from freqinout.core import sop_procedure_service as library
from freqinout.core import sop_version_merge as updates
from freqinout.core import sop_merge_presentation as presentation
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.sop_import_workflow import _error_text


def _digest(model):
    return hashlib.sha256(packages._json(model).encode('utf-8')).hexdigest()


def _compare(db, settings, model, path, names, previous=None, prior_choices=None):
    incoming = packages.read_import_file(path)
    reviewed = updates.review_update(db, settings, model, incoming.document_json)
    same = previous is not None and all(reviewed[key] == previous[key] for key in
        ('profile_identity', 'model_sha256', 'incoming_json', 'incoming_sha256'))
    choices = dict(prior_choices or {}) if same else {}
    resolution = updates.resolve_update(reviewed, choices)
    return dict(reviewed=reviewed, choices=choices,
        projection=presentation.project(reviewed, resolution, choices, reference_names=names))


def _resolve(reviewed, choices, names):
    return presentation.project(reviewed, updates.resolve_update(reviewed, choices), choices, reference_names=names)


def _create(db, settings, reviewed, choices, model, path, request_id):
    created = updates.find_created(db, settings, reviewed, choices, current_model=model, request_id=request_id)
    if created is None:
        try:
            current_file = packages.read_import_file(path)
        except (CatalogError, OSError) as exc:
            return dict(not_created=_error_text(exc, 'read the selected source file'))
        if (current_file.content_sha256 != reviewed['incoming_sha256']
                or current_file.document_json != reviewed['incoming_json']):
            return dict(not_created='The selected source file changed. Compare it again; your draft is retained.')
        created = updates.create_updated(db, settings, reviewed, choices, current_model=model, request_id=request_id)
    try:
        profile_current = updates.profiles._profiles(db, settings)[1] == reviewed['profile_identity']
    except CatalogError:
        profile_current = False
    # Do not turn a completed creation into an error because a later list/read
    # failed. The acknowledgement refers to the reviewed profile and receipt.
    return dict(created=created, profile_current=profile_current)


def _open_created(db, settings, identity, entry_id):
    from freqinout.gui.sop_procedure_workflow import _with_context
    with updates.profiles._connection(db, settings) as (conn, actual):
        if actual != identity:
            raise CatalogError('The profile changed. Reopen its library before opening the updated copy.')
        model = updates._bounded_library(conn, entry_id)
        result = _with_context(db, model)
    return result


def _reference_names(parent):
    result = {}
    choices = getattr(parent, '_binding_choices', {}).get('local_net_occurrences', {})
    if isinstance(choices, dict):
        for row in [*choices.get('items', []), *choices.get('selected', [])][:550]:
            if isinstance(row, dict) and row.get('reference') and row.get('name') and row.get('ready'):
                result[str(row['reference'])] = str(row['name']) + (' · '+str(row['start_utc']) if row.get('start_utc') else '')
    return result


class SOPMergeWorkflow:
    def __init__(self, view, parent, db, settings, *, authoring):
        self.view, self.parent, self.authoring = view, parent, authoring
        self.db, self.settings = str(db), str(settings)
        self.worker = SourceSaveWorker(view, isolated=True)
        self.closed = False
        self.committing = False
        self.generation = 0
        self.pending = None
        self.reviewed = None
        self.choices = {}
        self.projection = None
        self.source_path = ''
        self.created = None
        self.request_id = None
        self.uncertain_creation = False
        self.comparison_valid = False
        self.model = parent.model()
        self.model_digest = _digest(self.model)
        self.root_marker = os.environ.get('FREQINOUT_CONFIG_DIR')
        self.names = _reference_names(parent)
        view.choose_requested.connect(self.choose)
        view.compare_requested.connect(self.compare)
        view.choice_requested.connect(self.decide)
        view.create_requested.connect(self.create)
        view.open_created_requested.connect(self.open_created)
        view.finished.connect(self.close)
        view.destroyed.connect(self.close)
        parent.destroyed.connect(self.close)
        recovery = getattr(parent, '_source_update_retry', None)
        if recovery is not None:
            self.model = deepcopy(recovery['model'])
            self.model_digest = recovery['model_digest']
            self.root_marker = recovery['root_marker']
            self.reviewed = deepcopy(recovery['reviewed'])
            self.choices = dict(recovery['choices'])
            self.projection = deepcopy(recovery['projection'])
            self.source_path = recovery['source_path']
            self.request_id = recovery['request_id']
            self.uncertain_creation = True
            self.comparison_valid = True
            view.set_source_name(Path(self.source_path).name)
            view.set_projection(self.projection)
            view.set_create_error('Creation was not confirmed. Retry the same request to check for its saved copy; your original draft is retained.')

    def _remember_intent(self):
        self.parent._source_update_retry = dict(model=deepcopy(self.model), model_digest=self.model_digest,
            root_marker=self.root_marker, reviewed=deepcopy(self.reviewed), choices=dict(self.choices),
            projection=deepcopy(self.projection), source_path=self.source_path, request_id=self.request_id)

    def _clear_intent(self):
        pending = getattr(self.parent, '_source_update_retry', None)
        if pending is not None and pending['request_id'] == self.request_id:
            self.parent._source_update_retry = None
        self.uncertain_creation = False

    def close(self, *_):
        self.closed = True
        self.generation += 1
        self.pending = None
        self.worker.close()

    def _alive(self):
        return not self.closed and isValid(self.view) and isValid(self.parent) and not self.authoring.closed

    def _current_parent(self):
        if not self._alive() or os.environ.get('FREQINOUT_CONFIG_DIR') != self.root_marker:
            return None
        return self.parent.model()

    def choose(self):
        if not self._alive() or self.committing or self.created or self.uncertain_creation:
            return
        path, _ = QFileDialog.getOpenFileName(self.view, 'Choose updated SOP source', '', 'SOP JSON files (*.json)')
        if path:
            self.select_source(path)

    def select_source(self, path):
        """Cached path selection only; reading begins at explicit Compare."""
        if not self._alive() or self.committing or self.created or self.uncertain_creation:
            return
        self.generation += 1
        self.pending = None
        self.source_path = str(path)
        self.reviewed = None
        self.choices = {}
        self.request_id = None
        self.comparison_valid = False
        self.view.set_source_name(Path(self.source_path).name)
        self.view.mark_stale('Selected source needs comparison. Existing wording and your draft are retained.')

    def compare(self):
        if not self._alive() or self.committing or self.created or self.uncertain_creation or not self.source_path:
            return
        model = self._current_parent()
        if not model or not model.get('entry_id'):
            self.view.mark_stale('The working profile or entry changed. Reopen source review from the current saved SOP.')
            return
        self.model = deepcopy(model)
        self.model_digest = _digest(model)
        self.names = _reference_names(self.parent)
        self.comparison_valid = False
        self._request(_compare, (self.db, self.settings, deepcopy(model), self.source_path, deepcopy(self.names),
            deepcopy(self.reviewed), dict(self.choices)), 'compare')

    def decide(self, change_id, choice):
        if not self._alive() or self.committing or self.created or self.uncertain_creation or self.reviewed is None or not self.comparison_valid:
            return
        allowed = {row['change_id'] for row in self.reviewed['changes']}
        if change_id not in allowed or choice not in ('current', 'update'):
            self.view.set_error('Choose one of the current source decisions. Compare again if the selection changed.')
            return
        if self.choices.get(change_id) == choice:
            return
        self.choices[change_id] = choice
        self._request(_resolve, (deepcopy(self.reviewed), dict(self.choices), deepcopy(self.names)), 'resolve')

    def _request(self, function, args, kind):
        self.generation += 1
        self.pending = (self.generation, function, args, kind, self.model_digest)
        self.view.set_pending('Comparing source…' if kind == 'compare' else 'Checking your decisions…' if kind == 'resolve' else 'Opening the updated procedure…')
        self._drain()

    def _drain(self):
        if not self._alive() or self.committing or self.worker.busy or self.pending is None:
            return
        generation, function, args, kind, fingerprint = self.pending
        self.pending = None

        def done(result, error):
            if not self._alive():
                return
            if generation == self.generation:
                current = self._current_parent()
                if current is None or _digest(current) != fingerprint:
                    self.reviewed = None
                    self.view.mark_stale('Your working SOP or profile changed. Your draft is retained; compare again.')
                elif error is not None:
                    self.view.set_error(_error_text(error, 'compare this source update' if kind != 'open' else 'open the updated procedure'))
                elif kind == 'compare':
                    self.reviewed = result['reviewed']
                    self.projection = result['projection']
                    self.choices = result['choices']
                    self.comparison_valid = True
                    self.request_id = str(uuid.uuid4())
                    self.view.set_projection(self.projection)
                elif kind == 'resolve':
                    self.projection = result
                    self.view.set_projection(result)
                elif kind == 'open':
                    if self.parent._dirty or self.authoring.worker.busy or self.authoring.committing:
                        self.view.set_created('Updated inactive copy retained', False, 'Finish the current working SOP before opening the new copy.')
                    else:
                        self.parent.set_binding_choices(result[1])
                        self.parent.set_requirements(result[2])
                        self.parent.set_model(result[0])  # Explicit Open only; never a creation acknowledgement.
                        for combo, identity in ((self.parent.entries, result[0]['entry_id']), (self.parent.sources, '')):
                            blocked = combo.blockSignals(True)
                            combo.setCurrentIndex(max(0, combo.findData(identity)))
                            combo.blockSignals(blocked)
                        self.parent.set_status('Opened the updated inactive copy. Review local setup before any adoption.')
                        self.view.accept()
            self._drain()

        if not self.worker.submit(function, args, done):
            self.view.set_error('The review worker is unavailable. Close and reopen source review; your draft is retained.')

    def create(self):
        if (not self._alive() or self.committing or self.created or self.worker.busy or self.pending is not None
                or self.reviewed is None or not self.comparison_valid or not self.projection or self.projection['state'] != 'ready'
                or self.projection.get('blockers')):
            return
        model = self._current_parent()
        if model is None or _digest(model) != self.model_digest:
            if self.uncertain_creation:
                self.view.set_create_error('The working SOP or profile changed. Return to the original draft and profile before confirming this creation; its request is retained.')
            else:
                self.view.mark_stale('Your working SOP changed. Compare again before creating a copy; the draft is retained.')
            return
        self.committing = True
        self.uncertain_creation = True
        self._remember_intent()
        self.view.set_busy(True, 'Creating the reviewed inactive copy…')
        generation = self.generation

        def done(result, error):
            if not self._alive():
                return
            self.committing = False
            self.view.set_busy(False)
            if error is not None:
                # Keep the same exact request on retry, including an uncertain
                # acknowledgement: the core receipt cannot create duplicates.
                self.view.set_create_error(_error_text(error, 'confirm the updated procedure') + ' Retry checks the same saved request before creating anything.')
                return
            self._clear_intent()
            if result.get('not_created'):
                self.comparison_valid = False
                self.view.set_projection(self.projection)
                self.view.set_error(result['not_created'] + ' No new copy was created.')
                return
            created = result['created']
            if created['mode'] == 'unchanged':
                self.view.mark_stale('The source is unchanged. No new procedure was needed.')
                return
            self.created = created
            current = self._current_parent()
            stable = generation == self.generation and current is not None and _digest(current) == self.model_digest
            label = str(created['model']['document']['procedures'][0]['name'])
            label = label if len(label) <= 160 else label[:159]+'…'
            if result['profile_current'] and stable:
                self._add_created_choice(created, label)
            clean = stable and not self.parent._dirty and result['profile_current']
            why = ('The new copy is inactive. Open it explicitly to review local setup.' if clean else
                   'The original draft is retained. Finish its unsaved work before opening the new copy.' if stable and result['profile_current'] else
                   'The copy was created in the reviewed profile. Your current draft or profile changed; reopen its library to review the copy.')
            self.view.set_created(label, clean, why)
            self.parent.set_status('Created a separate inactive SOP copy. Your original procedure and current edits were retained.')

        args = (self.db, self.settings, deepcopy(self.reviewed), dict(self.choices), deepcopy(model), self.source_path, self.request_id)
        if not self.worker.submit(_create, args, done):
            self.committing = False
            self.view.set_busy(False)
            self.view.set_create_error('The review worker is unavailable. Retry this same request; your original procedure and draft are retained.')

    def _add_created_choice(self, created, label):
        combo = self.parent.entries
        selected = combo.currentData()
        rows = [dict(entry_id=str(combo.itemData(index)), name=combo.itemText(index))
                for index in range(1, combo.count()) if combo.itemData(index)]
        rows = [dict(entry_id=created['entry_id'], name=label), *[row for row in rows if row['entry_id'] != created['entry_id']]]
        kept = next((row for row in rows if row['entry_id'] == selected), None)
        rows = rows[:200]
        if kept and not any(row['entry_id'] == selected for row in rows):
            rows.append(kept)
        self.parent.set_entries(rows)

    def open_created(self):
        if not self._alive() or self.committing or self.worker.busy or self.created is None:
            return
        current = self._current_parent()
        if current is None or _digest(current) != self.model_digest or self.parent._dirty:
            self.view.set_created('Updated inactive copy retained', False, 'Finish the current working SOP before opening the new copy.')
            return
        self._request(_open_created, (self.db, self.settings, deepcopy(self.reviewed['profile_identity']), self.created['entry_id']), 'open')


def open_source_update(parent, db, settings, *, authoring):
    from freqinout.gui.sop_merge_view import SOPSourceUpdateView
    existing = getattr(parent, '_source_update_dialog', None)
    if existing is not None and isValid(existing) and not existing._source_update_controller.closed:
        existing.show(); existing.raise_(); existing.activateWindow()
        return existing
    view = SOPSourceUpdateView(parent=parent)
    controller = SOPMergeWorkflow(view, parent, db, settings, authoring=authoring)
    view._source_update_controller = controller
    parent._source_update_dialog = view

    def finished(*_):
        controller.close()
        if isValid(parent) and getattr(parent, '_source_update_dialog', None) is view:
            parent._source_update_dialog = None
        view.deleteLater()

    view.finished.connect(finished)
    view.setWindowModality(Qt.WindowModal)
    view.open()
    return view
