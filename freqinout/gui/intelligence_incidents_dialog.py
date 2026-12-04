"""Review analyst-declared incidents and their retained source evidence."""
from __future__ import annotations

import json
import re
import threading
from shiboken6 import isValid
from copy import deepcopy
from datetime import datetime, timezone

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QPlainTextEdit,
    QPushButton, QScrollArea, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QHeaderView)

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import active_app_theme, button_style, button_height_for_font, control_height_for_font
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed


class _Bridge(QObject):
    done = Signal(str, int, object, object)


def _read_incidents(path, **kwargs):
    from freqinout.core.intelligence_incident_store import read_incident_review
    return read_incident_review(path, **kwargs)


def _read_items(path):
    from freqinout.core.message_intelligence_item_store import read_intelligence_review
    from freqinout.core.intelligence_analyst import read_analyst_review
    result=read_intelligence_review(path)
    rows=list(result.get('rows',()))
    for entry in read_analyst_review(path).get('entries',()):
        if entry.get('handling')=='public' and not entry.get('withdrawn'):
            rows.append({'item_id':'analyst:'+entry['entry_id'],'parent_id':'analyst:'+entry['entry_id'],
                         'from_call':'Reviewed local claim','text':entry.get('subject',''),
                         'context_kind':'Reviewed local claim'})
    result['rows']=tuple(rows)
    return result


def _save(path, **kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(path).submit_incident_review(**kwargs).result()


class IncidentReviewAction(QDialog):
    """Collect one explicit judgment, preserving text while evidence loads."""
    def __init__(self, owner, action):
        super().__init__(owner)
        self.setAttribute(Qt.WA_DeleteOnClose,True)
        retain_widget_until_destroyed(self)
        self.owner, self.action = owner, action
        self._detail = deepcopy(owner._detail or {})
        self._rows = deepcopy(owner._rows)
        self._selected = owner._selected
        self.evidence = None
        self.setWindowTitle(action.title() + ' incident review')
        self.resize(650, 500)
        layout = QVBoxLayout(self)
        self.notice = QLabel('Review the retained source before saving. Incident identity is your explicit judgment.')
        self.notice.setWordWrap(True); layout.addWidget(self.notice)
        form_widget=QWidget(); form=QFormLayout(form_widget)
        form_scroll=QScrollArea(); form_scroll.setWidgetResizable(True); form_scroll.setWidget(form_widget)
        layout.addWidget(form_scroll, 2)
        self.fields = {}
        def field(name, label, default=''):
            edit = QLineEdit(default); self.fields[name] = edit; form.addRow(label, edit)
        field('actor', 'Reviewer', owner.actor)
        field('reason', 'Review reason')
        self._initial_times = {}
        if action in ('create', 'split', 'identity'):
            state = self._detail.get('state', {}) if action == 'identity' else {}
            identity = state.get('identity', {})
            for name, label in [('label','Incident name'), ('hazard','Hazard'), ('place','Affected place'),
                                ('distinctive','Distinctive event detail'), ('event_start','Event start UTC (optional)'),
                                ('event_end','Event end UTC (optional)'), ('explicit_id','Official event ID (optional)'),
                                ('id_namespace','Issuing namespace (optional)')]:
                value=state.get('label','') if name=='label' else identity.get(name,'')
                if name in ('event_start','event_end'):
                    original=float(value or 0)
                    display=datetime.fromtimestamp(original,timezone.utc).isoformat(sep=' ').replace('+00:00','Z') if original else ''
                    self._initial_times[name]=(display,original)
                    value=display
                field(name,label,str(value or ''))
                if name in ('event_start','event_end'):
                    self.fields[name].setPlaceholderText('YYYY-MM-DD HH:MM[:SS[.fraction]] UTC')
            if action == 'identity':
                self.notice.setText('Edit the reviewed event identity. Saving clears prior resolution judgments and requires current sources.')
        if action in ('create','link','replace'):
            self.item_combo = QComboBox(); self.item_combo.addItem('Select a source item', '')
            for row in owner._item_rows:
                self.item_combo.addItem(f"{row.get('from_call','')} — {row.get('text','')[:100]} [{row.get('context_kind','unknown')}]", row['item_id'])
            form.addRow('Source item', self.item_combo)
            field('scope','Affected assertion / place')
            self.item_combo.currentIndexChanged.connect(self._load_item)
        if action == 'replace':
            self.unavailable_combo = QComboBox()
            for link in self._detail.get('unavailable_links',()):
                self.unavailable_combo.addItem('Unavailable source ' + link['key'][:12],link['key'])
            form.addRow('Replace unavailable link',self.unavailable_combo)
        if action in ('unlink','split','resolve'):
            self.member_combo = QComboBox()
            for member in self._detail.get('view',{}).get('members',[]):
                self.member_combo.addItem(f"{member['scope']} — {member['evidence']['text'][:90]}", member['key'])
            form.addRow('Linked source', self.member_combo)
        if action == 'merge':
            self.other_combo = QComboBox()
            for row in self._rows:
                if row['incident_id'] != self._selected:
                    self.other_combo.addItem(row['label'], row['incident_id'])
            form.addRow('Merge into selected incident from', self.other_combo)
        if action == 'status':
            self.choice = QComboBox(); self.choice.addItems(['unknown','active','quiet']); form.addRow('Status', self.choice)
        if action == 'standing':
            self.choice = QComboBox(); self.choice.addItem('No',False); self.choice.addItem('Yes',True); form.addRow('Standing',self.choice)
        if action == 'resolve':
            field('quote','Exact complete source clause')
            self.notice.setText('Use a complete source clause that identifies the scope. A known source event time is required.')
        self.source = QPlainTextEdit(); self.source.setReadOnly(True)
        self.source.setPlaceholderText('Selected retained source appears here as plain text.')
        if action == 'identity':
            visible=self._detail.get('view',{}).get('members',[])
            if visible: self.source.setPlainText(visible[0]['evidence']['text'])
        layout.addWidget(self.source, 1)
        if action in ('unlink','split','resolve'):
            self.member_combo.currentIndexChanged.connect(self._show_member); self._show_member()
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        if action=='resolve': self._show_member()
        self.buttons.accepted.connect(self._submit); self.buttons.rejected.connect(self.reject); layout.addWidget(self.buttons)

    def _show_member(self):
        key = self.member_combo.currentData()
        member = next((m for m in self._detail.get('view',{}).get('members',[]) if m['key']==key),None)
        self.source.setPlainText(member['evidence']['text'] if member else '')
        if self.action == 'resolve':
            stamp=member['evidence'].get('event_ts',0) if member else 0
            if stamp:
                self.notice.setText('Source event time: ' + datetime.fromtimestamp(stamp,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') + '. Use a complete source clause identifying the scope.')
            else:
                self.notice.setText('Source event time is unknown; scoped resolution is unavailable.')
            if hasattr(self,'buttons'): self.buttons.button(QDialogButtonBox.Save).setEnabled(bool(stamp))

    def _load_item(self):
        self.evidence = None; self.source.clear()
        self.owner._generation['item'] += 1
        item_id = self.item_combo.currentData()
        if item_id:
            self.notice.setText('Loading selected retained source…')
            self.owner._request_item(self, item_id)

    def item_loaded(self, result, error):
        if error:
            self.notice.setText(f'Source unavailable or changed: {error}'); return
        self.evidence = result['evidence']; self.source.setPlainText(self.evidence['text'])
        self.notice.setText(f"Context: {self.evidence['context']}; conflicted: {self.evidence['conflicted']}; complete: {self.evidence['body_complete']}")

    def _submit(self):
        from freqinout.core.intelligence_incidents import evidence_from_dict, new_member
        get = lambda k: self.fields[k].text().strip()
        def timestamp(name):
            value=get(name)
            initial=self._initial_times.get(name)
            if initial and value==initial[0]: return initial[1]
            if not value: return 0.0
            try:
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|\+00:00)?',value):
                    raise ValueError('Use an explicit UTC date and time')
                parsed=datetime.fromisoformat(value.replace('Z','+00:00'))
                if parsed.tzinfo is not None and parsed.utcoffset().total_seconds()!=0:
                    raise ValueError('Use a UTC date and time')
                return parsed.replace(tzinfo=timezone.utc).timestamp()
            except (ValueError,OverflowError,OSError):
                raise ValueError('Use UTC date and time as YYYY-MM-DD HH:MM[:SS[.fraction]]')
        try:
            actor,reason = get('actor'),get('reason')
            if not actor or not reason: raise ValueError('Reviewer and reason are required')
            action = self.action; payload = {}; expected = {}
            if action != 'create':
                state = self._detail['state']; expected[state['incident_id']] = state['revision']
            if action in ('create','split','identity'):
                payload.update(label=get('label'), identity={k: get(k) for k in ('hazard','place','distinctive','explicit_id','id_namespace')})
                payload['identity'].update(event_start=timestamp('event_start'),event_end=timestamp('event_end'))
            if action in ('create','link','replace'):
                if not self.evidence: raise ValueError('Select and load a source item')
                payload['members'] = [new_member(evidence_from_dict(self.evidence),get('scope'))]
                if action == 'replace':
                    old_key=self.unavailable_combo.currentData()
                    if not old_key: raise ValueError('Select an unavailable link to replace')
                    payload['keys']=[old_key]
            if action in ('unlink','split'):
                payload['keys'] = [self.member_combo.currentData()]
            if action == 'merge':
                other = self.other_combo.currentData()
                row = next((r for r in self._rows if r['incident_id']==other),None)
                if not row: raise ValueError('Select another incident')
                expected[other]=row['revision']; payload['target']=self._selected
            if action == 'status': payload['status'] = self.choice.currentText()
            if action == 'standing': payload['standing'] = self.choice.currentData()
            if action == 'resolve':
                key=self.member_combo.currentData()
                member=next(m for m in state['members'] if m['key']==key)
                event_ts=member['evidence'].get('event_ts',0)
                if not event_ts: raise ValueError('Source event time is unknown; resolution cannot be accepted')
                payload=dict(scope=member['scope'],evidence_key=key,quote=get('quote'),effective_ts=event_ts)
            self.buttons.button(QDialogButtonBox.Save).setEnabled(False)
            self.notice.setText('Saving review…')
            self.owner._save_action(action,expected,payload,actor,reason)
        except (ValueError, KeyError, StopIteration) as exc:
            self.notice.setText(str(exc))


class IntelligenceIncidentsDialog(QDialog):
    def __init__(self, db_path, parent=None, *, actor=''):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose,True)
        retain_widget_until_destroyed(self)
        self.db_path=str(db_path); self.actor=str(actor); self._rows=(); self._item_rows=()
        self._selected=''; self._detail=None; self._closed=False; self._closed_event=threading.Event(); self._saving=False
        self._generation={'list':0,'detail':0,'items':0,'item':0,'save':0}
        self._executor=DaemonSerialExecutor(thread_name_prefix='incident-review')
        self._write_executor=DaemonSerialExecutor(thread_name_prefix='incident-write')
        self._bridge=_Bridge(self); self._bridge.done.connect(self._completed,Qt.QueuedConnection)
        self.setWindowTitle('Review incidents'); self.resize(1000,700)
        layout=QVBoxLayout(self)
        self.status=QLabel('Loading incidents…'); self.status.setWordWrap(True); layout.addWidget(self.status)
        filters=QHBoxLayout(); filters.addWidget(QLabel('Topic'))
        self.topic=QComboBox(); self.topic.addItem('All topics'); self.topic.currentIndexChanged.connect(self._populate)
        filters.addWidget(self.topic,1); self.timeline=QPushButton('Timeline…'); self.timeline.clicked.connect(self._timeline); filters.addWidget(self.timeline)
        self.assessment=QPushButton('Assessment…'); self.assessment.clicked.connect(self._assessment); filters.addWidget(self.assessment)
        self.evidence_quality=QPushButton('Evidence quality…'); self.evidence_quality.clicked.connect(self._evidence_quality); filters.addWidget(self.evidence_quality)
        self.refresh=QPushButton('Refresh'); self.refresh.clicked.connect(self.reload); filters.addWidget(self.refresh)
        layout.addLayout(filters)
        splitter=QSplitter(Qt.Vertical); layout.addWidget(splitter,1)
        self.table=QTableWidget(0,4); self.table.setHorizontalHeaderLabels(['Incident','Topics','Status','Context'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows); self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header=self.table.horizontalHeader(); header.setSectionResizeMode(0,QHeaderView.Stretch)
        for col in (1,2,3): header.setSectionResizeMode(col,QHeaderView.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(control_height_for_font(self.table))
        self.table.horizontalHeader().setMinimumHeight(control_height_for_font(self.table))
        self.table.itemSelectionChanged.connect(self._select); splitter.addWidget(self.table)
        inspector=QWidget(); il=QVBoxLayout(inspector); self.context=QLabel('Select an incident to inspect its linked evidence.')
        self.context.setWordWrap(True); il.addWidget(self.context)
        self.members=QListWidget(); self.members.currentRowChanged.connect(self._show_member); il.addWidget(self.members)
        self.source=QPlainTextEdit(); self.source.setReadOnly(True); self.source.setPlaceholderText('Selected linked source')
        il.addWidget(self.source,2); splitter.addWidget(inspector); splitter.setSizes([300,300])
        actions=QHBoxLayout(); self.action=QComboBox()
        for label, action in [('Create incident','create'),('Edit incident details','identity'),('Link source','link'),('Replace unavailable link','replace'),('Unlink source','unlink'),('Split incident','split'),('Merge incidents','merge'),('Accept scoped resolution','resolve'),('Set status','status'),('Set standing','standing')]: self.action.addItem(label,action)
        actions.addWidget(self.action,1); self.action.setMinimumHeight(control_height_for_font(self.action))
        self.review=QPushButton('Review action…'); self.review.setMinimumHeight(button_height_for_font(self.review))
        self.review.setStyleSheet(button_style('primary',active_app_theme()))
        self.review.clicked.connect(self._review); actions.addWidget(self.review)
        close=QPushButton('Close'); close.clicked.connect(self.close); actions.addWidget(close); layout.addLayout(actions)
        self.reload()

    def _submit(self,kind,fn,*args,**kwargs):
        self._generation[kind]+=1; generation=self._generation[kind]
        executor=self._write_executor if kind=='save' else self._executor
        submit_gui_work(self,executor,fn,args,kwargs,kind,generation)

    def _publish_completion(self,*values):
        self._bridge.done.emit(*values)

    def reload(self):
        if self._closed: return
        self.status.setText('Loading incident and source indexes…')
        self._submit('list',_read_incidents,self.db_path)
        self._submit('items',_read_items,self.db_path)

    def _populate(self):
        if self._closed: return
        selected=self.topic.currentText(); self.table.blockSignals(True); self.table.setRowCount(0)
        selected_visible = False
        for row in self._rows:
            topics=row.get('topics',()) or ()
            if selected!='All topics' and selected not in topics: continue
            n=self.table.rowCount(); self.table.insertRow(n)
            for col,value in enumerate((row.get('label',''),', '.join(topics),row.get('status','unknown'),row.get('partition',''))):
                item=QTableWidgetItem(str(value)); item.setData(Qt.UserRole,row['incident_id']); self.table.setItem(n,col,item)
            if row['incident_id']==self._selected:
                self.table.selectRow(n); selected_visible = True
        self.table.blockSignals(False)
        if self._selected and not selected_visible:
            self._generation['detail'] += 1
            self._selected = ''; self._detail = None
            self.members.clear(); self.source.clear()
            self.context.setText('Select a visible incident to inspect its linked evidence.')
            self.status.setText('The previous incident is outside this topic filter. Select a visible incident.')

    def _select(self):
        if self._closed: return
        rows=self.table.selectionModel().selectedRows(); self._generation['detail']+=1
        self._detail=None; self.members.clear(); self.source.clear()
        self._selected=self.table.item(rows[0].row(),0).data(Qt.UserRole) if rows else ''
        if self._selected:
            self.context.setText('Loading linked evidence…'); self._submit('detail',_read_incidents,self.db_path,incident_id=self._selected)

    def _show_member(self,index):
        if self._closed: return
        members=(self._detail or {}).get('view',{}).get('members',[])
        self.source.setPlainText(members[index]['evidence']['text'] if 0<=index<len(members) else '')

    def _assessment(self):
        if not self._detail or not self._selected:
            self.status.setText('Select a loaded incident to review its assessment.'); return
        from freqinout.gui.intelligence_analyst_dialog import IntelligenceAnalystDialog
        self._assessment_dialog=IntelligenceAnalystDialog(self.db_path,self,incident_id=self._selected,actor=self.actor)
        self._assessment_dialog.open()

    def _evidence_quality(self):
        if not self._detail or not self._selected:
            self.status.setText('Select a loaded incident to review evidence quality.'); return
        from freqinout.gui.intelligence_evidence_quality_dialog import IntelligenceEvidenceQualityDialog
        groups={m['evidence'].get('group_name','') for m in self._detail.get('view',{}).get('members',())}
        self._quality_dialog=IntelligenceEvidenceQualityDialog(self.db_path,self._selected,groups,self,actor=self.actor)
        self._quality_dialog.open()

    def _timeline(self):
        if not self._detail:
            self.status.setText('Select a loaded incident to view its timeline.'); return
        def stamp(value):
            try: return datetime.fromtimestamp(float(value),timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') if value else 'unknown'
            except (ValueError,OverflowError,OSError): return 'unknown'
        lines=['Current visible evidence']
        for member in self._detail.get('view',{}).get('members',[]):
            evidence=member['evidence']
            lines.append(f"{member['scope']} — event time {stamp(evidence.get('event_ts'))}; received metadata {stamp(evidence.get('received_ts'))} (acquisition unproven).")
        lines.append(f"Unavailable or changed links: {len(self._detail.get('unavailable_links',()))}")
        lines.extend(('', 'Analyst review history'))
        for item in self._detail.get('history',()):
            lines.append(f"{stamp(item.get('recorded_ts'))} — {item.get('action','')} — {item.get('actor','')}: {item.get('reason','')}")
        dialog=QDialog(self); dialog.setWindowTitle('Incident timeline'); dialog.resize(700,500)
        layout=QVBoxLayout(dialog); text=QPlainTextEdit(); text.setReadOnly(True); text.setPlainText('\n'.join(lines)); layout.addWidget(text)
        close=QDialogButtonBox(QDialogButtonBox.Close); close.rejected.connect(dialog.reject); layout.addWidget(close)
        self._timeline_dialog=dialog; self._timeline_text=text; dialog.open()

    def _review(self):
        action=self.action.currentData()
        if self._saving or (action!='create' and not self._detail):
            self.status.setText('Select a loaded incident and wait for any save to finish.'); return
        if action=='replace' and not self._detail.get('unavailable_links'):
            self.status.setText('This incident has no unavailable links to replace.'); return
        dialog=IncidentReviewAction(self,action); self._action_dialog=dialog; dialog.open()

    def _request_item(self,dialog,item_id):
        self._item_dialog=dialog; self._submit('item',_read_incidents,self.db_path,item_id=item_id)

    def _save_action(self,action,expected,payload,actor,reason):
        self._saving=True; self.review.setEnabled(False); self.status.setText('Saving incident review…')
        self._submit('save',_save,self.db_path,action=action,expected=expected,payload=payload,actor=actor,reason=reason)

    def _completed(self,kind,generation,value,error):
        if self._closed or generation!=self._generation[kind]: return
        if kind=='save':
            self._saving=False; self.review.setEnabled(True)
            dialog=getattr(self,'_action_dialog',None)
            if dialog and isValid(dialog) and dialog.isVisible():
                dialog.buttons.button(QDialogButtonBox.Save).setEnabled(True)
                if error: dialog.notice.setText(f'Unable to save: {error}')
                else: dialog.accept()
        if kind=='item':
            dialog=getattr(self,'_item_dialog',None)
            if dialog and isValid(dialog) and dialog.isVisible(): dialog.item_loaded(value,error)
            return
        if error:
            self.status.setText(f'Unable to {"save" if kind=="save" else "load"}: {error}'); return
        if kind=='items': self._item_rows=tuple(value.get('rows',())); return
        if kind=='list':
            rows=[]
            for row in value.get('rows',()):
                row=dict(row); topics=row.get('topics',())
                if isinstance(topics,str):
                    try: topics=json.loads(topics)
                    except ValueError: topics=()
                row['topics']=topics if isinstance(topics,(list,tuple)) else ()
                rows.append(row)
            self._rows=tuple(rows); old=self.topic.currentText(); self.topic.blockSignals(True)
            self.topic.clear(); self.topic.addItem('All topics')
            for topic in sorted({t for r in self._rows for t in (r.get('topics',()) or ())}): self.topic.addItem(topic)
            index=self.topic.findText(old); self.topic.setCurrentIndex(max(0,index)); self.topic.blockSignals(False)
            if self._selected and not any(row['incident_id']==self._selected for row in self._rows):
                self._generation['detail']+=1
                self._selected=''; self._detail=None; self.members.clear(); self.source.clear()
                self.context.setText('Select a visible incident to inspect its linked evidence.')
            self._populate(); self.status.setText(f'{len(self._rows)} incidents available; select one to inspect.')
            if self._selected: self._submit('detail',_read_incidents,self.db_path,incident_id=self._selected)
        elif kind=='detail':
            self._detail=value; view=value['view']; self.members.clear()
            available={m['key'] for m in view['members']}
            for m in view['members']:
                self.members.addItem(f"{m['scope']} — {m['evidence']['context']}" + ('' if m['key'] in available else ' — unavailable / changed'))
            for link in value.get('unavailable_links',()):
                self.members.addItem('Unavailable or changed source — ' + link['key'][:12])
            identity=view['identity']; self.context.setText(f"{identity['hazard']} — {identity['place']} | {view['status']} | "
                f"{'Stale or time unknown' if view['stale'] else 'Current'} | {view['unavailable_members']} unavailable | "
                f"{'Standing' if view['standing'] else 'Not standing'} | {view['partition']}")
            if self.members.count(): self.members.setCurrentRow(0)
        elif kind=='save':
            changed=value.get('incidents',())
            current=next((state for state in reversed(changed) if not state.get('superseded_by')),None)
            if current: self._selected=current['incident_id']
            self.reload()

    def closeEvent(self,event):
        cancel_gui_completions(self)
        self._closed=True; self._closed_event.set()
        self._executor.shutdown(wait=False,cancel_futures=True); self._write_executor.shutdown(wait=False,cancel_futures=True)
        super().closeEvent(event)
