"""Explicit reminder adoption review; never part of saving procedure wording."""
from copy import deepcopy
import uuid

from PySide6.QtWidgets import QInputDialog, QMessageBox
from PySide6.QtCore import Qt

from freqinout.core import sop_adoption_store as owners
from freqinout.core import sop_adoption_condition as work
from freqinout.core import sop_condition_review_service as conditions
from freqinout.core import sop_condition_admission as admission
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.sop_import_workflow import _error_text


def _review(db, settings, model, procedure_id):
    with admission._connection(db,settings) as (conn,identity):
        reviewed=owners._review(conn,model['entry_id'],procedure_id,model['revision'])
        owner=owners._owner(conn,reviewed['category']) if owners._schema(conn) else None
    actor=conditions.metadata(db,settings)['actor']
    return dict(reviewed=reviewed,actor=actor,profile_identity=identity,
                owner=dict(name=owner['name'],revision=owner['revision'],adoption_id=owner['adoption_id']) if owner else None)


def _commit(db, settings, reviewed, operation, actor, reason, request_id, profile_identity):
    if operation=='adopt':
        return work.adopt(db,settings,reviewed,request_id=request_id,actor=actor,reason=reason,
                          expected_profile_identity=profile_identity)
    if operation=='deactivate':
        return work.deactivate(db,settings,reviewed['category'],expected_adoption_id=reviewed['expected_owner_id'],
            request_id=request_id,actor=actor,reason=reason,expected_profile_identity=profile_identity)
    raise ValueError('Choose a reviewed reminder action.')


class SOPAdoptionWorkflow:
    def __init__(self, dialog, db_path, settings_db_path, *, authoring):
        self.dialog,self.db,self.settings=dialog,str(db_path),str(settings_db_path)
        self.authoring=authoring
        self.worker=SourceSaveWorker(dialog,isolated=True)
        self.closed=False
        dialog.adoption_requested.connect(self.review)
        dialog.finished.connect(self.close)
        dialog.destroyed.connect(self.close)
        dialog.set_adoption_available(True)

    def close(self,*_):
        self.closed=True
        self.worker.close()

    def review(self):
        if self.closed or self.worker.busy or self.authoring.worker.busy or self.authoring.committing:
            return
        view=self.dialog
        model=view.model(); procedure=view.selected_procedure_id()
        if not view.can_review_adoption() or not model or not procedure:
            view.set_status('Save the working revision and select a procedure before adoption review.')
            return
        model=deepcopy(model)
        view.set_busy(True);view.set_status('Reviewing reminder ownership and local setup…')
        def done(result,error):
            if self.closed:return
            view.set_busy(False)
            if error:
                view.set_status(_error_text(error,'review reminder adoption'));return
            if view.model()!=model or view.selected_procedure_id()!=procedure or not view.can_review_adoption():
                view.set_status('Procedure changed. Review its latest saved revision.');return
            self.confirm(result)
        self.worker.submit(_review,(self.db,self.settings,model,procedure),done)

    def confirm(self,result):
        view=self.dialog;reviewed=deepcopy(result['reviewed'])
        box=QMessageBox(view)
        box.setTextFormat(Qt.PlainText)
        box.setWindowTitle('Review reminder adoption')
        box.setText(f"{reviewed['name']} · {reviewed['category']} · saved revision {reviewed['revision']}")
        blockers=list(reviewed['blockers'])
        current=result.get('owner')
        owner_text=('Current '+reviewed['category']+' reminder owner: '+str(current['name'])+' · revision '+str(current['revision'])+'.\n\n') if current else ''
        legacy_text=('Active legacy owners: '+', '.join(str(row['name']) for row in reviewed.get('legacy_owners',[]))+'.\n\n') if reviewed.get('legacy_owners') else ''
        if reviewed.get('legacy_owners_truncated'):
            legacy_text += 'Additional active legacy owners are omitted. Review the complete list in SOP Builder.\n\n'
        box.setInformativeText(('\n'.join(blockers)+'\n\n' if blockers else '')+
            owner_text+legacy_text+
            'Adoption uses this saved revision and local setup for reminder guidance only. '
            'It does not tune a radio or send traffic. Conditional guidance stays Unknown without current source authority. '
            'Adoption records the current condition as a baseline; it does not create a past entry task.')
        box.setDetailedText('\n\n'.join(str(row['title'])+': '+('; '.join(row['reasons']) if row['reasons'] else 'Reminder guidance ready for scheduling.')
            for row in reviewed['action_setup']) or 'No actions match the selected local responsibility.')
        adopt=box.addButton('Adopt reminder-only',QMessageBox.AcceptRole) if not blockers else None
        deactivate=box.addButton('Deactivate current procedure',QMessageBox.DestructiveRole) if current and reviewed.get('expected_owner_id')==current['adoption_id'] else None
        cancel=box.addButton(QMessageBox.Cancel);box.setDefaultButton(cancel)
        box.exec()
        selected=box.clickedButton()
        operation='adopt' if adopt is not None and selected is adopt else 'deactivate' if deactivate is not None and selected is deactivate else None
        if operation is None:return
        actor=str(result.get('actor') or '').strip()
        if not actor:
            actor,ok=QInputDialog.getText(view,'Reminder review','Reviewer')
            if not ok or not actor.strip():return
        reason,ok=QInputDialog.getText(view,'Reminder review','Reason for '+('adoption' if operation=='adopt' else 'deactivation'))
        if not ok or not reason.strip():return
        self.commit(reviewed,operation,actor.strip(),reason.strip(),result['profile_identity'])

    def commit(self,reviewed,operation,actor,reason,profile_identity):
        if self.closed or self.worker.busy or self.authoring.worker.busy or self.authoring.committing:return
        view=self.dialog
        self.authoring.committing=True
        view.set_busy(True);view.set_status('Recording reviewed reminder '+('adoption…' if operation=='adopt' else 'deactivation…'))
        def done(result,error):
            if self.closed:return
            self.authoring.committing=False;view.set_busy(False)
            if error:view.set_status(_error_text(error,'record reminder '+operation))
            else:view.set_status(('Adopted reminder-only revision '+str(result['revision'])+'. Current conditions form the entry baseline; future qualified transitions can create reminders.'
                if operation=='adopt' else 'Reminder procedure deactivated. Its saved wording and history were retained.')+' No radio changes or traffic sent.')
        self.worker.submit(_commit,(self.db,self.settings,deepcopy(reviewed),operation,actor,reason,str(uuid.uuid4()),deepcopy(profile_identity)),done)
