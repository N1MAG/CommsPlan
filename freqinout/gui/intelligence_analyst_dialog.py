"""Explicit local source-entry and incident-assessment review."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFormLayout, QHeaderView, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from freqinout.core.message_intelligence import TOPIC_TAXONOMY
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import active_app_theme, button_style
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed


class _Bridge(QObject):
    done=Signal(str,int,object,object)


def _read(path,entry_id='',incident_id=''):
    from freqinout.core.intelligence_analyst import read_analyst_review
    result=read_analyst_review(path,entry_id=entry_id,incident_id=incident_id)
    if incident_id:
        from freqinout.core.intelligence_incident_store import read_incident_review
        incident=read_incident_review(path,incident_id=incident_id)
        if result.get('schema_available',True) and incident.get('state',{}).get('revision')!=result.get('incident_revision'):
            raise ValueError('Incident changed while loading; reload source evidence')
        result['incident_sources']=incident.get('view',{}).get('members',())
        visible_keys={member['key'] for member in result['incident_sources']}
        assessment=result.get('assessment') or {}
        accepted=assessment.get('accepted') or {}
        if accepted and not set(accepted.get('evidence_keys',())) <= visible_keys:
            assessment.update(accepted=None,stale=True,unavailable=True)
        proposal=result.get('proposal') or {}
        if proposal and not set(proposal.get('evidence_keys',())) <= visible_keys:
            result['proposal']=None;result['proposal_unavailable']=True
    return result


def _read_revision(path,revision,entry_id,incident_id):
    from freqinout.core.intelligence_analyst import read_analyst_revision
    return read_analyst_revision(path,revision=revision,entry_id=entry_id,incident_id=incident_id)


def _save(path,mode,**kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    writer=get_projection_writer(path)
    return (writer.submit_entry_review(**kwargs) if mode=='entry' else writer.submit_assessment_review(**kwargs)).result()


class IntelligenceAnalystDialog(QDialog):
    def __init__(self,db_path,parent=None,*,incident_id='',actor=''):
        super().__init__(parent);self.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(self)
        self.db_path=str(db_path);self.incident_id=str(incident_id);self.mode='assessment' if incident_id else 'entry'
        self._reading=False;self._source_link=None;self._pending_source_draft=None;self._closed=False;self._loading=False;self._dirty=False;self._content_dirty=False;self._saving=False;self._generation={'read':0,'save':0,'audit':0}
        self._selected='';self._entry=None;self._review={};self._initial_time=('',0.0)
        self._reader=DaemonSerialExecutor(thread_name_prefix='analyst-read');self._writer=DaemonSerialExecutor(thread_name_prefix='analyst-write')
        self._bridge=_Bridge(self);self._bridge.done.connect(self._done,Qt.QueuedConnection)
        self.setWindowTitle('Review analyst entries' if self.mode=='entry' else 'Review incident assessment');self.resize(1000,700)
        outer=QVBoxLayout(self);self.status=QLabel('Loading review…');self.status.setTextFormat(Qt.PlainText);self.status.setWordWrap(True);outer.addWidget(self.status)
        self.splitter=QSplitter(Qt.Vertical);outer.addWidget(self.splitter,1)
        if self.mode=='entry':
            self.table=QTableWidget(0,3);self.table.setHorizontalHeaderLabels(['Entry','Handling','State'])
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows);self.table.setSelectionMode(QAbstractItemView.SingleSelection)
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            header=self.table.horizontalHeader();header.setSectionResizeMode(0,QHeaderView.Stretch)
            header.setSectionResizeMode(1,QHeaderView.ResizeToContents);header.setSectionResizeMode(2,QHeaderView.ResizeToContents)
            self.table.itemSelectionChanged.connect(self._selection);self.splitter.addWidget(self.table)
        else:
            source_panel=QWidget();source_layout=QVBoxLayout(source_panel);source_layout.setContentsMargins(0,0,0,0)
            source_layout.addWidget(QLabel('Current linked source evidence — separate from assessment'))
            self.sources=QPlainTextEdit();self.sources.setReadOnly(True);self.sources.setPlaceholderText('Current visible incident source evidence')
            source_layout.addWidget(self.sources);self.splitter.addWidget(source_panel)
        content=QWidget();form=QFormLayout(content);self.fields={}
        self.actor=QLineEdit(str(actor));self.reason=QLineEdit();form.addRow('Reviewer',self.actor);form.addRow('Review reason',self.reason)
        if self.mode=='entry':
            self._line(form,'subject','Source subject');self._text(form,'body','Source claim (not assessment)')
            self.topics=QListWidget();self.topics.setSelectionMode(QAbstractItemView.MultiSelection)
            for topic in TOPIC_TAXONOMY:self.topics.addItem(QListWidgetItem(topic))
            self.topics.setMaximumHeight(self.topics.fontMetrics().lineSpacing()*5+20);form.addRow('Existing topics',self.topics)
            self.origin=self._combo(form,'Origin',[('Firsthand','firsthand'),('Relayed','relayed'),('Manual official attribution','manual_official')])
            self._line(form,'attribution','Source attribution');self._line(form,'place','Event place (optional)')
            self._line(form,'event_ts','Event time UTC (blank unknown)');self.fields['event_ts'].setPlaceholderText('YYYY-MM-DD HH:MM[:SS[.fraction]]')
            self.context=self._combo(form,'Traffic context',[('Unknown','unknown'),('Real','real'),('Exercise','exercise'),('Test/control','test')])
            self._line(form,'exercise_id','Exercise identifier (optional)')
        else:
            for name,label in [('bluf','Assessment BLUF'),('trend','Trend'),('agreement_conflicts','Agreement / conflicts'),('gaps','Information gaps'),('guidance','Guidance')]:self._text(form,name,label)
        self.handling=self._combo(form,'Handling',[('Private — local review only','private'),('Group — restricted','group'),('Public','public')]);self._line(form,'group','Handling group (if group)')
        self.scroll=QScrollArea();self.scroll.setWidgetResizable(True);self.scroll.setWidget(content);self.splitter.addWidget(self.scroll);self.splitter.setSizes([200,440])
        self._notice_base='Source entries and analyst judgments remain separate. Save does not authorize publication or routing.'
        self.notice=QLabel(self._notice_base)
        self.notice.setWordWrap(True);outer.addWidget(self.notice)
        actions=QHBoxLayout();self.new=QPushButton('New entry');self.new.clicked.connect(self.new_entry);self.new.setVisible(self.mode=='entry');actions.addWidget(self.new)
        self.reload_button=QPushButton('Reload');self.reload_button.clicked.connect(self.reload);actions.addWidget(self.reload_button)
        self.history=QPushButton('History…');self.history.clicked.connect(self._history);actions.addWidget(self.history)
        self.withdraw=QPushButton('Withdraw…');self.withdraw.clicked.connect(self.withdraw_review);actions.addWidget(self.withdraw)
        self.accept=QPushButton('Accept proposal…');self.accept.clicked.connect(self.accept_proposal);self.accept.setVisible(self.mode=='assessment');actions.addWidget(self.accept)
        actions.addStretch(1);self.save=QPushButton('Save reviewed entry' if self.mode=='entry' else 'Save proposal')
        self.save.setStyleSheet(button_style('primary',active_app_theme()));self.save.clicked.connect(self.save_review);actions.addWidget(self.save)
        close=QPushButton('Close');close.clicked.connect(self.close);actions.addWidget(close);outer.addLayout(actions)
        self.actor.textChanged.connect(self._changed_review);self.reason.textChanged.connect(self._changed_review)
        self.handling.currentIndexChanged.connect(self._changed)
        if self.mode=='entry':self.topics.itemSelectionChanged.connect(self._changed);self.origin.currentIndexChanged.connect(self._changed);self.context.currentIndexChanged.connect(self._changed)
        self._update_notice()
        self.reload()

    def _update_notice(self):
        group=self.fields['group'].text().strip()
        scope=str(self.handling.currentData() or 'private')
        if scope=='group' and group:scope+=' ('+group+')'
        self.notice.setText('Handling: '+scope+'. '+self._notice_base)

    def _line(self,form,name,label):
        w=QLineEdit();self.fields[name]=w;w.textChanged.connect(self._changed);form.addRow(label,w)
    def _text(self,form,name,label):
        w=QPlainTextEdit();w.setMaximumHeight(w.fontMetrics().lineSpacing()*5+24);self.fields[name]=w;w.textChanged.connect(self._changed);form.addRow(label,w)
    def _combo(self,form,label,options):
        w=QComboBox()
        for text,value in options:w.addItem(text,value)
        form.addRow(label,w);return w
    def _changed(self,*_):
        if not self._loading:
            self._dirty=True;self._content_dirty=True
            if hasattr(self,'notice'):self._update_notice()
    def _changed_review(self,*_):
        if not self._loading:self._dirty=True
    def _set_busy(self,busy):
        self.scroll.setEnabled(not busy)
        for widget in (self.new,self.reload_button,self.history,self.withdraw,self.accept,self.save):widget.setEnabled(not busy)
        if self.mode=='entry':self.table.setEnabled(not busy)
    def _submit(self,kind,fn,*args,**kwargs):
        if kind=='read':self._reading=True;self._set_busy(True);self._generation['audit']+=1
        self._generation[kind]+=1
        submit_gui_work(self,self._writer if kind=='save' else self._reader,fn,args,kwargs,kind,self._generation[kind])
    def _publish_completion(self,*values):self._bridge.done.emit(*values)
    def _can_replace(self):
        if not self._dirty:return True
        return QMessageBox.question(self,'Discard unsaved edits?','Discard the current unsaved review?',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)==QMessageBox.Yes
    def reload(self):
        if self._closed or self._saving or not self._can_replace():return
        self._dirty=False;self.status.setText('Loading review…');self._submit('read',_read,self.db_path,self._selected,self.incident_id)
    def _selection(self):
        if self._closed or self._loading:return
        rows=self.table.selectionModel().selectedRows()
        if not rows:return
        key=self.table.item(rows[0].row(),0).data(Qt.UserRole)
        if key==self._selected:return
        if not self._can_replace():
            self._loading=True
            for i in range(self.table.rowCount()):
                if self.table.item(i,0).data(Qt.UserRole)==self._selected:self.table.selectRow(i);break
            self._loading=False;return
        self._selected=key;self._dirty=False;self._submit('read',_read,self.db_path,key,'')
    def new_entry(self):
        if self._saving or not self._can_replace():return
        self._selected='';self._entry=None;self._install_entry(None);self.table.clearSelection();self._dirty=False;self.scroll.setEnabled(True)
    def prefill_received_source(self, source):
        from freqinout.core.intelligence_collection import analyst_source_draft
        if self.mode != 'entry' or self._saving or not self._can_replace():
            return False
        self._pending_source_draft = analyst_source_draft(source)
        if not self._reading:
            self._apply_source_draft()
        return True

    def _apply_source_draft(self):
        if self._pending_source_draft is None:
            return
        draft = self._pending_source_draft; self._pending_source_draft = None
        self._loading = True; self.table.clearSelection(); self._loading = False
        self._selected = ''; self._install_entry(draft); self._entry = None
        self.scroll.setEnabled(True)
        self.withdraw.setEnabled(False); self._dirty = True; self._content_dirty = True
        self.status.setText('Received source copied into a private, relayed draft. Review attribution, handling and reason before saving.')

    def _install_entry(self,entry):
        self._loading=True;self._entry=entry
        self._source_link=(entry or {}).get('source_link')
        value=entry or {};self.reason.clear()
        for name,w in self.fields.items():
            v=value.get(name,'')
            if name=='event_ts':
                ts=float(v or 0);v=datetime.fromtimestamp(ts,timezone.utc).isoformat(sep=' ').replace('+00:00','Z') if ts else '';self._initial_time=(v,ts)
            if isinstance(w,QPlainTextEdit):w.setPlainText(str(v or ''))
            else:w.setText(str(v or ''))
        for combo,key,default in ((self.handling,'handling','private'),(self.origin,'origin','firsthand')):
            combo.setCurrentIndex(max(0,combo.findData(value.get(key,default))))
        context=value.get('context',{}) or {};self.context.setCurrentIndex(max(0,self.context.findData(context.get('kind','unknown'))))
        self.fields['exercise_id'].setText(context.get('exercise_id',''))
        for i in range(self.topics.count()):self.topics.item(i).setSelected(self.topics.item(i).text() in value.get('topics',()))
        self.withdraw.setEnabled(bool(entry and not entry.get('withdrawn')));self.save.setEnabled(not bool(entry and entry.get('withdrawn')))
        self._loading=False;self._dirty=False;self._content_dirty=False;self._update_notice()
    def _install_assessment(self,result):
        self._loading=True;self._review=result;self.reason.clear()
        assessment=result.get('assessment') or {};proposal=result.get('proposal') or {};accepted=assessment.get('accepted') or {}
        displayed=proposal or accepted;fields=displayed.get('fields',{})
        for name,w in self.fields.items():
            if isinstance(w,QPlainTextEdit):w.setPlainText(str(fields.get(name,'') or ''))
            else:w.setText(str(displayed.get(name,'') or ''))
        self.handling.setCurrentIndex(max(0,self.handling.findData(displayed.get('handling','private'))))
        self.accept.setEnabled(bool(proposal) and not proposal.get('stale',False) and not assessment.get('unavailable',False))
        self.withdraw.setEnabled(bool(accepted))
        state='Proposal unavailable: linked evidence changed or is hidden.' if result.get('proposal_unavailable') else 'Proposal is stale; review source evidence and save a new proposal.' if proposal.get('stale') else 'Unavailable: source evidence changed or is hidden.' if assessment.get('unavailable') else 'Accepted assessment is stale; review source evidence.' if assessment.get('stale') else 'Proposal is separate from accepted judgment.'
        self._notice_base=state+' Save proposal does not replace the accepted assessment.'
        self._update_notice()
        sources=result.get('incident_sources',())
        self.sources.setPlainText('\n\n'.join(f"Scope: {m['scope']}\n{m['evidence']['text']}" for m in sources))
        self._loading=False;self._dirty=False;self._content_dirty=False
    def _done(self,kind,generation,value,error):
        if self._closed or generation!=self._generation[kind]:return
        if kind=='read':self._reading=False
        if kind=='audit':
            if error:self.status.setText(f'Unable to inspect retained version: {error}');return
            dialog=QDialog(self);dialog.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(dialog)
            dialog.setWindowTitle('Retained local audit');dialog.resize(700,500);layout=QVBoxLayout(dialog)
            text=QPlainTextEdit();text.setReadOnly(True)
            text.setPlainText(str(value.get('notice','RETAINED LOCAL AUDIT'))+'\n\n'+json.dumps({k:v for k,v in value.items() if k!='notice'},ensure_ascii=False,indent=2))
            layout.addWidget(text);close=QPushButton('Close');close.clicked.connect(dialog.close);layout.addWidget(close)
            self._audit_dialog=dialog;dialog.open();return
        if kind=='save':self._saving=False
        self._set_busy(False)
        if error:
            if kind == 'read':
                if self.mode == 'entry':
                    self._install_entry(None)
                else:
                    self._loading = True
                    for widget in self.fields.values():
                        widget.clear()
                    self.sources.clear(); self._review = {}
                    self._loading = False
                self.scroll.setEnabled(False)
                for widget in (self.save, self.accept, self.withdraw, self.history):
                    widget.setEnabled(False)
            self.status.setText(f'Unable to {"save" if kind=="save" else "load"}: {error}')
            return
        if kind=='save':
            if self.mode=='entry':self._selected=value['entry_id']
            self._dirty=False;self.status.setText('Review saved.');self._submit('read',_read,self.db_path,self._selected,self.incident_id);return
        self._last_read=value
        if not value.get('schema_available',True):
            self.scroll.setEnabled(False);self.save.setEnabled(False);self.accept.setEnabled(False);self.withdraw.setEnabled(False);self.new.setEnabled(False)
            self.status.setText('Restart with the updated application to initialize analyst review.');return
        if self.mode=='entry':
            self._loading=True;self.table.setRowCount(0)
            for row in value.get('entries',()):
                n=self.table.rowCount();self.table.insertRow(n)
                for col,text in enumerate((row.get('subject',''),row.get('handling',''), 'Unavailable' if row.get('unavailable') else 'Withdrawn' if row.get('withdrawn') else 'Current')):
                    item=QTableWidgetItem(str(text));item.setData(Qt.UserRole,row['entry_id']);self.table.setItem(n,col,item)
                if row['entry_id']==self._selected:self.table.selectRow(n)
            self._loading=False;self._install_entry(value.get('entry'))
        else:self._install_assessment(value)
        unavailable=bool((value.get('entry') or {}).get('unavailable'))
        if unavailable:
            self.scroll.setEnabled(False);self.save.setEnabled(False)
        self.status.setText('Original received source changed or is unavailable. Inspect retained history or withdraw this entry.' if unavailable else 'Review source content and handling before saving.')
        if self.mode == 'entry': self._apply_source_draft()
    def _payload(self):
        read=lambda name:self.fields[name].toPlainText().strip() if isinstance(self.fields[name],QPlainTextEdit) else self.fields[name].text().strip()
        if self.mode=='assessment':return {**{k:read(k) for k in ('bluf','trend','agreement_conflicts','gaps','guidance')},'handling':self.handling.currentData(),'group':read('group')}
        text=read('event_ts');original,ts=self._initial_time
        if text!=original:
            if not text:ts=0.0
            else:
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|\+00:00)?',text):raise ValueError('Enter a UTC date and time as YYYY-MM-DD HH:MM[:SS]')
                ts=datetime.fromisoformat(text.replace('Z','+00:00')).replace(tzinfo=timezone.utc).timestamp()
        return {**{k:read(k) for k in ('subject','body','attribution','place','exercise_id','group')},'event_ts':ts,
                'handling':self.handling.currentData(),'origin':self.origin.currentData(),'context':self.context.currentData(),
                'topics':[item.text() for item in self.topics.selectedItems()], 'source_link':self._source_link}
    def _save(self,action,payload):
        if self._closed or self._saving or not self.scroll.isEnabled():return
        actor=self.actor.text().strip();reason=self.reason.text().strip()
        if not actor or not reason:self.status.setText('Reviewer and reason are required.');return
        kwargs={'action':action,'payload':payload,'actor':actor,'reason':reason}
        if self.mode=='entry':kwargs.update(entry_id=self._selected,expected_revision=(self._entry or {}).get('revision',0))
        else:kwargs.update(incident_id=self.incident_id,expected_revision=(self._review.get('assessment') or {}).get('latest_revision',0),expected_incident_revision=self._review.get('incident_revision',0))
        self._saving=True;self._set_busy(True)
        self._submit('save',_save,self.db_path,self.mode,**kwargs)
    def save_review(self):
        try:self._save('create' if self.mode=='entry' and not self._selected else 'revise' if self.mode=='entry' else 'propose',self._payload())
        except (ValueError,OverflowError,OSError) as exc:self.status.setText(str(exc))
    def accept_proposal(self):
        proposal=self._review.get('proposal')
        if not proposal or proposal.get('stale') or self._content_dirty:self.status.setText('Save the proposal and review it before acceptance.');return
        if QMessageBox.question(self,'Accept assessment?','Accept this exact reviewed proposal?',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        self._save('accept',{**proposal['fields'],'handling':proposal['handling'],'group':proposal['group']})
    def withdraw_review(self):
        if QMessageBox.question(self,'Withdraw review?','Withdraw this reviewed item? An entry cannot be restored in place.',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
        self._save('withdraw',self._payload() if self.mode=='assessment' else {})
    def _history(self):
        result=self._review if self.mode=='assessment' else getattr(self,'_last_read',{})
        dialog=QDialog(self);dialog.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(dialog)
        dialog.setWindowTitle('Analyst review history');dialog.resize(650,400);layout=QVBoxLayout(dialog)
        items=QListWidget()
        for row in result.get('history',()):
            item=QListWidgetItem(f"{row.get('recorded_ts','')} — {row.get('action','')} — {row.get('actor','')}: {row.get('reason','')}")
            item.setData(Qt.UserRole,row['revision']);items.addItem(item)
        layout.addWidget(items);buttons=QHBoxLayout()
        inspect=QPushButton('Inspect retained version');buttons.addWidget(inspect)
        close=QPushButton('Close');close.clicked.connect(dialog.close);buttons.addWidget(close);layout.addLayout(buttons)
        entry_id=self._selected if self.mode=='entry' else '';incident_id=self.incident_id if self.mode=='assessment' else ''
        def inspect_selected():
            item=items.currentItem()
            if item:self._submit('audit',_read_revision,self.db_path,int(item.data(Qt.UserRole)),entry_id,incident_id)
        inspect.clicked.connect(inspect_selected)
        self._history_dialog=dialog;self._history_items=items;self._history_inspect=inspect;dialog.open()
    def closeEvent(self,event):
        if not self._saving and not self._can_replace():event.ignore();return
        self._closed=True;cancel_gui_completions(self);self._reader.shutdown(wait=False,cancel_futures=True);self._writer.shutdown(wait=False,cancel_futures=True)
        super().closeEvent(event)
