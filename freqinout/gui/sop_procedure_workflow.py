"""Worker-owned working SOP lifecycle; cached view never performs persistence."""
from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
import sqlite3
import os
import tempfile
from PySide6.QtWidgets import QFileDialog

from freqinout.core import sop_import_service as packages
from freqinout.core import sop_procedure_service as service
from freqinout.core import sop_work_service as work_service
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.sop_import_workflow import _write_bundle, _error_text


def _collection(db_path):
    return service.list_entries(db_path), packages.list_drafts(db_path), service.binding_choices(db_path)


def _from_source(db_path, identity):
    return _with_context(db_path, service.new_working(packages.load_draft(db_path, identity)))


def _template(db_path):
    return _with_context(db_path, service.new_working(packages.read_import_file(Path(__file__).resolve().parents[1] / 'data' / 'magnet_sop_content.json')))

def _new(db_path, review):
    return (*_with_context(db_path, service.new_working(review)),
            service.list_entries(db_path), packages.list_drafts(db_path))

def _load(db_path, identity):
    return _with_context(db_path, service.load_entry(db_path, identity))


def _with_context(db_path, model):
    choices = service.binding_choices(db_path)
    references = _local_references(model)
    if references and Path(db_path).is_file():
        try:
            choices['local_net_occurrences'] = _local_choices(db_path, model, '')
        except (CatalogError, ValueError, OSError, sqlite3.Error):
            choices['local_net_occurrences'] = dict(items=[], selected=[], bounded=False,
                warnings=[dict(name='Local Nets', reason='Local Net lookup needs review. Your saved bindings remain unchanged.')])
    return model, choices, service.readiness(model['document'], model['setup'])


def _local_references(model):
    definitions = model['document'].get('binding_definitions', {})
    return list(dict.fromkeys(value for setup in model['setup'].values()
        for key, value in setup['bindings'].items()
        if definitions.get(key, {}).get('type') == 'local_net_occurrence_reference'
        and isinstance(value, str) and value))


def _local_choices(db_path, model, query):
    references = _local_references(model)
    result = work_service.local_net_choices(db_path, search=query, selected_references=references[:50])
    if len(references) > 50:
        result['warnings'].append(dict(name='Saved Local Net bindings',
            reason='Details for additional saved bindings were omitted. Search by net name to review those occurrences.'))
    return result


def _save(db_path, model):
    result = service.save_entry(db_path, model)
    return dict(model=result, requirements=service.readiness(result['document'], result['setup']))


def _share(path, model, format='json'):
    if format == 'json':
        checked = service.share_entry(model)
        return _write_bundle(path, checked.document_json)
    from freqinout.core import sop_procedure_output
    if format not in ('pdf', 'text'):
        raise CatalogError('Choose JSON, PDF or plain text for the portable procedure.')
    content = (sop_procedure_output.render_pdf(model) if format == 'pdf'
               else sop_procedure_output.render_text(model).encode('utf-8'))
    target = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('wb', dir=target.parent, prefix='.sop-share-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return str(target)


def _calendar_setup(db_path, model):
    from freqinout.core.sop_timing import add_calendar_setup
    result = add_calendar_setup(model)
    service._validated(result)
    return _with_context(db_path,result)


def _calendar_preview(model, procedure_id, now_utc):
    from freqinout.core.sop_timing import preview_calendar
    return preview_calendar(model,procedure_id=procedure_id,now_utc=now_utc)


class SOPProcedureWorkflow:
    """Single-flight bounded work, stale publication fenced on close/navigation."""
    def __init__(self, dialog, db_path, *, settings_db_path=None):
        self.dialog, self.db_path = dialog, str(db_path)
        self.settings_db_path = str(settings_db_path) if settings_db_path is not None else None
        self.worker = SourceSaveWorker(dialog, isolated=True)
        self.generation = 0
        self.closed = False
        self.pending = None
        self.committing = False
        dialog.save_requested.connect(self.save)
        dialog.share_requested.connect(self.share)
        dialog.entry_selected.connect(self.load)
        dialog.source_selected.connect(self.source)
        dialog.template_requested.connect(self.template)
        dialog.timing_preview_requested.connect(self.preview_timing)
        dialog.calendar_setup_requested.connect(self.calendar_setup)
        dialog.finished.connect(self.close)
        if hasattr(dialog, 'local_net_lookup_requested'):
            dialog.local_net_lookup_requested.connect(self.lookup_local_net)
        if hasattr(dialog, 'work_requested'):
            dialog.work_requested.connect(self.open_work)
            dialog.set_work_available(self.settings_db_path is not None)
        if hasattr(dialog, 'source_update_requested'):
            dialog.source_update_requested.connect(self.open_source_update)
            dialog.set_source_update_available(self.settings_db_path is not None)

    def open_source_update(self):
        if (self.closed or self.worker.busy or self.committing or self.pending is not None
                or getattr(self.dialog, '_busy', False) or self.settings_db_path is None):
            return
        model = self.dialog.model()
        if not model or not model.get('entry_id'):
            self.dialog.set_status('Save the working SOP before reviewing a source update.')
            return
        from freqinout.gui.sop_merge_workflow import open_source_update
        return open_source_update(self.dialog, self.db_path, self.settings_db_path, authoring=self)

    def close(self, *_):
        self.closed = True
        self.generation += 1
        self.pending = None
        self.worker.close()

    def request(self, function, args, kind):
        if self.closed or self.committing:
            return
        self.generation += 1
        self.pending = (self.generation, function, args, kind)
        self.dialog.set_busy(True)
        self.dialog.set_status('Building calendar preview…' if kind=='timing_preview' else 'Loading working procedures…')
        self._drain()

    def _drain(self):
        if self.closed or self.worker.busy or self.pending is None:
            return
        generation, function, args, kind = self.pending
        self.pending = None
        def done(result, error):
            if self.closed:
                return
            if generation == self.generation:
                self.dialog.set_busy(False)
                if error:
                    self.dialog.set_status(_error_text(error, 'look up Local Net occurrences' if kind.startswith('local_choices:') else 'load the working SOP'))
                elif kind == 'timing_preview':
                    if self.dialog.selected_procedure_id() == args[1] and self.dialog.model() == args[0]:
                        self.dialog.show_timing_preview(result)
                        self.dialog.set_status('Calendar preview ready · the working SOP remains inactive.')
                    else:
                        self.dialog.set_status('Procedure or inputs changed. Preview again when ready.')
                elif kind == 'collection':
                    self.dialog.set_entries(result[0])
                    self.dialog.set_sources(result[1])
                    self.dialog.set_binding_choices(result[2])
                    self.dialog.set_status('Choose a saved working SOP, or create one from templates or a reviewed package.')
                elif kind.startswith('local_choices:'):
                    _, procedure, key = kind.split(':', 2)
                    self.dialog.set_local_net_choices(procedure, key, result)
                    self.dialog.set_status('Local Net choices checked. Selecting one edits local setup; Save and adoption remain separate.')
                else:
                    if len(result) > 3:
                        self.dialog.set_entries(result[3])
                        self.dialog.set_sources(result[4])
                    self.dialog.set_binding_choices(result[1])
                    self.dialog.set_requirements(result[2])
                    self.dialog.set_model(result[0])
                    if kind == 'edited_model':
                        self.dialog.mark_edited()
            self._drain()
        self.worker.submit(function, args, done)

    def open(self, review=None):
        if review is not None:
            self.request(_new, (self.db_path, review), 'model')
        else:
            self.request(_collection, (self.db_path,), 'collection')

    def load(self, identity):
        self.request(_load, (self.db_path, identity), 'model')

    def source(self, identity):
        self.request(_from_source, (self.db_path, identity), 'model')

    def template(self):
        self.request(_template, (self.db_path,), 'model')

    def lookup_local_net(self, procedure, key, query):
        if self.closed or self.committing:
            return
        model = self.dialog.model()
        if model is not None and procedure in model['setup']:
            definition = model['document'].get('binding_definitions', {}).get(key, {})
            if definition.get('type') == 'local_net_occurrence_reference':
                self.request(_local_choices, (self.db_path, model, query), 'local_choices:' + procedure + ':' + key)

    def open_work(self):
        if self.closed or self.worker.busy or self.committing or self.settings_db_path is None:
            return
        from freqinout.gui.sop_workflow import open_work
        model = self.dialog.model() or {}
        open_work(self.dialog, db_path=self.db_path, settings_db_path=self.settings_db_path,
            preferred_entry=model.get('entry_id'), preferred_procedure=self.dialog.selected_procedure_id())

    def preview_timing(self):
        if self.closed or self.committing or self.worker.busy:
            return
        model = self.dialog.model()
        procedure_id = self.dialog.selected_procedure_id()
        if model is not None and procedure_id:
            self.request(_calendar_preview,(model,procedure_id,datetime.now(timezone.utc)),'timing_preview')

    def calendar_setup(self):
        if self.closed or self.committing or self.worker.busy:
            return
        model = self.dialog.model()
        if model is not None:
            self.request(_calendar_setup,(self.db_path,model),'edited_model')

    def _commit(self, function, args, kind):
        if self.closed or self.worker.busy or self.committing:
            return
        self.committing = True
        self.dialog.set_busy(True)
        self.dialog.set_status('Saving working SOP…' if kind == 'save' else 'Sharing portable procedure…')
        def done(result, error):
            if self.closed:
                return
            self.committing = False
            self.dialog.set_busy(False)
            if error:
                self.dialog.set_status(_error_text(error, 'save the working SOP' if kind == 'save' else 'share the procedure'))
            elif kind == 'save':
                self.dialog.set_requirements(result['requirements'])
                self.dialog.set_model(result['model'])
                self.dialog.set_status(f'Saved revision {result["model"]["revision"]} · inactive. Save has not changed any plan or radio.')
            else:
                self.dialog.set_status('Portable procedure shared. Local contacts, setup and activation were excluded.')
        self.worker.submit(function, args, done)

    def save(self):
        if self.worker.busy or self.closed:
            return
        try:
            model = self.dialog.model()
        except (ValueError, TypeError) as exc:
            self.dialog.set_status(str(exc))
            return
        if model is not None:
            self._commit(_save, (self.db_path, model), 'save')

    def share(self):
        if self.worker.busy or self.closed:
            return
        model = self.dialog.model()
        if model is None or not model['revision']:
            return
        path, selected = QFileDialog.getSaveFileName(self.dialog, 'Share procedure', '',
            'JSON files (*.json);;PDF files (*.pdf);;Plain text files (*.txt)')
        if path:
            format = 'pdf' if selected.startswith('PDF') else 'text' if selected.startswith('Plain text') else 'json'
            self._commit(_share, (path, model, format), 'share')


def open_library(parent, *, review=None, db_path=None):
    """Open an owned window-modal editor without a nested native event loop."""
    from PySide6.QtCore import Qt
    from freqinout.gui.sop_procedure_library import SOPProcedureLibrary
    existing = getattr(parent, '_working_procedure_dialog', None)
    if existing is not None:
        try:
            if not existing._procedure_controller.closed:
                child = getattr(existing, '_sop_work_dialog', None)
                resume = getattr(child, '_resume_sop_work', None)
                if callable(resume):
                    resume()
                else:
                    existing.show()
                existing.raise_()
                existing.activateWindow()
                return existing
        except RuntimeError:
            pass
    dialog = SOPProcedureLibrary(parent)
    settings_path = getattr(getattr(parent, 'settings', None), 'db_path', None)
    controller = SOPProcedureWorkflow(dialog, db_path if db_path is not None else parent.manager.db_path,
                                      settings_db_path=settings_path)
    dialog._procedure_controller = controller
    # Both profile paths come from the actual owner; no home-directory fallback.
    if settings_path is not None:
        from freqinout.gui.sop_adoption_workflow import SOPAdoptionWorkflow
        dialog._adoption_controller = SOPAdoptionWorkflow(dialog, controller.db_path, settings_path, authoring=controller)
    parent._working_procedure_dialog = dialog
    timer = getattr(parent, '_realtime_conflict_timer', None)
    timer_active = bool(timer is not None and timer.isActive())
    timer_remaining = timer.remainingTime() if timer_active else -1
    if timer is not None:
        timer.stop()
    prior = getattr(parent, '_suppress_realtime_conflict_checks', False)
    parent._suppress_realtime_conflict_checks = True

    def finished(*_):
        controller.close()
        if getattr(parent, '_working_procedure_dialog', None) is dialog:
            parent._working_procedure_dialog = None
            parent._suppress_realtime_conflict_checks = prior
            if timer_active and timer is not None:
                try:
                    timer.start(max(0, timer_remaining))
                except RuntimeError:
                    pass  # Parent shutdown already destroyed its timer.
        dialog.deleteLater()

    dialog.finished.connect(finished)
    dialog.destroyed.connect(controller.close)
    dialog.setWindowModality(Qt.WindowModal)
    controller.open(review)
    dialog.open()
    return dialog
