"""Compact software task saves: detached worker snapshots and field-only ACK."""
from copy import deepcopy
from PySide6.QtCore import QObject, Slot
from freqinout.gui.operator_configuration_job import OperatorConfigurationJob
from freqinout.gui.software_administration_editor import SOFTWARE_EDITOR_TASKS
from freqinout.core.software_administration_persistence import _read, _write, _PROFILE_COLUMNS


def task_fields(family, task):
    definition = SOFTWARE_EDITOR_TASKS.get(family, {}).get(task)
    return tuple(field.key for field in definition.fields if field.kind != 'readonly') if definition else ()


class SoftwareTaskSaves(QObject):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.job = None

    def edited(self, radio_id):
        if radio_id not in self.tab._software_task_bases:
            profile = self.tab._device_profile_by_id(radio_id)
            self.tab._software_task_bases[radio_id] = {
                'profile':deepcopy(profile),
                'state':deepcopy(self.tab._software_saved_editor_values(radio_id))}

    def dirty(self, family, radio, task):
        profile = self.tab._device_profile_by_id(radio) or {}
        saved = self.tab._software_saved_editor_values(radio)
        draft = self.tab._software_editor_state(radio)
        return any(_read(saved,key) != _read(draft,key) for key in task_fields(family,task))

    def save(self, family, radio, task):
        fields = task_fields(family, task)
        if not fields or not radio:
            return
        section = f'software_task:{radio}:{family}:{task}'
        if section in self.tab._section_saves.retaining_sections:
            self.notice('Finishing this task’s draft Save. Newer edits remain available.')
            return
        if self.job is not None:
            self.notice('A software task Save is finishing. Your other edits remain on screen.')
            return
        if not self.tab._confirm_shared_software_save(family, radio):
            return
        self.edited(radio)
        baseline = self.tab._software_task_bases[radio]
        proposed = {'_source_profile_id':radio}
        draft = self.tab._software_editor_state(radio)
        for key in fields:
            present, value = _read(draft,key)
            if present:
                _write(proposed,key,value)
        payload = {'family':family,'radio_id':radio,'task':task,
                   'base':deepcopy(baseline['state']), 'profile':deepcopy(baseline['profile']), 'proposed':proposed}
        self.request = deepcopy(payload)
        self.job = OperatorConfigurationJob(self.tab.multi_radio_store.db_path,payload,action='software_task_save')
        self.job.result_ready.connect(self.saved)
        self.notice('Saving this software task…')
        self.job.start()

    def notice(self, message):
        self.tab.settings_action_feedback_label.setText(message)

    @Slot(object)
    def saved(self, response):
        if self.job is None or response.get('job_token') != self.job.token:
            return
        p, self.job = self.request, None
        family, radio, task = p['family'],p['radio_id'],p['task']
        section = f'software_task:{radio}:{family}:{task}'
        if response.get('error'):
            if response.get('incomplete'):
                captured = {key:_read(p['proposed'],key) for key in task_fields(family,task)}
                def signature():
                    current = self.tab._software_editor_state(radio)
                    return {key:_read(current,key) for key in task_fields(family,task)}
                if signature() == captured:
                    self.tab._section_saves.retain_incomplete(section, response['error'], signature=signature)
                else:
                    self.notice('The earlier task was incomplete. Newer edits are preserved; Save again to review them.')
            else:
                self.notice('Software task not saved: '+response['error']+' Your edits remain available.')
            return
        saved = response['profile']
        self.tab._replace_cached_device_profile(saved)
        state = self.tab._radio_software_state_from_profile(saved)
        draft = deepcopy(self.tab._software_editor_state(radio))
        baseline = self.tab._software_task_bases[radio]
        for key in task_fields(family, task):
            present, value = _read(state,key)
            if not present:
                continue
            _write(baseline['state'],key,value)
            column = _PROFILE_COLUMNS.get(key,key)
            if column in saved:
                baseline['profile'][column] = deepcopy(saved[column])
            if _read(draft,key) == _read(p['proposed'],key):
                _write(draft,key,value)
        self.tab._software_radio_drafts[radio] = draft
        self.tab._settings_section_drafts.pop(section,None)
        if not self.tab._software_family_has_unsaved_values(radio,family):
            self.tab._software_dirty_families.discard((radio,family))
        if not any(ident==radio for ident,_ in self.tab._software_dirty_families):
            self.tab._software_radio_drafts.pop(radio,None)
            self.tab._software_task_bases.pop(radio,None)
        for (f,r,t), editor in self.tab._software_task_editors.items():
            if f==family and r==radio:
                editor.set_state(self.tab._software_editor_state(radio),dirty=self.dirty(f,r,t))
        self.tab._sync_software_dirty_ui()
        self.tab._emit_device_profiles_changed()
        self.tab._workspace_drafts.checkpoint()
        self.notice('Software task saved. Other unfinished tasks are preserved.')
