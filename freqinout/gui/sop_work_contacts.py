"""Cached contact review controls; the controller owns all authority and I/O."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html import escape

from PySide6.QtCore import QDateTime, QEvent, QSignalBlocker, QTime, QTimeZone, QTimer, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDateTimeEdit,
    QFormLayout, QHeaderView, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget, QMessageBox, QAbstractButton)

from freqinout.gui.theme import active_app_theme, apply_text_size_accessibility_guards, button_style
from freqinout.gui.responsive_geometry import WrappingControlLayout

MAX_ROUTES = 200
MAX_CONTACT_DRAFTS = 50


def _label(text=''):
    result=QLabel(str(text or '')); result.setTextFormat(Qt.PlainText); result.setWordWrap(True)
    return result


def _scope_name(route):
    scope=route.get('scope')
    if scope=='group':
        group=route.get('group_namespace')
        return 'HF group tag' if group=='hf' else 'Local group tag' if group=='local' else 'Group tag'
    return {'hf':'HF roster','local':'Local roster'}.get(scope,'Needs scope')


def _instant(value):
    try:
        value=datetime.fromisoformat(str(value))
        if value.tzinfo is None or value.utcoffset() is None: return None
        return value.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError): return None


def _utc_editor():
    editor=QDateTimeEdit(); editor.setTimeZone(QTimeZone.utc()); editor.setCalendarPopup(True)
    editor.setDisplayFormat("dd MMM yyyy HH:mm:ss 'UTC'")
    current=QDateTime.currentDateTimeUtc()
    editor.setDateTime(current)
    return editor


class SOPWorkContacts(QWidget):
    """Review one selected task's bounded destinations without opening a service."""
    review_requested=Signal(object)
    review_invalidated=Signal()
    handoff_requested=Signal(int,str)
    recorded_progress_requested=Signal()
    progress_page_requested=Signal(str)
    destination_progress_requested=Signal(int,str,str,str)
    saved_preparation_completion_requested=Signal(str,str,str)
    destination_history_requested=Signal(str)
    font_guard_invalidated=Signal()

    def __init__(self,parent=None,theme=None):
        super().__init__(parent)
        self._theme=dict(theme or active_app_theme()); self._identity=None; self._context={}; self._item={}
        self._actor=''; self._drafts={}; self._baseline=None; self._review=None; self._routes=[]; self._requires_namespace=False
        self._options=set(); self._busy=False; self._stale=''; self._geometry_pending=False
        self._font_guards_dirty=True; self._external_font_guard=False
        self._sync_depth=0; self._sync_pending=False
        self._progress_mode='reviewed'; self._progress_rows=[]; self._progress_drafts={}
        self._progress_key=None; self._progress_error=''; self._progress_retry=False
        self._progress_profile=None; self._progress_epoch=''; self._progress_page=1
        self._progress_previous=False; self._progress_next=False; self._history_destination=None
        self._expiry=QTimer(self); self._expiry.setSingleShot(True); self._expiry.timeout.connect(self._expired)
        root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0)
        self.toggle=QToolButton(); self.toggle.setText('Contacts && tools'); self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon); self.toggle.setArrowType(Qt.RightArrow); root.addWidget(self.toggle,0,Qt.AlignLeft)
        self.panel=QWidget(); root.addWidget(self.panel); layout=QVBoxLayout(self.panel)
        self.status_label=_label('Select a task to review its contacts.'); layout.addWidget(self.status_label)
        self.discard_draft_button=QPushButton('Discard selected contact draft'); layout.addWidget(self.discard_draft_button,0,Qt.AlignLeft)
        self.namespace_label=_label('Recipient namespace'); layout.addWidget(self.namespace_label)
        self.namespace=QComboBox(); self.namespace.setAccessibleName('Recipient namespace')
        for title,value in (('Choose namespace…',''),('HF roster','hf'),('Local roster','local')): self.namespace.addItem(title,value)
        layout.addWidget(self.namespace)
        self.declaration_label=_label('Unreachable declarations are explicit for this attempt. Silence, trust and old status are not proof.')
        layout.addWidget(self.declaration_label)
        self.declarations={}
        for key,title in (('alternate','Alternate'),('hub','Hub')):
            section=QWidget(); group=QVBoxLayout(section); group.setContentsMargins(0,0,0,0)
            check=QCheckBox('Declare '+title.lower()+' unreachable'); group.addWidget(check)
            fields=QWidget(); form=QFormLayout(fields); form.setRowWrapPolicy(QFormLayout.WrapLongRows)
            actor=QLineEdit(); actor.setMaxLength(512); actor.setAccessibleName(title+' declaration operator')
            reason=QLineEdit(); reason.setMaxLength(512); reason.setAccessibleName(title+' declaration reason')
            at=_utc_editor(); at.setAccessibleName(title+' declaration time UTC')
            form.addRow('Operator',actor); form.addRow('Reason',reason); form.addRow('Time (UTC)',at); group.addWidget(fields)
            layout.addWidget(section); self.declarations[key]=dict(section=section,check=check,fields=fields,actor=actor,reason=reason,at=at)
            check.toggled.connect(lambda checked, field=at: self._declaration_changed(checked, field)); actor.textChanged.connect(self._edited); reason.textChanged.connect(self._edited); at.dateTimeChanged.connect(self._edited)
        self.review_why=_label(''); layout.addWidget(self.review_why)
        self.review_button=QPushButton('Review contacts'); self.review_button.setStyleSheet(button_style('primary',self._theme)); layout.addWidget(self.review_button,0,Qt.AlignLeft)
        self.recorded_progress_button=QPushButton('Recorded progress'); layout.addWidget(self.recorded_progress_button,0,Qt.AlignLeft)
        self.table=QTableWidget(0,4); self.table.setAccessibleName('Reviewed destinations')
        self.table.setHorizontalHeaderLabels(['Destination','Scope','Why','Progress']); self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows); self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers); self.table.setWordWrap(False)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for index in range(4): self.table.horizontalHeader().setSectionResizeMode(index,QHeaderView.Stretch)
        layout.addWidget(self.table)
        self.recorded_navigation=QWidget(); recorded_layout=QVBoxLayout(self.recorded_navigation); recorded_layout.setContentsMargins(0,0,0,0)
        self.progress_page_label=_label(''); recorded_layout.addWidget(self.progress_page_label)
        self.progress_navigation=QWidget(); nav=WrappingControlLayout(self.progress_navigation,alignment=Qt.AlignLeft,constrain_width=True); nav.setContentsMargins(0,0,0,0)
        self.progress_previous=QPushButton('Previous'); self.progress_next=QPushButton('Next'); nav.addWidget(self.progress_previous); nav.addWidget(self.progress_next); recorded_layout.addWidget(self.progress_navigation); layout.addWidget(self.recorded_navigation)
        self.route_note=_label('Select a reviewed destination. Group destinations remain tags; their members are not added.'); layout.addWidget(self.route_note)
        self.route_detail=_label(''); self.route_detail.setAccessibleName('Selected destination and why'); layout.addWidget(self.route_detail)
        self.reviewed_tools=QWidget(); reviewed_layout=QVBoxLayout(self.reviewed_tools); reviewed_layout.setContentsMargins(0,0,0,0)
        self.tool_panel=QWidget(); tool_row=QHBoxLayout(self.tool_panel); tool_row.setContentsMargins(0,0,0,0); tool_row.addWidget(_label('Tool'))
        self.tool=QComboBox(); self.tool.setAccessibleName('Compose tool')
        for title,value in (('Choose a tool…',''),('JS8Call message','js8'),('FLMsg / FLAmp report','nbems')): self.tool.addItem(title,value)
        tool_row.addWidget(self.tool,1); reviewed_layout.addWidget(self.tool_panel)
        self.handoff_why=_label('Opening Compose does not send traffic or record an outcome.'); reviewed_layout.addWidget(self.handoff_why)
        self.handoff_button=QPushButton('Open Compose…'); self.handoff_button.setStyleSheet(button_style('primary',self._theme)); reviewed_layout.addWidget(self.handoff_button,0,Qt.AlignLeft); layout.addWidget(self.reviewed_tools)
        self.progress_title=_label('Destination progress'); layout.addWidget(self.progress_title)
        self.progress_detail=_label('Select a destination to record progress.'); layout.addWidget(self.progress_detail)
        self.progress_form=QWidget(); form=QFormLayout(self.progress_form); form.setContentsMargins(0,0,0,0); form.setRowWrapPolicy(QFormLayout.WrapAllRows); form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.progress_kind=QComboBox(); self.progress_kind.setAccessibleName('Destination progress outcome')
        self.progress_kind.addItem('Choose progress…',''); self.progress_kind.addItem('Prepared','prepared'); self.progress_kind.addItem('Performed','performed')
        self.progress_actor=QLineEdit(); self.progress_actor.setMaxLength(512); self.progress_actor.setAccessibleName('Destination progress operator')
        self.progress_reason=QLineEdit(); self.progress_reason.setMaxLength(4000); self.progress_reason.setAccessibleName('Destination progress reason')
        form.addRow('Progress',self.progress_kind); form.addRow('Operator',self.progress_actor); form.addRow('Reason',self.progress_reason); layout.addWidget(self.progress_form)
        self.progress_why=_label(''); layout.addWidget(self.progress_why)
        self.progress_actions=QWidget(); actions=WrappingControlLayout(self.progress_actions,alignment=Qt.AlignLeft,constrain_width=True); actions.setContentsMargins(0,0,0,0)
        self.progress_button=QPushButton('Record destination progress'); self.progress_button.setStyleSheet(button_style('primary',self._theme))
        self.progress_history_button=QPushButton('Destination history'); self.progress_discard_button=QPushButton('Discard progress draft')
        for button in (self.progress_button,self.progress_history_button,self.progress_discard_button): actions.addWidget(button)
        layout.addWidget(self.progress_actions); self.progress_history=_label(''); layout.addWidget(self.progress_history)
        for button in self.findChildren(QAbstractButton) + self.findChildren(QComboBox): button.setFocusPolicy(Qt.StrongFocus)
        self.recorded_progress_button.clicked.connect(self._request_recorded_progress)
        self.progress_previous.clicked.connect(lambda: self.progress_page_requested.emit('previous') if self.progress_previous.isEnabled() else None)
        self.progress_next.clicked.connect(lambda: self.progress_page_requested.emit('next') if self.progress_next.isEnabled() else None)
        self.progress_button.clicked.connect(self._request_progress)
        self.progress_history_button.clicked.connect(self._request_destination_history)
        self.progress_discard_button.clicked.connect(self._discard_progress_draft)
        for field in (self.progress_kind,self.progress_actor,self.progress_reason):
            (field.currentIndexChanged if isinstance(field,QComboBox) else field.textChanged).connect(self._progress_edited)
        self.toggle.toggled.connect(self._toggle); self.namespace.currentIndexChanged.connect(self._edited)
        self.table.itemSelectionChanged.connect(self._progress_selection_changed); self.tool.currentIndexChanged.connect(self._tool_edited)
        self.discard_draft_button.clicked.connect(self._discard_current_draft)
        self.review_button.clicked.connect(self._request_review); self.handoff_button.clicked.connect(self._request_handoff)
        self.panel.hide(); self._sync(); self._schedule_geometry()

    def _toggle(self,value):
        self.panel.setVisible(value); self.toggle.setArrowType(Qt.DownArrow if value else Qt.RightArrow)

    def _task_hold(self):
        if not self._identity or not self._item: return 'Select a registered task to review contacts.'
        if self._item.get('context_history'): return 'This task belongs to a previous adoption. Open its current procedure.'
        if not self._context.get('active',False): return 'Use the current adopted procedure to review contacts.'
        if not self._item.get('source_current',False) or not self._item.get('eligible',False):
            return str(self._item.get('source_reason') or 'This task or its source needs review before contacts can be used.')
        return ''

    def set_task(self,context,item,actor=''):
        context=deepcopy(context or {}); item=deepcopy(item or {}); old_context=self._context; old_item=self._item
        if context != old_context or item != old_item: self._invalidate_progress()
        identity=(str(context.get('adoption_id') or ''),str(item.get('occurrence_id') or '')) if context and item else None
        changed=identity!=self._identity
        if changed:
            self._save_current_draft(); self._invalidate(); self._identity=identity; self._options=set(); self._requires_namespace=False; self._routes=[]; self._stale=''
            self._actor=str(actor or ''); self._reset_fields(); self._baseline=self._draft_snapshot(); self._restore_current_draft(); self._clear_table(); self.status_label.setText('Review contacts for this task.')
        elif old_context != context or old_item != item:
            self._invalidate()
        self._context=context; self._item=item
        if not changed and actor and not self._actor: self._actor=str(actor)
        if self._task_hold(): self._invalidate()
        self._sync()

    def _reset_fields(self):
        with QSignalBlocker(self.namespace), QSignalBlocker(self.tool):
            self.namespace.setCurrentIndex(0); self.tool.setCurrentIndex(0)
        for row in self.declarations.values():
            with QSignalBlocker(row['check']), QSignalBlocker(row['actor']), QSignalBlocker(row['reason']), QSignalBlocker(row['at']):
                row['check'].setChecked(False); row['actor'].setText(self._actor); row['reason'].clear()
                now=QDateTime.currentDateTimeUtc(); now.setTime(QTime(now.time().hour(),now.time().minute())); row['at'].setDateTime(now)

    def _draft_snapshot(self):
        rows={}
        for key,row in self.declarations.items():
            rows[key]=dict(checked=row['check'].isChecked(),actor=row['actor'].text(),reason=row['reason'].text(),
                           at=row['at'].dateTime().toPython().replace(tzinfo=timezone.utc).isoformat())
        return dict(namespace=str(self.namespace.currentData() or ''),tool=str(self.tool.currentData() or ''),declarations=rows)

    def _save_current_draft(self):
        if not self._identity or self._baseline is None: return
        snapshot=self._draft_snapshot()
        if snapshot == self._baseline:
            self._drafts.pop(self._identity,None)
        elif self._identity in self._drafts or len(self._drafts)<MAX_CONTACT_DRAFTS:
            self._drafts[self._identity]=dict(values=snapshot,baseline=deepcopy(self._baseline))

    def _restore_current_draft(self):
        draft=self._drafts.get(self._identity)
        if not draft: return
        self._baseline=deepcopy(draft['baseline']); values=draft['values']
        with QSignalBlocker(self.namespace), QSignalBlocker(self.tool):
            self.namespace.setCurrentIndex(max(0,self.namespace.findData(values['namespace'])))
            self.tool.setCurrentIndex(max(0,self.tool.findData(values['tool'])))
        for key,saved in values['declarations'].items():
            row=self.declarations[key]
            with QSignalBlocker(row['check']), QSignalBlocker(row['actor']), QSignalBlocker(row['reason']), QSignalBlocker(row['at']):
                row['check'].setChecked(saved['checked']); row['actor'].setText(saved['actor']); row['reason'].setText(saved['reason'])
                row['at'].setDateTime(QDateTime.fromString(saved['at'],Qt.ISODate))

    def has_draft(self):
        return bool(self._drafts or self._progress_drafts)

    def has_notes(self):
        """Ordinary namespace/tool selections are view state, not unsaved notes."""
        return bool(self._progress_drafts) or any(row.get('checked') or str(row.get('reason') or '').strip()
            for draft in self._drafts.values() for row in draft['values']['declarations'].values())

    def reset_profile(self):
        if self.has_draft(): return False
        self._invalidate_progress(); self._invalidate(); self._identity=None; self._context={}; self._item={}; self._actor=''; self._options=set(); self._requires_namespace=False; self._stale=''
        self._reset_fields(); self._baseline=None; self.status_label.setText('Select a task to review its contacts.'); self._sync()
        return True

    def _draft_locked(self):
        return bool(self._identity and self._identity not in self._drafts and len(self._drafts)>=MAX_CONTACT_DRAFTS)

    def _discard_current_draft(self):
        if self._busy or self._identity not in self._drafts: return
        if QMessageBox.question(self,'Discard contact draft?', 'Discard the selected task’s unsubmitted contact choices and declaration notes?',QMessageBox.Discard | QMessageBox.Cancel,QMessageBox.Cancel) != QMessageBox.Discard: return
        self._drafts.pop(self._identity,None); self._invalidate(); self._reset_fields(); self._baseline=self._draft_snapshot(); self._sync()

    def _tool_edited(self,*_):
        self._save_current_draft(); self._sync()

    def _clear_table(self):
        with QSignalBlocker(self.table): self.table.setRowCount(0); self.table.clearSelection()

    def _invalidate(self):
        self._invalidate_progress()
        if self._review is not None:
            self._review=None; self._expiry.stop(); self.review_invalidated.emit()
        self._clear_table(); self._routes=[]
        self.status_label.setText('Review contacts for this task.')

    def _edited(self,*_):
        if not self.declarations['alternate']['check'].isChecked() and self.declarations['hub']['check'].isChecked():
            with QSignalBlocker(self.declarations['hub']['check']): self.declarations['hub']['check'].setChecked(False)
        self._save_current_draft()
        had_review=self._review is not None
        self._invalidate()
        if not had_review: self.review_invalidated.emit()
        self._sync()

    def _declaration_changed(self, checked, editor):
        if checked:
            with QSignalBlocker(editor): editor.setDateTime(QDateTime.currentDateTimeUtc())
        self._edited()

    def _may_declare(self):
        return bool(self._options and not self._stale and not self._task_hold())

    def arguments(self):
        declarations={}
        for key,row in self.declarations.items():
            if row['check'].isChecked() and key in self._options and self._may_declare():
                value=row['at'].dateTime().toPython().replace(tzinfo=timezone.utc).isoformat()
                declarations[key]=dict(unreachable=True,actor=row['actor'].text().strip(),reason=row['reason'].text().strip(),at=value)
        return dict(namespace=str(self.namespace.currentData() or ''),declarations=declarations)

    def _argument_problem(self):
        if self._requires_namespace and not self.namespace.currentData(): return 'Choose the recipient namespace before reviewing.'
        args=self.arguments(); declarations=args['declarations']
        if 'hub' in declarations and 'alternate' not in declarations: return 'Declare the first route unreachable before declaring the fallback route unreachable.'
        now=datetime.now(timezone.utc)
        for key in ('alternate','hub'):
            row=declarations.get(key)
            if not row: continue
            if not row['actor'] or not row['reason']: return 'Enter an operator and reason for each unreachable declaration.'
            instant=_instant(row['at'])
            if instant is None or instant>now: return 'Choose a declaration time that is not in the future.'
        return ''

    def _request_review(self):
        if self.review_button.isEnabled(): self.review_requested.emit(deepcopy(self.arguments()))

    def set_review(self,payload):
        """Publish a detached review or preflight; never start a query."""
        payload=deepcopy(payload or {})
        if self._identity and ((payload.get('adoption_id') and payload['adoption_id']!=self._identity[0]) or (payload.get('occurrence_id') and payload['occurrence_id']!=self._identity[1])): return
        self._invalidate_progress(); self._progress_mode='reviewed'
        self._expiry.stop(); self._review=None; self._clear_table()
        self._requires_namespace=bool(payload.get('requires_namespace',False))
        requested=set(payload.get('declaration_options') or ()) & {'alternate','hub'}
        self._options=requested
        labels=payload.get('declaration_labels') if isinstance(payload.get('declaration_labels'),dict) else {}
        for key,allowed,default in (('alternate',{'Alternate','Primary route'},'Alternate'),('hub',{'Hub','Fallback route'},'Hub')):
            title=labels.get(key) if labels.get(key) in allowed else default; row=self.declarations[key]
            row['check'].setText('Declare '+title.lower()+' unreachable'); row['check'].setAccessibleName('Declare '+title.lower()+' unreachable')
            row['actor'].setAccessibleName(title+' declaration operator'); row['reason'].setAccessibleName(title+' declaration reason'); row['at'].setAccessibleName(title+' declaration time UTC')
        routes=payload.get('routes') or []
        if not isinstance(routes,(list,tuple)): routes=[]
        self._routes=[row if isinstance(row,dict) else {} for row in routes[:MAX_ROUTES]]
        reviewed=_instant(payload.get('reviewed_utc'))
        now=datetime.now(timezone.utc)
        current=payload.get('current') is True and payload.get('source_current') is True
        same_task=(not payload.get('adoption_id') or payload.get('adoption_id')==self._identity[0]) and (not payload.get('occurrence_id') or payload.get('occurrence_id')==self._identity[1]) if self._identity else False
        if current and same_task and reviewed is not None and reviewed<=now<=reviewed+timedelta(minutes=5) and not self._task_hold(): self._stale=''
        same_args=payload.get('arguments')==self.arguments()
        if reviewed is not None and reviewed<=now<=reviewed+timedelta(minutes=5) and current and same_task and same_args and not self._task_hold():
            self._stale=''; self._review=payload; self._expiry.start(max(1,int((reviewed+timedelta(minutes=5)-now).total_seconds()*1000)))
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self._routes))
            for index,row in enumerate(self._routes):
                reasons=row.get('reasons') or []; reasons=reasons if isinstance(reasons,(list,tuple)) else [reasons]; why='; '.join(str(value) for value in reasons)
                state=str(row.get('state') or 'Needs review')
                for col,text in enumerate((str(row.get('target') or 'Unresolved'),_scope_name(row),state+(' · '+why if why else ''),'Not checked')):
                    cell=QTableWidgetItem(text); cell.setToolTip('<qt>'+escape(text)+'</qt>'); self.table.setItem(index,col,cell)
            self.table.clearSelection(); self.table.setCurrentCell(-1,-1)
        reason=str(payload.get('reason') or '')
        if not current: self._stale=reason or 'Contact source changed. Review contacts again.'
        state=str(payload.get('state') or '')
        fallback=('No contact route for this task.' if state=='No contact route' else 'Contact route needs review.' if state=='Needs review' else 'Contacts reviewed. Select one destination.' if self._review and self._routes else 'Review contacts for this task.')
        self.status_label.setText(reason or fallback)
        if len(routes)>MAX_ROUTES: self.status_label.setText(self.status_label.text()+' Additional destinations are not shown; narrow the review.')
        self._sync()

    def clear_review(self):
        self._review=None; self._expiry.stop(); self._routes=[]; self._clear_table(); self._sync()

    def _expired(self):
        if self._progress_mode=='recorded':
            self._expiry.stop(); return
        self._invalidate(); self.status_label.setText('Contact review expired. Review contacts again.'); self._sync()

    def set_busy(self,busy):
        busy=bool(busy)
        if busy==self._busy: return
        self._busy=busy; self._sync()
    def set_stale(self,reason):
        self._stale=str(reason or 'Contact source changed. Review contacts again.')
        if self._progress_mode=='recorded':
            self._save_progress_draft(); self._review=None; self._expiry.stop()
            for index in range(self.table.rowCount()):
                cell=self.table.item(index,2)
                if cell: cell.setText('Last checked · refresh needed')
        else:
            self._invalidate()
        if self._progress_error and self._progress_error!='Refresh destination progress before recording.':
            self._progress_error += ' ' + self._stale
        else: self._progress_error=self._stale + ' Open Recorded progress to refresh saved work.'
        self._sync()

    @staticmethod
    def _ready_route(row):
        return bool(isinstance(row,dict) and row.get('state')=='Ready for review' and isinstance(row.get('target'),str) and row['target'].strip() and row.get('scope') in {'hf','local','group'})

    def _request_handoff(self):
        row=self.table.currentRow(); mode=str(self.tool.currentData() or '')
        if self.handoff_button.isEnabled() and 0<=row<len(self._routes): self.handoff_requested.emit(row,mode)

    def _sync(self,*_):
        if self._sync_depth:
            self._sync_pending=True
            return
        hold=self._task_hold(); problem=self._argument_problem()
        self.namespace_label.setVisible(self._requires_namespace); self.namespace.setVisible(self._requires_namespace)
        locked=self._draft_locked()
        self.namespace.setEnabled(not self._busy and not locked)
        self.discard_draft_button.setEnabled(not self._busy and self._identity in self._drafts)
        for key,row in self.declarations.items():
            row['section'].setVisible(key in self._options and self._may_declare())
            row['check'].setEnabled(not self._busy and not locked and (key!='hub' or self.declarations['alternate']['check'].isChecked()))
            row['fields'].setVisible(row['check'].isChecked()); row['fields'].setEnabled(not self._busy and not locked)
        self.declaration_label.setVisible(bool(self._options) and self._may_declare())
        if locked: why='The limit of 50 contact drafts is reached. Return to a retained task and discard its draft before starting another.'
        elif hold: why=hold
        elif self._busy: why='Please wait for the current review.'
        elif problem: why=problem
        else: why='Review contacts before choosing a destination. Review does not send traffic.'
        self.review_why.setText(why); self.review_button.setEnabled(not (hold or problem or self._busy or locked))
        row=self.table.currentRow(); selected=self._routes[row] if self._progress_mode=='reviewed' and 0<=row<len(self._routes) else None
        if selected is not None:
            scope=_scope_name(selected)
            reasons=selected.get('reasons') or []; reasons=reasons if isinstance(reasons,(list,tuple)) else [reasons]
            why_text='; '.join(str(value) for value in reasons); truncated=len(why_text)>4000
            self.route_detail.setText(str(selected.get('target') or 'Unresolved')+' · '+scope+' · '+str(selected.get('state') or 'Needs review')+'\n'+why_text[:4000]+('… Additional explanation omitted.' if truncated else ''))
        elif self._progress_mode=='recorded' and 0<=row<len(self._progress_rows):
            route=self._progress_rows[row].get('route') or {}
            self.route_detail.setText(str(route.get('target') or 'Unresolved')+' · '+_scope_name(route))
        else: self.route_detail.clear()
        global_ready=bool(self._review and self._review.get('state')=='Ready for review')
        if self._progress_mode=='recorded': handoff='Recorded progress does not authorize a new handoff.'
        elif locked: handoff='The contact draft limit is reached. Discard a retained draft before continuing.'
        elif hold: handoff=hold
        elif self._stale: handoff=self._stale
        elif self._busy: handoff='Please wait for the current review.'
        elif problem: handoff=problem
        elif self._review is None: handoff='Review contacts before opening Compose.'
        elif not global_ready: handoff='The contact route needs review before opening Compose.'
        elif selected is None: handoff='Select one reviewed destination.'
        elif not self._ready_route(selected): handoff='This destination needs review before opening Compose.'
        elif not self.tool.currentData(): handoff='Choose a Compose tool.'
        else: handoff='Opening Compose does not send traffic or record an outcome.'
        self.handoff_why.setText(handoff)
        self.reviewed_tools.setVisible(self._progress_mode=='reviewed')
        self.table.setEnabled(not self._busy); self.tool.setEnabled(not self._busy and not locked)
        primary=button_style('primary',self._theme)
        if self.review_button.styleSheet() != ('' if self._review else primary): self.review_button.setStyleSheet('' if self._review else primary)
        if self.handoff_button.styleSheet() != (primary if self._review else ''): self.handoff_button.setStyleSheet(primary if self._review else '')
        self.handoff_button.setEnabled(not (self._progress_mode=='recorded' or locked or hold or problem or self._stale or self._busy or not global_ready or selected is None or not self._ready_route(selected) or not self.tool.currentData()))

        self._sync_progress()

    @staticmethod
    def _profile_key(value):
        if not isinstance(value,(list,tuple)) or len(value)!=2: return None
        if any(not isinstance(pair,(list,tuple)) or len(pair)!=2 or any(type(x) is not int for x in pair) for pair in value): return None
        return tuple(tuple(pair) for pair in value)

    def _invalidate_progress(self):
        if not hasattr(self,'_progress_rows'): return
        self._save_progress_draft()
        self._progress_rows=[]; self._progress_key=None; self._progress_profile=None; self._progress_epoch=''
        self._progress_previous=False; self._progress_next=False; self._history_destination=None
        if not self._progress_error: self._progress_error='Refresh destination progress before recording.'
        self._restore_progress_draft(None)
        if hasattr(self,'progress_history'): self.progress_history.clear()

    def _save_progress_draft(self):
        key=self._progress_key
        if key is None or not hasattr(self,'progress_actor'): return
        draft=(str(self.progress_kind.currentData() or ''),self.progress_actor.text(),self.progress_reason.text())
        if not draft[0] and not draft[2].strip() and draft[1]==self._actor: self._progress_drafts.pop(key,None)
        elif key in self._progress_drafts or len(self._progress_drafts)<MAX_CONTACT_DRAFTS: self._progress_drafts[key]=draft

    def _restore_progress_draft(self,key):
        draft=self._progress_drafts.get(key,('',self._actor if key is not None else '',''))
        with QSignalBlocker(self.progress_kind), QSignalBlocker(self.progress_actor), QSignalBlocker(self.progress_reason):
            self.progress_kind.setCurrentIndex(max(0,self.progress_kind.findData(draft[0])))
            self.progress_actor.setText(draft[1]); self.progress_reason.setText(draft[2])

    def _progress_selection_changed(self):
        self._save_progress_draft()
        row=self.table.currentRow(); selected=self._progress_rows[row] if 0<=row<len(self._progress_rows) else None
        self._progress_key=selected.get('draft_key') if selected else None
        self._history_destination=None; self.progress_history.clear(); self._restore_progress_draft(self._progress_key); self._sync()

    def _progress_edited(self,*_):
        self._save_progress_draft(); self._sync()

    def _discard_progress_draft(self):
        key=self._progress_key
        if self._busy or self._progress_retry or key not in self._progress_drafts: return
        if QMessageBox.question(self,'Discard progress draft?', 'Discard the selected destination’s unrecorded progress?',QMessageBox.Discard | QMessageBox.Cancel,QMessageBox.Cancel) != QMessageBox.Discard: return
        self._progress_drafts.pop(key,None); self._restore_progress_draft(key); self._sync()

    def _request_recorded_progress(self):
        if self.recorded_progress_button.isEnabled(): self.recorded_progress_requested.emit()

    def _request_destination_history(self):
        row=self.table.currentRow(); selected=self._progress_rows[row] if 0<=row<len(self._progress_rows) else None
        if selected and self.progress_history_button.isEnabled():
            self._history_destination=selected['destination_id']; self.destination_history_requested.emit(selected['destination_id'])

    def _request_progress(self):
        row=self.table.currentRow(); selected=self._progress_rows[row] if 0<=row<len(self._progress_rows) else None
        if not selected or not self.progress_button.isEnabled(): return
        actor=self.progress_actor.text().strip(); reason=self.progress_reason.text().strip(); kind=str(self.progress_kind.currentData() or '')
        if self._progress_mode=='recorded': self.saved_preparation_completion_requested.emit(selected['destination_id'],actor,reason)
        else: self.destination_progress_requested.emit(row,kind,actor,reason)

    def set_review_progress(self,review,matches):
        with self._coalesce_state_sync():
            self._set_review_progress(review,matches)

    @contextmanager
    def _coalesce_state_sync(self):
        """Publish one checked snapshot synchronously, then update controls once."""
        self._sync_depth+=1
        try:
            yield
        finally:
            self._sync_depth-=1
            if not self._sync_depth and self._sync_pending:
                self._sync_pending=False
                self._sync()

    def _set_review_progress(self,review,matches):
        previous=self._progress_key
        self.set_review(review)
        if not self._review or self._review != review: return
        profile=self._profile_key(self._review.get('profile_identity')); epoch=self._review.get('source_digest')
        self._progress_rows=[]; self._progress_profile=profile; self._progress_epoch=epoch if isinstance(epoch,str) else ''
        for index,route in enumerate(self._routes):
            match=matches[index] if isinstance(matches,(list,tuple)) and index<len(matches) and isinstance(matches[index],dict) else {}
            kind=match.get('kind'); revision=match.get('revision'); destination=match.get('destination_id')
            checked=(profile is not None and self._profile_key(match.get('profile_identity'))==profile and bool(self._progress_epoch)
                and match.get('epoch_key')==self._progress_epoch and match.get('current_epoch') is True
                and isinstance(destination,str) and bool(destination) and type(revision) is int
                and ((kind=='' and revision==0) or (kind=='prepared' and revision==1) or (kind=='performed' and revision in (1,2))))
            key=(profile,*self._identity,self._progress_epoch,destination) if checked else None
            self._progress_rows.append(dict(destination_id=destination,revision=revision,kind=kind,current_epoch=checked,draft_key=key,checked=checked))
            cell=self.table.item(index,3)
            if cell: cell.setText({'':'Not recorded','prepared':'Prepared','performed':'Performed'}.get(kind,'Not checked') if checked else 'Not checked')
        self._progress_error=''
        self._restore_progress_selection(previous)
        self._sync()

    def _restore_progress_selection(self,key):
        if key is None: return
        for index,row in enumerate(self._progress_rows):
            if row.get('draft_key')==key:
                self.table.selectRow(index); return

    def set_recorded_progress_page(self,payload,page_number=1,has_previous=False):
        payload=deepcopy(payload or {})
        if not self._identity or (payload.get('adoption_id'),payload.get('occurrence_id'))!=self._identity: return
        profile=self._profile_key(payload.get('profile_identity')); epoch=payload.get('epoch_key')
        expected=self._context.get('profile_identity')
        if profile is None or (expected is not None and profile!=self._profile_key(expected)) or not isinstance(epoch,str) or not epoch: return
        items=payload.get('items')
        if not isinstance(items,(list,tuple)): return
        self._save_progress_draft(); previous=self._progress_key; self._progress_key=None; self._progress_mode='recorded'; self._progress_rows=[]
        self._review=None; self._expiry.stop()
        self._progress_profile=profile; self._progress_epoch=epoch; self._progress_page=max(1,page_number) if type(page_number) is int else 1
        self._progress_previous=bool(has_previous); self._progress_next=bool(payload.get('next_cursor')); self._progress_error=''; self._history_destination=None
        with QSignalBlocker(self.table):
            self.table.setRowCount(min(len(items),MAX_ROUTES))
            for index,item in enumerate(items[:MAX_ROUTES]):
                item=item if isinstance(item,dict) else {}; snap=item.get('destination') if isinstance(item.get('destination'),dict) else {}; route=snap.get('route') if isinstance(snap.get('route'),dict) else {}
                destination=snap.get('destination_id'); revision=item.get('revision'); kind=item.get('kind')
                valid=(isinstance(destination,str) and bool(destination) and type(revision) is int and
                       ((kind=='prepared' and revision==1) or (kind=='performed' and revision in (1,2))) and
                       (snap.get('adoption_id'),snap.get('occurrence_id'))==self._identity and isinstance(snap.get('epoch_key'),str))
                current=valid and item.get('current_epoch') is True and snap.get('epoch_key')==epoch
                key=(profile,*self._identity,snap.get('epoch_key'),destination) if valid else None
                self._progress_rows.append(dict(destination_id=destination,revision=revision,kind=kind,current_epoch=current,draft_key=key,checked=valid,route=route))
                scope=_scope_name(route)
                why='Current attempt' if current else 'Earlier attempt · history only'
                for col,text in enumerate((str(route.get('target') or 'Unresolved'),scope,why,{'prepared':'Prepared','performed':'Performed'}.get(kind,'Needs review') if valid else 'Needs review')):
                    cell=QTableWidgetItem(text); cell.setToolTip('<qt>'+escape(text)+'</qt>'); self.table.setItem(index,col,cell)
            self.table.clearSelection(); self.table.setCurrentCell(-1,-1)
        self._restore_progress_draft(None); self.progress_history.clear(); self._restore_progress_selection(previous); self._sync()

    def set_destination_history(self,payload):
        payload=payload or {}; row=self.table.currentRow(); selected=self._progress_rows[row] if 0<=row<len(self._progress_rows) else None
        if not selected or payload.get('destination_id')!=self._history_destination or payload.get('destination_id')!=selected.get('destination_id'): return
        if (payload.get('adoption_id'),payload.get('occurrence_id'))!=self._identity or self._profile_key(payload.get('profile_identity'))!=self._progress_profile: return
        items=payload.get('items');
        if not isinstance(items,(list,tuple)) or len(items)>2: return
        lines=[]
        for event in items:
            if isinstance(event,dict):
                stamp=_instant(event.get('recorded_utc')); when=stamp.strftime('%d %b %Y %H:%M UTC') if stamp else str(event.get('recorded_utc') or 'Time not reported')
                lines.append(' · '.join((str(event.get('kind') or '').capitalize(),when,str(event.get('actor') or ''),str(event.get('reason') or ''))))
        self.progress_history.setText('\n'.join(lines) if lines else 'No destination history recorded.')

    def set_progress_error(self,text):
        self._progress_error=str(text or 'Destination progress needs review.'); self._sync()

    def set_progress_retry(self,value):
        value=bool(value)
        if value == self._progress_retry: return
        self._progress_retry=value; self._sync()

    def progress_recorded(self,receipt,actor,reason,profile_identity=None):
        if not isinstance(receipt,dict): return
        snap=receipt.get('destination') if isinstance(receipt.get('destination'),dict) else {}
        destination=snap.get('destination_id'); kind=receipt.get('kind')
        profile=self._profile_key(profile_identity) if profile_identity is not None else self._progress_profile
        for key,draft in list(self._progress_drafts.items()):
            if key[0]==profile and key[-1]==destination and key[1:3]==(snap.get('adoption_id'),snap.get('occurrence_id')) and key[3]==snap.get('epoch_key') and draft[0]==kind and draft[1].strip()==str(actor).strip() and draft[2].strip()==str(reason).strip():
                self._progress_drafts.pop(key,None)
                if self._progress_key==key: self._restore_progress_draft(key)
        self._progress_error='Refresh destination progress before recording.'; self._sync()

    def _sync_progress(self):
        recorded=self._progress_mode=='recorded'; row=self.table.currentRow()
        selected=self._progress_rows[row] if 0<=row<len(self._progress_rows) else None
        self.recorded_progress_button.setEnabled(bool(self._identity and not self._busy and not self._progress_retry))
        self.recorded_navigation.setVisible(recorded)
        self.progress_page_label.setText(f'Recorded progress · Page {self._progress_page}' + (' · no records on this page' if not self._progress_rows else '') + (' · more available' if self._progress_next else ''))
        self.progress_previous.setEnabled(recorded and self._progress_previous and not self._busy and not self._progress_retry)
        self.progress_next.setEnabled(recorded and self._progress_next and not self._busy and not self._progress_retry)
        self.progress_discard_button.setEnabled(not self._busy and not self._progress_retry and self._progress_key in self._progress_drafts)
        self.progress_history_button.setEnabled(bool(selected and selected.get('checked') and selected.get('revision',0)>0 and not self._busy and not self._progress_retry and not self._progress_error))
        limit=bool(self._progress_key and self._progress_key not in self._progress_drafts and len(self._progress_drafts)>=MAX_CONTACT_DRAFTS)
        kind=str(self.progress_kind.currentData() or '')
        checked=bool(selected and selected.get('checked') and selected.get('current_epoch') and self._progress_key)
        state=selected.get('kind') if selected else None
        valid_kind=(kind in ('prepared','performed') and state=='') or (kind=='performed' and state=='prepared')
        reviewed_ok=bool(not recorded and self._review and not self._stale and not self._task_hold() and 0<=row<len(self._routes) and self._ready_route(self._routes[row]))
        allowed=bool(checked and ((recorded and state=='prepared' and kind=='performed') or (reviewed_ok and valid_kind)))
        if self._progress_retry: why='An earlier progress action is unconfirmed. Retry or resolve it first.'
        elif self._busy: why='Please wait for the current operation.'
        elif self._progress_error: why=self._progress_error
        elif not selected: why='Select a destination to record progress.'
        elif limit: why='The limit of 50 progress drafts is reached. Discard or record an existing draft.'
        elif not checked: why='Progress is not checked or belongs to an earlier attempt.'
        elif state=='performed': why='Performed is already recorded for this destination.'
        elif not allowed: why='Choose an allowed outcome for this destination and its current source.'
        elif not self.progress_actor.text().strip() or not self.progress_reason.text().strip(): why='Enter operator and reason.'
        else: why='Destination progress does not complete the whole task or confirm delivery.'
        self.progress_detail.setText((('Recorded progress · ' if recorded else 'Reviewed destination · ') + {'':'Not recorded','prepared':'Prepared','performed':'Performed'}.get(state,'Not checked')) if selected else 'Select a destination to review progress.')
        draft_present=self._progress_key in self._progress_drafts
        editor=bool(selected and ((checked and state!='performed') or draft_present))
        history=bool(selected and selected.get('checked') and type(selected.get('revision')) is int and selected['revision']>0)
        self.progress_title.setVisible(bool(selected)); self.progress_form.setVisible(editor)
        self.progress_button.setVisible(editor); self.progress_discard_button.setVisible(bool(draft_present))
        self.progress_history_button.setVisible(history); self.progress_actions.setVisible(editor or history or bool(draft_present))
        self.progress_why.setVisible(bool(selected) or bool(self._progress_error and self._progress_error!='Refresh destination progress before recording.') or self._progress_retry)
        self.progress_why.setText(why)
        ready=allowed and not (self._busy or self._progress_retry or self._progress_error or limit) and bool(self.progress_actor.text().strip() and self.progress_reason.text().strip())
        self.progress_button.setEnabled(bool(ready))
        for control in (self.progress_kind,self.progress_actor,self.progress_reason): control.setEnabled(bool(selected and checked and state!='performed' and not self._busy and not self._progress_retry and not limit))

    def _schedule_geometry(self):
        if not self._geometry_pending:
            self._geometry_pending=True; QTimer.singleShot(0,self,self._sync_geometry)

    def set_external_font_guard(self, enabled):
        """Let a containing Work view size the complete static widget tree."""
        self._external_font_guard=bool(enabled)
        self._invalidate_text_guards()

    def _invalidate_text_guards(self):
        self._font_guards_dirty=True
        if self._external_font_guard:
            self.font_guard_invalidated.emit()
        self._schedule_geometry()

    def _sync_geometry(self):
        self._geometry_pending=False; theme=active_app_theme(self._theme)
        if theme!=self._theme:
            self._theme=dict(theme); self.review_button.setStyleSheet(button_style('primary',self._theme)); self.handoff_button.setStyleSheet(button_style('primary',self._theme))
        if self._font_guards_dirty and not self._external_font_guard:
            self._font_guards_dirty=False
            try:
                apply_text_size_accessibility_guards(self,include_widths=False)
            except Exception:
                self._font_guards_dirty=True
                raise
        self.progress_actor.setMaximumWidth(max(200,self.fontMetrics().horizontalAdvance('M'*24)))
        row=max(self.table.verticalHeader().defaultSectionSize(),self.fontMetrics().height())
        height=self.table.horizontalHeader().sizeHint().height()+row*4+2*self.table.frameWidth()
        self.table.setMinimumHeight(height); self.table.setMaximumHeight(height)

    def changeEvent(self,event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange,QEvent.ApplicationFontChange,QEvent.StyleChange) and hasattr(self,'_font_guards_dirty'): self._invalidate_text_guards()
