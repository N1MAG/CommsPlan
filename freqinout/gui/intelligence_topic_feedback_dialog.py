"""Review literal topic suggestion rules without altering source topics."""
from __future__ import annotations

from copy import deepcopy
import re

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget)
from shiboken6 import isValid

from freqinout.core.message_intelligence import TOPIC_TAXONOMY
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font, multiline_height_for_font
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed


class _Bridge(QObject):
    done=Signal(str,int,object,object)


def _read(path,topic,group,traffic_mode,additions,suppressions):
    from freqinout.core.intelligence_topic_feedback import read_topic_feedback
    return read_topic_feedback(path,topic=topic,group=group,traffic_mode=traffic_mode,additions=additions,suppressions=suppressions)


def _rule(path,**kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(path).submit_topic_rule_review(**kwargs).result()


def _feedback(path,**kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(path).submit_topic_feedback(**kwargs).result()


def _terms(text):
    values=tuple(part.strip() for part in re.split(r'[,\n]',text) if part.strip())
    if len(values)>50:raise ValueError('Use at most 50 literal terms per list.')
    return values


class _Feedback(QDialog):
    def __init__(self,owner,row,scope):
        super().__init__(owner);self.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(self)
        self.owner=owner;self.row=deepcopy(row);self.scope=scope
        self.setWindowTitle('Record topic feedback');self.resize(650,500)
        layout=QVBoxLayout(self);self.message=QLabel('Relevance and claim judgment are separate; a false claim can still be topic relevant.')
        self.message.setTextFormat(Qt.PlainText);self.message.setWordWrap(True)
        if not row.get('body_complete',False):self.message.setText(self.message.text()+' Retained source is incomplete.')
        layout.addWidget(self.message)
        form=QFormLayout();layout.addLayout(form)
        self.kind=QComboBox();self.kind.addItem('Noisy term','noisy_term');self.kind.addItem('Missed item','missed_item');form.addRow('Feedback',self.kind)
        self.term=QLineEdit();form.addRow('Literal term',self.term)
        self.judgment=QComboBox()
        for value in ('irrelevant','duplicate','uncertain','false','useful'):self.judgment.addItem(value.title(),value)
        self.judgment.setCurrentIndex(self.judgment.findData('uncertain'));form.addRow('Judgment',self.judgment)
        self.relevance=QComboBox();self.relevance.addItem('Not labeled',None);self.relevance.addItem('Relevant',True);self.relevance.addItem('Not relevant',False);form.addRow('Topic relevance',self.relevance)
        self.actor=QLineEdit(owner.actor.text());self.reason=QLineEdit();form.addRow('Reviewer',self.actor);form.addRow('Reason',self.reason)
        self.source=QPlainTextEdit();self.source.setReadOnly(True);self.source.setPlainText(row['text']);layout.addWidget(self.source,1)
        self.buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self._save);self.buttons.rejected.connect(self.reject);layout.addWidget(self.buttons)

    def _set_busy(self,busy):
        for widget in (self.kind,self.term,self.judgment,self.relevance,self.actor,self.reason):widget.setEnabled(not busy)
        self.buttons.button(QDialogButtonBox.Save).setEnabled(not busy)

    def _save(self):
        actor,reason=self.actor.text().strip(),self.reason.text().strip()
        if not actor or not reason:self.message.setText('Reviewer and reason are required.');return
        topic,group,mode=self.scope
        kwargs=dict(topic=topic,group=group,traffic_mode=mode,item_id=self.row['item_id'],expected_key=self.row['key'],
                    kind=self.kind.currentData(),judgment=self.judgment.currentData(),relevant=self.relevance.currentData(),
                    term=self.term.text().strip(),actor=actor,reason=reason)
        self._set_busy(True)
        self.owner._feedback_dialog=self;self.owner._set_busy(True);self.owner._submit('feedback',_feedback,self.owner.db_path,**kwargs)


class IntelligenceTopicFeedbackDialog(QDialog):
    def __init__(self,db_path,parent=None,*,actor=''):
        super().__init__(parent);self.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(self)
        self.db_path=str(db_path);self._closed=False;self._busy=False;self._generations={};self._preview=None;self._preview_save_allowed=False;self._rows=();self._last_result={};self._loaded_rule=None
        self._reader=DaemonSerialExecutor(thread_name_prefix='topic-preview');self._writer=DaemonSerialExecutor(thread_name_prefix='topic-review')
        self._bridge=_Bridge(self);self._bridge.done.connect(self._done,Qt.QueuedConnection)
        self.setWindowTitle('Review topic feedback');self.resize(1000,700)
        outer=QVBoxLayout(self);self.status=QLabel('Choose a scope and preview literal suggestions.');self.status.setTextFormat(Qt.PlainText);self.status.setWordWrap(True);outer.addWidget(self.status)
        scope=QHBoxLayout();scope.addWidget(QLabel('Topic'));self.topic=QComboBox()
        for t in TOPIC_TAXONOMY:self.topic.addItem(t,t)
        scope.addWidget(self.topic,1);scope.addWidget(QLabel('Group'));self.group=QLineEdit();self.group.setPlaceholderText('Blank: unassigned group');scope.addWidget(self.group,1)
        scope.addWidget(QLabel('Context'));self.context=QComboBox();self.context.addItem('Normal','normal');self.context.addItem('Exercise','exercise');scope.addWidget(self.context,1);outer.addLayout(scope)
        self.summary=QLabel('Stored source topics are protected; rules only preview lexical suggestions.');self.summary.setWordWrap(True);outer.addWidget(self.summary)
        split=QSplitter(Qt.Vertical);outer.addWidget(split,1)
        self.table=QTableWidget(0,4);self.table.setHorizontalHeaderLabels(['Source','Before','After','Stored topics'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows);self.table.setSelectionMode(QAbstractItemView.SingleSelection);self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        h=self.table.horizontalHeader();h.setSectionResizeMode(0,QHeaderView.Stretch)
        for col in (1,2,3):h.setSectionResizeMode(col,QHeaderView.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(control_height_for_font(self.table));self.table.itemSelectionChanged.connect(self._select);split.addWidget(self.table)
        panel=QWidget();layout=QVBoxLayout(panel);self.source_info=QLabel('Current retained source');layout.addWidget(self.source_info)
        self.source=QPlainTextEdit();self.source.setReadOnly(True);self.source.setPlaceholderText('Select a current source to inspect.')
        layout.addWidget(self.source,1)
        terms=QHBoxLayout()
        for label,name in [('Add literal terms','additions'),('Suppress literal terms','suppressions')]:
            col=QVBoxLayout();col.addWidget(QLabel(label));edit=QPlainTextEdit();edit.setPlaceholderText('Comma-separated or one per line')
            edit.setMaximumHeight(multiline_height_for_font(edit,visible_lines=3));edit.textChanged.connect(self._invalidate)
            setattr(self,name,edit);col.addWidget(edit);terms.addLayout(col,1)
        layout.addLayout(terms);split.addWidget(panel);split.setSizes([300,260])
        identity=QHBoxLayout();identity.addWidget(QLabel('Reviewer'));self.actor=QLineEdit(actor);identity.addWidget(self.actor,1)
        identity.addWidget(QLabel('Reason'));self.reason=QLineEdit();identity.addWidget(self.reason,2);outer.addLayout(identity)
        self.advanced=QGroupBox('Readiness and assistance');self.advanced.setCheckable(True);self.advanced.setChecked(False)
        adv_layout=QVBoxLayout(self.advanced);self.readiness=QPlainTextEdit();self.readiness.setReadOnly(True);self.readiness.setMaximumHeight(multiline_height_for_font(self.readiness,visible_lines=3))
        adv_layout.addWidget(self.readiness);self.readiness.hide();self.advanced.toggled.connect(self.readiness.setVisible);outer.addWidget(self.advanced)
        actions=QHBoxLayout();self.history=QPushButton('History / rollback…');self.history.clicked.connect(self._history);actions.addWidget(self.history)
        self.feedback=QPushButton('Record feedback…');self.feedback.clicked.connect(self._feedback);actions.addWidget(self.feedback)
        actions.addStretch(1);self.load_rule=QPushButton('Load saved rule');self.load_rule.clicked.connect(self.load_saved_rule);actions.addWidget(self.load_rule)
        self.preview_button=QPushButton('Preview');self.preview_button.clicked.connect(self.preview);actions.addWidget(self.preview_button)
        self.save=QPushButton('Save reviewed preview');self.save.setStyleSheet(button_style('primary',active_app_theme()));self.save.clicked.connect(self.save_preview);actions.addWidget(self.save)
        close=QPushButton('Close');close.clicked.connect(self.close);actions.addWidget(close);outer.addLayout(actions)
        self.topic.currentIndexChanged.connect(self._scope_changed);self.context.currentIndexChanged.connect(self._scope_changed);self.group.textChanged.connect(self._scope_changed)
        self.save.setEnabled(False)

    def _scope(self):return (str(self.topic.currentData()),self.group.text().strip().lstrip('@').strip().upper(),str(self.context.currentData()))
    def _input(self):return (*self._scope(),_terms(self.additions.toPlainText()),_terms(self.suppressions.toPlainText()))
    def _invalidate(self,*_):
        self._preview=None;self._preview_save_allowed=False;self.save.setEnabled(False)
        if not self._closed:self.status.setText('Inputs changed; run Preview before saving.')
    def _scope_changed(self,*_):
        if self._closed:return
        self._invalidate();self._rows=();self.table.setRowCount(0);self.source.clear();self._last_result={};self._loaded_rule=None
        self.summary.setText('Run Preview for the selected scope.'); self.source_info.clear()
    def _submit(self,job_kind,fn,*args,**kwargs):
        self._generations[job_kind]=self._generations.get(job_kind,0)+1
        submit_gui_work(self,self._writer if job_kind in ('save','feedback','rollback') else self._reader,fn,args,kwargs,job_kind,self._generations[job_kind])
    def _publish_completion(self,*values):self._bridge.done.emit(*values)
    def _set_busy(self,busy):
        self._busy=busy
        for w in (self.topic,self.group,self.context,self.additions,self.suppressions,self.actor,self.reason,self.preview_button,self.load_rule,self.feedback,self.history):w.setEnabled(not busy)
        self.save.setEnabled(not busy and self._preview is not None and self._preview_save_allowed)
    def load_saved_rule(self):
        self._preview=None;self._set_busy(True);self.status.setText('Loading the saved rule…')
        self._submit('load_rule',_read,self.db_path,*self._scope(),(),())

    def preview(self):
        try:values=self._input()
        except ValueError as exc:self.status.setText(str(exc));return
        self._preview=None;self._preview_input=values;self._set_busy(True);self.status.setText('Preparing before/after preview…')
        self._submit('preview',_read,self.db_path,*values)
    def _done(self,kind,generation,value,error):
        if self._closed or generation!=self._generations.get(kind):return
        self._set_busy(False)
        if kind=='feedback':
            dialog=getattr(self,'_feedback_dialog',None)
            if dialog and isValid(dialog) and dialog.isVisible():
                dialog._set_busy(False)
                if error:dialog.message.setText(f'Unable to save feedback: {error}')
                else:dialog.accept()
        if error:
            message=str(error).lower()
            if any(term in message for term in ('source','withdrawn','scope','changed','reload')):
                self._preview=None;self._preview_save_allowed=False;self._rows=();self.table.setRowCount(0);self.source.clear();self.source_info.setText('Source unavailable — preview again');self.save.setEnabled(False)
                if kind=='feedback' and dialog and isValid(dialog) and dialog.isVisible():
                    dialog.source.clear();dialog.source.setPlaceholderText('Source unavailable or changed. Close this review and preview again.')
                    dialog.buttons.button(QDialogButtonBox.Save).setEnabled(False)
            self.status.setText(f'Unable to {kind}: {error}');return
        if kind in ('preview','load_rule') and not value.get('schema_available',True):
            self._preview=None;self.save.setEnabled(False)
            self.status.setText('Restart with the updated application to initialize topic feedback.');return
        if kind=='load_rule':
            rule=value.get('rule',{});self.additions.setPlainText('\n'.join(rule.get('additions',())))
            self.suppressions.setPlainText('\n'.join(rule.get('suppressions',())))
            self._last_result=value;self._loaded_rule=(*self._scope(),rule.get('revision',0))
            self.status.setText('Saved rule loaded; edit literal terms and run Preview.');return
        if kind=='preview':
            try:current=self._input()
            except ValueError:self.status.setText('Inputs changed; preview again.');return
            if current!=self._preview_input:self.status.setText('Inputs changed; preview again.');return
            self._last_result=value;self._preview=deepcopy(value.get('preview',value));self._rows=tuple(self._preview.get('rows',()))
            self.table.setRowCount(len(self._rows))
            for n,row in enumerate(self._rows):
                excerpt=' '.join(str(row.get('text','')).split())[:80] or 'No retained text'
                values=(excerpt,'Match' if row.get('before') else 'No match','Match' if row.get('after') else 'No match',', '.join(row.get('protected_topics',())))
                for col,text in enumerate(values):
                    item=QTableWidgetItem(str(text))
                    if col==0:item.setToolTip('Source item: '+str(row.get('item_id','')))
                    self.table.setItem(n,col,item)
            self.summary.setText(f"Before: {self._preview.get('before_matches',0)} · After: {self._preview.get('after_matches',0)} · {len(self._rows)} current sources"+(' · limited preview' if self._preview.get('limited') else '')+'. Stored topics remain protected.')
            readiness=value.get('coverage_readiness') or {}
            missing=readiness.get('missing',()) if isinstance(readiness,dict) else ()
            reason=readiness.get('reason','Receive-opportunity history is not qualified.') if isinstance(readiness,dict) else str(readiness)
            self.readiness.setPlainText('Coverage unavailable: '+reason+'\nMissing: '+', '.join(missing)+'\nLocal-model assistance: disabled; separate qualification required.')
            rule=value.get('rule') or {};reviewed=not rule.get('revision') or self._loaded_rule==(*self._scope(),rule.get('revision'))
            self._preview_save_allowed=reviewed;self.save.setEnabled(reviewed)
            self.status.setText('Review the before/after preview; these rules do not change live inference.' if reviewed else 'Load the existing saved rule before replacing it; then preview again.')
            if self.table.rowCount():self.table.selectRow(0)
        elif kind in ('save','rollback'):
            self._preview=None;self._preview_save_allowed=False;self.save.setEnabled(False);self.status.setText('Review recorded; run a new preview to continue.')
        elif kind=='feedback':self.status.setText('Feedback recorded separately from topic relevance.')
    def _select(self):
        rows=self.table.selectionModel().selectedRows()
        if self._closed or not rows or rows[0].row()>=len(self._rows):self.source.clear();return
        row=self._rows[rows[0].row()]
        self.source_info.setText('Current retained source' if row.get('body_complete',False) else 'Incomplete retained source — preview may omit content')
        self.source.setPlainText(str(row.get('text','')))
    def _feedback(self):
        rows=self.table.selectionModel().selectedRows()
        if not rows or not self._preview:self.status.setText('Preview and select a current source first.');return
        self._feedback_dialog=_Feedback(self,self._rows[rows[0].row()],self._scope());self._feedback_dialog.open()
    def save_preview(self):
        if self._busy or not self._preview or not self.save.isEnabled():return
        actor,reason=self.actor.text().strip(),self.reason.text().strip()
        if not actor or not reason:self.status.setText('Reviewer and reason are required.');return
        topic,group,mode=self._scope();preview=deepcopy(self._preview)
        self._set_busy(True);self._submit('save',_rule,self.db_path,action='save_preview',topic=topic,group=group,traffic_mode=mode,
            expected_revision=preview['rule_revision'],payload={'preview':preview},actor=actor,reason=reason)
    def _history(self):
        history=self._last_result.get('history',())
        dialog=QDialog(self);dialog.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(dialog);dialog.setWindowTitle('Topic rule history');dialog.resize(650,400)
        layout=QVBoxLayout(dialog);items=QListWidget()
        for row in history:
            item=QListWidgetItem(f"Revision {row.get('revision','')} — {row.get('action','')} — {row.get('actor','')}: {row.get('reason','')}")
            item.setData(Qt.UserRole,row.get('revision'));items.addItem(item)
        layout.addWidget(items);buttons=QHBoxLayout();rollback=QPushButton('Roll back to selected revision…');buttons.addWidget(rollback)
        close=QPushButton('Close');close.clicked.connect(dialog.close);buttons.addWidget(close);layout.addLayout(buttons)
        def do_rollback():
            item=items.currentItem();actor=self.actor.text().strip();reason=self.reason.text().strip()
            if not item or not actor or not reason:self.status.setText('Select a revision and enter reviewer and reason.');return
            if QMessageBox.question(dialog,'Roll back preview rule?','Record a new revision restoring this prior rule?',QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:return
            if not self._preview:self.status.setText('Run a current preview before rollback.');return
            topic,group,mode=self._scope();self._set_busy(True)
            self._submit('rollback',_rule,self.db_path,action='rollback',topic=topic,group=group,traffic_mode=mode,expected_revision=self._preview['rule_revision'],payload={'revision':item.data(Qt.UserRole)},actor=actor,reason=reason);dialog.close()
        rollback.clicked.connect(do_rollback);self._history_dialog=dialog;dialog.open()
    def closeEvent(self,event):
        self._closed=True;cancel_gui_completions(self);self._reader.shutdown(wait=False,cancel_futures=True);self._writer.shutdown(wait=False,cancel_futures=True);super().closeEvent(event)
