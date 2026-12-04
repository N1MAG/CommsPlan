"""Worker-owned file review and inactive import, shared by both SOP GUI routes."""
from __future__ import annotations

import os
from html import escape
from pathlib import Path
import tempfile

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QFileDialog, QDialog

from freqinout.core import sop_import_service as service
from freqinout.gui.source_save_worker import SourceSaveWorker

def _error_text(error, action):
    if isinstance(error, service.CatalogError): return str(error)
    return f'Could not {action}. Your existing procedures and current review are unchanged.'



def _write_bundle(path, wire):
    checked = service.preview_import(wire)
    target = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=target.parent,
                                         prefix='.sop-share-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(checked.document_json + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None and temporary.exists(): temporary.unlink()
    return str(target)


class SOPImportWorkflow(QObject):
    """Single flight with one replaceable pending read; commits never implicit."""
    def __init__(self, dialog, db_path):
        super().__init__(dialog)
        self.dialog, self.db_path = dialog, str(db_path)
        self.worker = SourceSaveWorker(self)
        self.generation = 0
        self.pending = None
        self.review = None
        self.committing = False
        self.closed = False
        dialog.foundation_requested.connect(self.foundation)
        dialog.save_requested.connect(self.save)
        dialog.export_requested.connect(self.export)
        dialog.draft_selected.connect(self.load)
        dialog.finished.connect(self.close)

    def close(self, *_):
        self.closed = True
        self.generation += 1
        self.pending = None
        self.worker.close()

    def request(self, function, args, kind):
        if self.closed or self.committing: return
        self.generation += 1
        self.pending = (self.generation,function,args,kind)
        self.dialog.set_loading('Loading procedure content…')
        self._drain()

    def _drain(self):
        if self.closed or self.worker.busy or self.pending is None: return
        generation, function, args, kind = self.pending
        self.pending = None
        def done(result, error):
            if self.closed: return
            if generation == self.generation:
                if error is not None:
                    self.dialog.set_loading(_error_text(error,'read this procedure package'))
                    self.dialog.status_label.setToolTip('<p>' + escape(str(error)) + '</p>')
                elif kind == 'list':
                    self.dialog.set_drafts(result)
                    if result: self.dialog.draft_combo.setCurrentIndex(1)
                    else: self.dialog.set_loading('No imported drafts are saved. Choose Import JSON or SOP templates to begin.')
                else:
                    self.review = result
                    self.dialog.set_review(result.document(), readonly=kind == 'saved',
                        status='Inactive draft · local bindings need review.' if kind == 'saved' else '')
            self._drain()
        self.worker.submit(function,args,done)

    def open_file(self, path):
        self.request(service.read_import_file,(str(path),),'review')

    def open_saved(self):
        self.request(service.list_drafts,(self.db_path,),'list')

    def load(self, draft_id):
        self.request(service.load_draft,(self.db_path,str(draft_id)),'saved')

    def save(self):
        if self.closed or self.worker.busy or self.review is None or self.committing: return
        reviewed = self.review
        self.committing = True
        self.dialog.set_busy(True)
        self.dialog.status_label.setText('Saving inactive drafts…')
        def done(result, error):
            if self.closed: return
            self.committing = False
            self.dialog.set_busy(False)
            if error is not None:
                self.dialog.status_label.setText(_error_text(error,'save inactive drafts'))
                self.dialog.status_label.setToolTip('<p>' + escape(str(error)) + '</p>')
            else:
                self.dialog.set_review(reviewed.document(), readonly=True,
                    status='Already imported · existing drafts unchanged.' if result['already_imported'] else 'Inactive drafts saved · existing procedures unchanged.')
        self.worker.submit(service.commit_import,(self.db_path,reviewed),done)

    def foundation(self):
        if self.closed or self.worker.busy or self.review is None or self.committing:
            return
        from freqinout.gui.sop_procedure_workflow import open_library
        owner = self.dialog.parent()
        if owner is not None and hasattr(owner, 'manager'):
            open_library(self.dialog, review=self.review, db_path=owner.manager.db_path)

    def export(self):
        if self.closed or self.worker.busy or self.review is None or self.committing: return
        path, _ = QFileDialog.getSaveFileName(self.dialog,'Export procedure package','','JSON files (*.json)')
        if not path: return
        self.committing = True
        self.dialog.set_busy(True)
        self.dialog.status_label.setText('Exporting procedure package…')
        def done(result,error):
            if self.closed: return
            self.committing = False
            self.dialog.set_busy(False)
            self.dialog.status_label.setText(_error_text(error,'export the procedure package') if error else 'Procedure package exported.')
        self.worker.submit(_write_bundle,(path,self.review.document_json),done)


def open_import(parent, *, path=None, saved=False):
    if path is None and not saved:
        path, _ = QFileDialog.getOpenFileName(parent,'Import SOP','','JSON files (*.json)')
        if not path: return
    from freqinout.gui.sop_package_review import SOPPackageReview
    dialog = SOPPackageReview(parent)
    controller = SOPImportWorkflow(dialog,parent.manager.db_path)
    if saved: controller.open_saved()
    else: controller.open_file(path)
    timer = getattr(parent, '_realtime_conflict_timer', None)
    timer_active = bool(timer is not None and timer.isActive())
    timer_remaining = timer.remainingTime() if timer_active else -1
    if timer is not None: timer.stop()
    suppressed = getattr(parent, '_suppress_realtime_conflict_checks', False)
    parent._suppress_realtime_conflict_checks = True
    try:
        dialog.exec()
    finally:
        parent._suppress_realtime_conflict_checks = suppressed
        if timer_active and timer is not None:
            timer.start(max(0, timer_remaining))
        controller.close()
        dialog.deleteLater()


def open_templates(parent):
    open_import(parent,path=Path(__file__).resolve().parents[1]/'data'/'magnet_sop_content.json')
