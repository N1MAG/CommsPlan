"""Contextual, manual review of evidence quality for one incident and group."""
from __future__ import annotations

from copy import deepcopy
import threading
from datetime import datetime, timezone
from shiboken6 import isValid

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import active_app_theme, button_style, button_height_for_font, control_height_for_font, multiline_height_for_font
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed


class _Bridge(QObject):
    done=Signal(str,int,object,object)


def _read(path,incident_id,group,concern_after_seconds=1800):
    from freqinout.core.intelligence_evidence_quality import read_evidence_quality
    return read_evidence_quality(path,incident_id=incident_id,group=group,concern_after_seconds=concern_after_seconds)


def _save(path,**kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(path).submit_evidence_review(**kwargs).result()


class _Review(QDialog):
    """One source and one dimension, pinned to the displayed revisions."""
    OPTIONS={
        'lineage': [('Unknown','unknown'),('Known copy','known_copy'),('Reviewed distinct origin','established_distinct')],
        'source_reliability': [('Unknown','unknown'),('Low','low'),('Mixed','mixed'),('High','high')],
        'identity_trust': [('Unknown','unknown'),('Untrusted','untrusted'),('Reviewed','reviewed')],
        'claim_support': [('Unknown','unknown'),('Unsupported','unsupported'),('Mixed','mixed'),('Supported','supported')],
        'usefulness': [('Unrated','unrated'),('Irrelevant','irrelevant'),('Duplicate','duplicate'),('Uncertain','uncertain'),('False','false'),('Useful','useful')],
    }
    def __init__(self,owner,key):
        super().__init__(owner); self.owner=owner; self.key=key; self.data=deepcopy(owner._data)
        self.setAttribute(Qt.WA_DeleteOnClose,True)
        retain_widget_until_destroyed(self)
        self.setWindowTitle('Review evidence quality'); self.resize(700,550)
        outer=QVBoxLayout(self); self.status=QLabel('Judgments are separate. Similar wording does not establish independent confirmation.')
        self.status.setWordWrap(True); outer.addWidget(self.status)
        form=QFormLayout(); outer.addLayout(form)
        self.actor=QLineEdit(owner.actor); self.reason=QLineEdit()
        form.addRow('Reviewer',self.actor); form.addRow('Reason',self.reason)
        self.kind=QComboBox()
        for label,kind in [('Source lineage','lineage'),('Source reliability','source_reliability'),('Identity trust','identity_trust'),('Claim support','claim_support'),('Usefulness','usefulness')]: self.kind.addItem(label,kind)
        self.value=QComboBox(); form.addRow('Review dimension',self.kind); form.addRow('Judgment',self.value)
        self.reporter=QLineEdit(); self.origin=QLineEdit(); self.quote=QLineEdit(); self.copy=QComboBox()
        self.copy.addItem('Select another source','')
        for row in self.data['rows']:
            if row['evidence_key'] != key:
                member=next((m for m in self.data['view']['members'] if m['key']==row['evidence_key']),None)
                excerpt=member['evidence']['text'][:70] if member else ''
                self.copy.addItem(f"{row['carrier']} — {excerpt} [{row['item_id'][:12]}]",row['evidence_key'])
        self.lineage_fields=[]
        for label,widget in [('Original reporter',self.reporter),('Origin identity',self.origin),('Exact source quote',self.quote),('Copied from',self.copy)]:
            l=QLabel(label); form.addRow(l,widget); self.lineage_fields.append((l,widget))
        self.source=QPlainTextEdit(); self.source.setReadOnly(True); outer.addWidget(self.source,1)
        member=next(m for m in self.data['view']['members'] if m['key']==key)
        self.source.setPlainText(member['evidence']['text'])
        self.buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self._submit); self.buttons.rejected.connect(self.reject); outer.addWidget(self.buttons)
        self.kind.currentIndexChanged.connect(self._kind_changed); self.value.currentIndexChanged.connect(self._update_fields); self._kind_changed()

    def _kind_changed(self):
        self.value.blockSignals(True); self.value.clear()
        for label,value in self.OPTIONS[self.kind.currentData()]: self.value.addItem(label,value)
        self.value.blockSignals(False); self._update_fields()

    def _update_fields(self):
        kind=self.kind.currentData(); value=self.value.currentData()
        for n,(label,widget) in enumerate(self.lineage_fields):
            visible=kind=='lineage' and (value=='established_distinct' if n<3 else value=='known_copy')
            label.setVisible(visible); widget.setVisible(visible)

    def _submit(self):
        actor,reason=self.actor.text().strip(),self.reason.text().strip()
        if not actor or not reason:
            self.status.setText('Reviewer and reason are required.'); return
        kind=self.kind.currentData(); value=self.value.currentData()
        if kind=='lineage':
            payload={'status':value}
            if value=='established_distinct':
                payload.update(original_reporter=self.reporter.text().strip(),origin_id=self.origin.text().strip(),basis_quote=self.quote.text().strip())
            elif value=='known_copy': payload['copied_from_key']=self.copy.currentData()
        else: payload={'value':value}
        self.buttons.button(QDialogButtonBox.Save).setEnabled(False); self.status.setText('Saving review…')
        self.owner._save_review(self,incident_id=self.data['incident_id'],expected_incident_revision=self.data['incident_revision'],
            expected_quality_revision=self.data['quality_revision'],evidence_key=self.key,kind=kind,payload=payload,actor=actor,reason=reason)


class IntelligenceEvidenceQualityDialog(QDialog):
    def __init__(self,db_path,incident_id,groups=(),parent=None,*,actor=''):
        super().__init__(parent); self.db_path=str(db_path); self.incident_id=str(incident_id); self.actor=str(actor)
        self.setAttribute(Qt.WA_DeleteOnClose,True)
        retain_widget_until_destroyed(self)
        self._data=None; self._rows=(); self._closed=False; self._closed_event=threading.Event(); self._generation={'read':0,'save':0}
        self._executor=DaemonSerialExecutor(thread_name_prefix='evidence-quality'); self._write_executor=DaemonSerialExecutor(thread_name_prefix='evidence-quality-write')
        self._bridge=_Bridge(self); self._bridge.done.connect(self._done,Qt.QueuedConnection)
        self.setWindowTitle('Evidence quality'); self.resize(1000,700)
        outer=QVBoxLayout(self); self.status=QLabel('Loading evidence quality…'); self.status.setWordWrap(True); outer.addWidget(self.status)
        bar=QHBoxLayout(); bar.addWidget(QLabel('Group')); self.group=QComboBox()
        for group in sorted({str(g or '').strip().lstrip('@').strip().upper() for g in groups}): self.group.addItem(group or 'Unassigned group',group)
        if not self.group.count(): self.group.addItem('Unassigned group','')
        self.group.currentIndexChanged.connect(self.reload); bar.addWidget(self.group,1)
        bar.addWidget(QLabel('Concern after'))
        self.concern=QComboBox()
        for label,seconds in [('Immediately',0),('30 minutes',1800),('2 hours',7200),('6 hours',21600)]: self.concern.addItem(label,seconds)
        self.concern.setCurrentIndex(self.concern.findData(1800))
        self.concern.setToolTip('Threshold uses source-reported event age, not first receipt or radio lead.')
        self.concern.currentIndexChanged.connect(self.reload); bar.addWidget(self.concern)
        self.refresh=QPushButton('Refresh'); self.refresh.clicked.connect(self.reload); bar.addWidget(self.refresh); outer.addLayout(bar)
        self.metrics=QLabel(); self.metrics.setWordWrap(True); outer.addWidget(self.metrics)
        self.explanation=QPlainTextEdit(); self.explanation.setReadOnly(True)
        self.explanation.setMinimumHeight(multiline_height_for_font(self.explanation,visible_lines=3))
        self.explanation.setMaximumHeight(multiline_height_for_font(self.explanation,visible_lines=3))
        outer.addWidget(self.explanation)
        splitter=QSplitter(Qt.Vertical); outer.addWidget(splitter,1)
        self.table=QTableWidget(0,6); self.table.setHorizontalHeaderLabels(['Source','Transport','Lineage','Reliability','Identity','Claim support'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows); self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers); self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch)
        for col in range(1,6): self.table.horizontalHeader().setSectionResizeMode(col,QHeaderView.ResizeToContents)
        self.table.verticalHeader().setDefaultSectionSize(control_height_for_font(self.table)); self.table.itemSelectionChanged.connect(self._select)
        splitter.addWidget(self.table)
        panel=QWidget(); box=QVBoxLayout(panel); self.dimensions=QLabel('Select a source.'); self.dimensions.setWordWrap(True); box.addWidget(self.dimensions)
        self.source=QPlainTextEdit(); self.source.setReadOnly(True); self.source.setPlaceholderText('Selected source appears as plain text.'); box.addWidget(self.source,1)
        splitter.addWidget(panel); splitter.setSizes([280,270])
        footer=QHBoxLayout(); self.official=QPushButton('Official context…'); self.official.clicked.connect(self._official_context); footer.addWidget(self.official)
        self.history=QPushButton('Review history…'); self.history.clicked.connect(self._history); footer.addWidget(self.history)
        footer.addStretch(1); self.review=QPushButton('Review selected source…'); self.review.setStyleSheet(button_style('primary',active_app_theme()))
        self.review.setMinimumHeight(button_height_for_font(self.review)); self.review.clicked.connect(self._review); footer.addWidget(self.review)
        close=QPushButton('Close'); close.clicked.connect(self.close); footer.addWidget(close); outer.addLayout(footer)
        self.reload()

    def _submit(self,job_kind,fn,*args,**kwargs):
        self._generation[job_kind]+=1; generation=self._generation[job_kind]
        executor=self._write_executor if job_kind=='save' else self._executor
        submit_gui_work(self,executor,fn,args,kwargs,job_kind,generation)

    def _publish_completion(self,*values):
        self._bridge.done.emit(*values)

    def reload(self,*_):
        if self._closed: return
        self._data=None; self._rows=(); self.table.setRowCount(0); self.source.clear()
        self.metrics.setText('Loading selected group…'); self.explanation.clear()
        self.dimensions.setText('Select a source after this group loads.')
        self.status.setText('Loading selected group…'); self.review.setEnabled(False)
        self._submit('read',_read,self.db_path,self.incident_id,str(self.group.currentData() or ''),int(self.concern.currentData()))

    def _select(self):
        if self._closed: return
        selected=self.table.selectionModel().selectedRows()
        if not selected or not self._data: self.source.clear(); return
        row=self._rows[selected[0].row()]; key=row['evidence_key']
        member=next((m for m in self._data['view']['members'] if m['key']==key),None)
        self.source.setPlainText(member['evidence']['text'] if member else '')
        self.dimensions.setText(f"Protocol authentication: {row['protocol_authentication']} | Identity: {row['identity_trust']} | Reliability: {row['source_reliability']} | Claim support: {row['claim_support']} | Usefulness: {row['usefulness']}")

    def _review(self):
        rows=self.table.selectionModel().selectedRows()
        if not rows or not self._data: self.status.setText('Select a current source to review.'); return
        self._review_dialog=_Review(self,self._rows[rows[0].row()]['evidence_key']); self._review_dialog.open()

    def _save_review(self,dialog,**kwargs):
        self._saving_dialog=dialog; self.review.setEnabled(False); self._submit('save',_save,self.db_path,**kwargs)

    def _official_context(self):
        rows=self.table.selectionModel().selectedRows()
        if not rows or not self._data:
            self.status.setText('Select a current source to review official context.'); return
        from freqinout.gui.official_context_dialog import OfficialContextDialog
        self._official_dialog=OfficialContextDialog(self.db_path,self._data,self._rows[rows[0].row()]['evidence_key'],self,actor=self.actor)
        self._official_dialog.open()

    def _history(self):
        if not self._data: return
        dialog=QDialog(self); dialog.setWindowTitle('Evidence review history'); dialog.resize(650,400)
        layout=QVBoxLayout(dialog); text=QPlainTextEdit(); text.setReadOnly(True)
        def stamp(value):
            try: return datetime.fromtimestamp(float(value),timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
            except (TypeError,ValueError,OverflowError,OSError): return 'Unknown time'
        text.setPlainText('\n'.join(f"{stamp(r.get('recorded_ts'))} — {r.get('kind','')} — {r.get('actor','')}: {r.get('reason','')}" for r in self._data.get('history',())))
        layout.addWidget(text); close=QDialogButtonBox(QDialogButtonBox.Close); close.rejected.connect(dialog.reject); layout.addWidget(close)
        self._history_dialog=dialog; dialog.open()

    def _done(self,kind,generation,value,error):
        if self._closed or generation!=self._generation[kind]: return
        if kind=='save':
            dialog=getattr(self,'_saving_dialog',None); self.review.setEnabled(True)
            if dialog and isValid(dialog) and dialog.isVisible():
                dialog.buttons.button(QDialogButtonBox.Save).setEnabled(True)
                if error: dialog.status.setText(f'Unable to save: {error}')
                else: dialog.accept()
            if error: self.status.setText(f'Review failed: {error}')
            else: self.reload()
            return
        if error:
            self.metrics.setText('Evidence quality unavailable for the selected group.')
            self.status.setText(f'Unable to load evidence quality: {error}'); return
        self._data=value; self._rows=tuple(value['rows']); self.table.setRowCount(len(self._rows))
        for n,row in enumerate(self._rows):
            vals=(row['carrier'],row['transport'],row['lineage']['status'],row['source_reliability'],row['identity_trust'],row['claim_support'])
            for col,val in enumerate(vals): self.table.setItem(n,col,QTableWidgetItem(str(val)))
        m=value['metrics']; self.metrics.setText(f"Group {value['group']}: {m['linked_items_in_group']} linked items, {m['parent_messages_in_group']} parent messages; {m['reviewed_distinct_origins']} distinct origins, {m['reviewed_originated_reports']} reviewed origin IDs, {m['known_copy_items']} known copies, {m['unknown_origin_items']} unknown origins.")
        reasons=['Concern interval uses source-reported event age. Distinct origins combine the same reporter or origin identity.']
        reasons.extend(value.get('reasons',()))
        reasons.append('Radio lead unknown: '+value['radio_lead_reason'])
        if value.get('possible_copies'): reasons.append('Similar wording needs review; it does not establish shared or independent origin.')
        if value.get('comparison_limited'): reasons.append('Similarity comparison was bounded.')
        self.explanation.setPlainText(' '.join(reasons)); self.review.setEnabled(True)
        self.status.setText('Review evidence in this group; no automatic corroboration is inferred.')
        if self.table.rowCount(): self.table.selectRow(0)

    def closeEvent(self,event):
        cancel_gui_completions(self)
        self._closed=True; self._closed_event.set(); self._executor.shutdown(wait=False,cancel_futures=True); self._write_executor.shutdown(wait=False,cancel_futures=True)
        super().closeEvent(event)
