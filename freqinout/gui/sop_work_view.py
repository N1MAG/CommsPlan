"""Cached SOP work view. The owning controller supplies all data and commands."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from html import escape
from datetime import date, datetime, timedelta, timezone

from PySide6.QtCore import Qt, Signal, QSignalBlocker, QEvent, QTimer, QDateTime, QTimeZone, QTime
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QCheckBox, QComboBox, QDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QScrollArea, QTableWidget, QTableWidgetItem, QHeaderView, QToolButton,
    QVBoxLayout, QWidget, QTextEdit, QDateTimeEdit, QStyle, QSizePolicy)
from freqinout.gui.theme import active_app_theme, apply_text_size_accessibility_guards, button_style


MAX_OUTCOME_DRAFTS = 50

OUTCOMES = (('In progress', 'in_progress'), ('Prepared', 'prepared'),
    ('Performed', 'performed'), ('Skipped', 'skipped'), ('Deferred', 'deferred'),
    ('Failed', 'failed'), ('Reopened', 'reopened'), ('Applicability needs review', 'review_required'))


def _label(text=''):
    label = QLabel(str(text or ''))
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _instant(text):
    try:
        result = datetime.fromisoformat(text.strip())
        if result.tzinfo is None or result.utcoffset() is None:
            return None
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _human_utc(value):
    stamp=_instant(str(value or ''))
    return stamp.strftime('%d %b %Y %H:%M UTC') if stamp else str(value or '')


def _human_local_date(value):
    try: return date.fromisoformat(str(value)).strftime('%d %b %Y')
    except (TypeError, ValueError): return str(value or '')


class SOPWorkView(QDialog):
    refresh_requested = Signal()
    retry_requested = Signal()
    context_selected = Signal(str)
    previous_contexts_toggled = Signal(bool)
    contexts_more_requested = Signal(object)
    task_scope_changed = Signal(bool)
    page_requested = Signal(str)
    task_selected = Signal(str)
    history_requested = Signal(object)
    manual_choices_requested = Signal()
    review_requested = Signal(str, object)
    review_invalidated = Signal()
    register_requested = Signal(str, str)
    outcome_requested = Signal(str, str, str, str)
    return_to_library_requested = Signal()

    def __init__(self, parent=None, theme=None):
        super().__init__(parent)
        self._theme = dict(theme or active_app_theme())
        self._contexts = []; self._context_cursor = None; self._context = {}
        self._items = []; self._selected = None; self._next = None; self._has_previous = False
        self._history_next = None; self._history_stack = [0]; self._stale = False
        self._retry_available=False; self._retry_message=''
        self._review = None; self._review_timer=QTimer(self); self._review_timer.setSingleShot(True); self._review_timer.timeout.connect(self._review_expired); self._manual_choices = {}; self._busy = False; self._committing = False
        self._drafts = {}; self._draft_dirty = False; self._rendered_task_id=''; self._submitted_review=None; self._restoring = False; self._geometry_pending = False
        self._font_guards_dirty=True
        self._sync_depth=0; self._sync_pending=False
        self.setWindowTitle('SOP work')
        outer = QVBoxLayout(self)
        header = QHBoxLayout(); header.addWidget(_label('Review registered tasks and record your work.')); header.addStretch()
        self.done_button = QPushButton('Done'); header.addWidget(self.done_button); outer.addLayout(header)
        self.scroll = QScrollArea(); self.scroll.setWidgetResizable(True); self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll, 1); page = QWidget(); self.scroll.setWidget(page); root = QVBoxLayout(page)
        context_row = QHBoxLayout(); context_row.addWidget(_label('Adopted procedure'))
        self.context_combo = QComboBox(); self.context_combo.setAccessibleName('Adopted procedure'); self.context_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed); self.context_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon); self.context_combo.setMinimumContentsLength(12); context_row.addWidget(self.context_combo, 1)
        root.addLayout(context_row)
        contexts = QHBoxLayout(); self.previous_contexts = QCheckBox('Include previous adoptions'); contexts.addWidget(self.previous_contexts)
        self.more_contexts = QPushButton('More contexts'); contexts.addWidget(self.more_contexts); contexts.addStretch(); root.addLayout(contexts)
        self.status_label = _label('Loading adopted procedures…'); root.addWidget(self.status_label)
        self.retry_message = _label(); root.addWidget(self.retry_message)
        self.retry_button = QPushButton('Retry last action'); root.addWidget(self.retry_button,0,Qt.AlignLeft)
        self.return_button = QPushButton('Return to saved procedures'); root.addWidget(self.return_button, 0, Qt.AlignLeft)
        bar = QHBoxLayout(); self.scope_combo = QComboBox(); self.scope_combo.addItem('All registered tasks', True); self.scope_combo.addItem('Open tasks', False); self.scope_combo.setAccessibleName('Task scope'); bar.addWidget(self.scope_combo); bar.addStretch()
        self.refresh_button = QPushButton('Refresh'); bar.addWidget(self.refresh_button); root.addLayout(bar)
        self.scan_label = _label(); root.addWidget(self.scan_label)
        self.task_body = QWidget(); self.body_layout = QHBoxLayout(self.task_body); self.body_layout.setContentsMargins(0, 0, 0, 0); root.addWidget(self.task_body)
        self.list_box = QWidget(); listing = QVBoxLayout(self.list_box); listing.setContentsMargins(0,0,0,0)
        self.table = QTableWidget(0,3); self.table.setAccessibleName('Registered tasks'); self.table.setHorizontalHeaderLabels(['Task','Due (UTC)','State']); self.table.verticalHeader().hide(); self.table.setSelectionBehavior(QAbstractItemView.SelectRows); self.table.setSelectionMode(QAbstractItemView.SingleSelection); self.table.setEditTriggers(QAbstractItemView.NoEditTriggers); self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.Stretch); self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeToContents); self.table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeToContents); listing.addWidget(self.table)
        pager = QHBoxLayout(); self.prev_button = QPushButton('Previous'); self.page_label = _label('Page 1'); self.next_button = QPushButton('Next'); pager.addWidget(self.prev_button); pager.addWidget(self.page_label); pager.addWidget(self.next_button); pager.addStretch(); listing.addLayout(pager)
        self.detail_box = QWidget(); details = QVBoxLayout(self.detail_box); details.setContentsMargins(0,0,0,0)
        self.detail_title = _label('Select a task'); details.addWidget(self.detail_title)
        self.guidance = QTextEdit(); self.guidance.setReadOnly(True); self.guidance.setAcceptRichText(False); self.guidance.setAccessibleName('Selected task instructions and why'); details.addWidget(self.guidance); details.addStretch()
        self.body_layout.addWidget(self.list_box, 5); self.body_layout.addWidget(self.detail_box, 4)
        from freqinout.gui.sop_work_contacts import SOPWorkContacts
        self.contacts = SOPWorkContacts(self)
        self.contacts.font_guard_invalidated.connect(self._invalidate_text_guards)
        self.contacts.set_external_font_guard(True)
        root.addWidget(self.contacts)
        root.addWidget(_label('Whole-task outcome'))
        self.outcome_why = _label('Select a task to record your outcome. Prepared does not mean Performed or delivered.'); root.addWidget(self.outcome_why)
        form = QFormLayout(); form.setRowWrapPolicy(QFormLayout.WrapLongRows); form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.outcome_combo = QComboBox(); self.outcome_combo.addItem('Choose an outcome…','')
        for title, kind in OUTCOMES: self.outcome_combo.addItem(title,kind)
        self.actor_edit = QLineEdit(); self.actor_edit.setMaxLength(512); self.actor_edit.setAccessibleName('Operator'); self.reason_edit = QLineEdit(); self.reason_edit.setMaxLength(4000); self.reason_edit.setAccessibleName('Reason for outcome')
        form.addRow('Outcome',self.outcome_combo); form.addRow('Operator',self.actor_edit); form.addRow('Reason',self.reason_edit); root.addLayout(form)
        self.outcome_button = QPushButton('Record whole-task outcome'); self.outcome_button.setStyleSheet(button_style('primary',self._theme)); outcome_actions=QHBoxLayout(); outcome_actions.addWidget(self.outcome_button); self.discard_draft_button=QPushButton('Discard selected draft'); outcome_actions.addWidget(self.discard_draft_button); outcome_actions.addStretch(); root.addLayout(outcome_actions)
        self.history_toggle, self.history_panel, history_layout = self._disclosure('History for selected task'); root.addWidget(self.history_toggle,0,Qt.AlignLeft); root.addWidget(self.history_panel)
        self.history_text = _label('Open history to load outcome evidence.'); history_layout.addWidget(self.history_text)
        hp = QHBoxLayout(); self.history_prev = QPushButton('Previous history'); self.history_next = QPushButton('Next history'); hp.addWidget(self.history_prev); hp.addWidget(self.history_next); hp.addStretch(); history_layout.addLayout(hp)
        self.register_toggle, self.register_panel, reg = self._disclosure('Register reminders'); root.addWidget(self.register_toggle,0,Qt.AlignLeft); root.addWidget(self.register_panel)
        reg.addWidget(_label('Review before registering. Refresh does not register reminders.'))
        self.kind_combo = QComboBox(); self.kind_combo.addItem('Calendar','calendar'); self.kind_combo.addItem('One-off reminder','manual'); self.kind_combo.addItem('Linked Local Net','linked'); reg.addWidget(self.kind_combo)
        self.reg_form = QFormLayout(); self.reg_form.setRowWrapPolicy(QFormLayout.WrapLongRows); reg.addLayout(self.reg_form)
        self.start_edit = self._utc_editor(); self.end_edit = self._utc_editor(); self.end_edit.setDateTime(self.start_edit.dateTime().addDays(7)); self.limit_combo = QComboBox(); self.limit_combo.addItem('500',500)
        self.manual_combo = QComboBox(); self.due_edit = self._utc_editor(); self.manual_end_edit = self._utc_editor(); self.manual_end_edit.setDateTime(self.due_edit.dateTime().addSecs(3600)); self.manual_end_check = QCheckBox('Set a window end'); self.linked_combo = QComboBox()
        self._reg_fields = [('Window start (UTC)',self.start_edit),('Window end (UTC)',self.end_edit),('Maximum slots',self.limit_combo),('Manual action',self.manual_combo),('Due (UTC)',self.due_edit),('',self.manual_end_check),('Window end (UTC)',self.manual_end_edit),('Linked action',self.linked_combo)]
        for label, widget in self._reg_fields: self.reg_form.addRow(label,widget)
        self.reg_hint = _label(); reg.addWidget(self.reg_hint)
        self.manual_holds = _label(); reg.addWidget(self.manual_holds)
        self.registration_why = _label(); reg.addWidget(self.registration_why)
        self.review_button = QPushButton('Review reminders'); self.review_button.setStyleSheet(button_style('primary',self._theme)); reg.addWidget(self.review_button,0,Qt.AlignLeft)
        self.review_summary = QTextEdit(); self.review_summary.setReadOnly(True); self.review_summary.setAcceptRichText(False); self.review_summary.setAccessibleName('Reminder review'); self.review_summary.hide(); reg.addWidget(self.review_summary)
        self.reg_actor = QLineEdit(); self.reg_actor.setMaxLength(512); self.reg_actor.setAccessibleName('Registration operator'); self.reg_reason = QLineEdit(); self.reg_reason.setMaxLength(512); self.reg_reason.setAccessibleName('Registration reason')
        reg_form = QFormLayout(); reg_form.addRow('Operator',self.reg_actor); reg_form.addRow('Reason',self.reg_reason); reg.addLayout(reg_form)
        self.register_button = QPushButton('Register reviewed reminders'); self.register_button.setStyleSheet(button_style('primary',self._theme)); reg.addWidget(self.register_button,0,Qt.AlignLeft)
        root.addStretch()
        self.done_button.clicked.connect(self.reject); self.return_button.clicked.connect(self._return_to_library)
        self.register_toggle.toggled.connect(self._register_mode)
        self.context_combo.currentIndexChanged.connect(self._context_changed); self.previous_contexts.toggled.connect(self.previous_contexts_toggled.emit)
        self.more_contexts.clicked.connect(lambda: self.contexts_more_requested.emit(self._context_cursor)); self.scope_combo.currentIndexChanged.connect(lambda _: self.task_scope_changed.emit(bool(self.scope_combo.currentData())))
        self.refresh_button.clicked.connect(self.refresh_requested.emit); self.retry_button.clicked.connect(self.retry_requested.emit); self.prev_button.clicked.connect(lambda: self.page_requested.emit('previous')); self.next_button.clicked.connect(lambda: self.page_requested.emit('next'))
        self.table.itemSelectionChanged.connect(self._selection_changed); self.outcome_button.clicked.connect(self._emit_outcome); self.discard_draft_button.clicked.connect(self._discard_selected_draft)
        for widget in (self.outcome_combo,self.actor_edit,self.reason_edit):
            (widget.currentIndexChanged if isinstance(widget,QComboBox) else widget.textChanged).connect(self._draft_changed)
        self.history_toggle.toggled.connect(self._history_opened); self.history_next.clicked.connect(self._history_forward); self.history_prev.clicked.connect(self._history_back)
        self.kind_combo.currentIndexChanged.connect(self._kind_changed)
        for widget in (self.start_edit,self.end_edit,self.due_edit,self.manual_end_edit): widget.dateTimeChanged.connect(self._arguments_changed)
        self.manual_end_check.toggled.connect(self._arguments_changed)
        for widget in (self.limit_combo,self.manual_combo,self.linked_combo): widget.currentIndexChanged.connect(self._arguments_changed)
        self.review_button.clicked.connect(self._emit_review); self.register_button.clicked.connect(self._emit_registration)
        self.reg_actor.textChanged.connect(self._sync); self.reg_reason.textChanged.connect(self._sync)
        self._kind_changed(); self._sync(); self._schedule_geometry(); self.resize(1000,700)
        for button in self.findChildren(QAbstractButton) + self.findChildren(QComboBox):
            button.setFocusPolicy(Qt.StrongFocus)

    @staticmethod
    def _utc_editor():
        editor=QDateTimeEdit(); editor.setTimeZone(QTimeZone.utc()); editor.setCalendarPopup(True); editor.setDisplayFormat("dd MMM yyyy HH:mm 'UTC'")
        current=QDateTime.currentDateTimeUtc().addSecs(60); current.setTime(QTime(current.time().hour(),current.time().minute())); editor.setDateTime(current); return editor

    @staticmethod
    def _disclosure(title):
        toggle=QToolButton(); toggle.setText(title); toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon); toggle.setArrowType(Qt.RightArrow); toggle.setCheckable(True)
        panel=QWidget(); layout=QVBoxLayout(panel); panel.hide()
        def changed(value):
            panel.setVisible(value); toggle.setArrowType(Qt.DownArrow if value else Qt.RightArrow)
        toggle.toggled.connect(changed)
        return toggle,panel,layout

    def _register_mode(self, expanded):
        self.outcome_button.setStyleSheet('' if expanded else button_style('primary',self._theme))

    def _clear_selection_for_context(self):
        self._save_draft(); self._selected=None; self._items=[]; self._context={}; self._next=None; self._has_previous=False
        with QSignalBlocker(self.table): self.table.setRowCount(0)
        self._render_selected(); self._sync()

    def _context_changed(self, _):
        self._invalidate(); self._clear_selection_for_context(); self.context_selected.emit(self.selected_context_id())

    def selected_context_id(self): return str(self.context_combo.currentData() or '')
    def selected_task_id(self): return str((self._selected or {}).get('occurrence_id') or '')

    def set_contexts(self, rows, next_cursor=None, selected_id=None):
        old_context=self.selected_context_id()
        self._contexts=deepcopy(list(rows or [])); self._context_cursor=deepcopy(next_cursor)
        chosen=selected_id if selected_id is not None else old_context
        if self._contexts == getattr(self,'_displayed_contexts',None) and chosen==old_context:
            self.more_contexts.setEnabled(bool(next_cursor) and not self._busy); self._sync(); return
        self._displayed_contexts=deepcopy(self._contexts)
        with QSignalBlocker(self.context_combo):
            self.context_combo.clear()
            for row in self._contexts:
                text=f"{row.get('name','Procedure')} · {row.get('category','')} · revision {row.get('revision','')}"
                if not row.get('active',False): text+=' · Previous adoption'
                self.context_combo.addItem(text,row.get('adoption_id',''))
            index=self.context_combo.findData(chosen); self.context_combo.setCurrentIndex(index if index>=0 else (-1 if selected_id else (0 if self._contexts else -1)))
        if old_context and self.selected_context_id()!=old_context:
            self._invalidate(); self._clear_selection_for_context()
        if not self._contexts: self.status_label.setText('No adopted procedures. Return to saved procedures to review adoption.')
        self.return_button.setVisible(not self._contexts); self.more_contexts.setEnabled(bool(next_cursor) and not self._busy); self._sync()

    def set_page(self, payload, page_number=1, has_previous=False):
        old=self.selected_task_id(); outer_pos=self.scroll.verticalScrollBar().value(); table_pos=self.table.verticalScrollBar().value()
        same_page=(self.page_label.text()==f'Page {page_number}' and self._context.get('adoption_id')==(payload.get('context') or {}).get('adoption_id') and bool(self.scope_combo.currentData())==payload.get('include_closed',True))
        self._save_draft(); self._stale=False; self._context=deepcopy(payload.get('context') or {}); self._items=deepcopy(payload.get('items') or []); self._next=deepcopy(payload.get('next_cursor')); self._has_previous=has_previous
        with QSignalBlocker(self.scope_combo): self.scope_combo.setCurrentIndex(0 if payload.get('include_closed',True) else 1)
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self._items))
            for row,item in enumerate(self._items):
                metadata=item.get('metadata') or {}; title=str(metadata.get('title') or 'Task'); state=str(item.get('effective_status') or item.get('status') or '')
                due=_instant(str(item.get('due_utc') or '')); due_text=due.strftime('%d %b %Y %H:%M') if due else ''
                for col,text in enumerate((title,due_text,state)):
                    cell=QTableWidgetItem(text); cell.setToolTip('<qt>'+escape(text)+'</qt>'); self.table.setItem(row,col,cell)
            index=next((i for i,x in enumerate(self._items) if x.get('occurrence_id')==old),-1)
            if index>=0: self.table.selectRow(index)
            else: self.table.clearSelection()
        self._selected=next((x for x in self._items if x.get('occurrence_id')==old),None)
        self.page_label.setText(f'Page {page_number}'); self.scan_label.setText('More tasks may remain. Continue checking.' if payload.get('scan_incomplete') else ('No registered tasks in this scope.' if not self._items else ''))
        self.next_button.setText('Continue checking' if payload.get('scan_incomplete') else 'Next')
        self._populate_linked(); self._render_selected(); self._sync()
        if same_page and self.selected_task_id()==old:
            self.table.verticalScrollBar().setValue(table_pos); self.scroll.verticalScrollBar().setValue(outer_pos)

    def _selection_changed(self):
        self._save_draft(); rows=self.table.selectionModel().selectedRows(); index=rows[0].row() if rows else -1
        self._selected=self._items[index] if 0<=index<len(self._items) else None; self._history_stack=[0]; self._history_next=None; self.history_text.setText('Open history to load outcome evidence.')
        self.history_toggle.setChecked(False); self._render_selected(); self._sync()
        if self._selected: self.task_selected.emit(self.selected_task_id())

    def _save_draft(self):
        if self.selected_task_id() and not self._restoring and self._draft_dirty:
            identity=self.selected_task_id()
            if identity in self._drafts or len(self._drafts)<MAX_OUTCOME_DRAFTS:
                self._drafts[identity] = (self.outcome_combo.currentData(),self.actor_edit.text(),self.reason_edit.text())

    def _render_selected(self):
        self.contacts.set_task(self._context, self._selected, self.actor_edit.text())
        item=self._selected or {}; meta=item.get('metadata') or {}; self.detail_title.setText(str(meta.get('title') or 'Select a task'))
        parts=[]
        for key,title in (('common_instructions','Common instructions'),('instructions','Instructions'),('completion_text','Completion guidance')):
            if meta.get(key): parts.append(title+'\n'+str(meta[key]))
        if item.get('source_reason'): parts.append('Why\n'+str(item['source_reason']))
        elif item: parts.append('Why\nRegistered reminder from the adopted procedure.')
        content='\n\n'.join(parts); same=self._rendered_task_id==self.selected_task_id()
        if self.guidance.toPlainText()!=content:
            bar=self.guidance.verticalScrollBar(); position=bar.value(); cursor=self.guidance.textCursor().position()
            self.guidance.setPlainText(content)
            if same:
                cur=self.guidance.textCursor(); cur.setPosition(min(cursor,len(content))); self.guidance.setTextCursor(cur); bar.setValue(position)
        self._rendered_task_id=self.selected_task_id()
        draft=self._drafts.get(self.selected_task_id(),('',self.actor_edit.text(),'')); self._restoring=True
        with QSignalBlocker(self.outcome_combo), QSignalBlocker(self.actor_edit), QSignalBlocker(self.reason_edit):
            self.outcome_combo.setCurrentIndex(max(0,self.outcome_combo.findData(draft[0]))); self.actor_edit.setText(draft[1]); self.reason_edit.setText(draft[2])
        self._restoring=False; self._draft_dirty=self.selected_task_id() in self._drafts

    def _draft_changed(self,*_):
        if not self._restoring and self.selected_task_id(): self._draft_dirty=True
        self._save_draft(); self._sync()
    def _discard_selected_draft(self):
        identity=self.selected_task_id()
        if identity not in self._drafts or self._committing: return
        if QMessageBox.question(self,'Discard outcome draft?', 'Discard the selected unrecorded outcome draft?',QMessageBox.Discard | QMessageBox.Cancel,QMessageBox.Cancel) != QMessageBox.Discard: return
        self._drafts.pop(identity,None); self._draft_dirty=False; self._restoring=True
        with QSignalBlocker(self.reason_edit), QSignalBlocker(self.outcome_combo): self.reason_edit.clear(); self.outcome_combo.setCurrentIndex(0)
        self._restoring=False; self._sync()

    def _emit_outcome(self):
        if self.outcome_button.isEnabled(): self.outcome_requested.emit(self.selected_task_id(),str(self.outcome_combo.currentData()),self.actor_edit.text().strip(),self.reason_edit.text().strip())

    def _history_opened(self, value):
        if value and self.selected_task_id(): self._history_stack=[0]; self.history_requested.emit(0)
        self._sync()
    def _history_forward(self):
        if self._history_next is not None: self._history_stack.append(self._history_next); self.history_requested.emit(self._history_next); self._sync()
    def _history_back(self):
        if len(self._history_stack)>1: self._history_stack.pop(); self.history_requested.emit(self._history_stack[-1]); self._sync()
    def set_history(self,payload):
        events=payload.get('events') or []; self._history_next=payload.get('next_cursor')
        names=dict((kind,title) for title,kind in OUTCOMES)
        entries='\n'.join(' · '.join(str(x) for x in (names.get(e.get('kind'),str(e.get('kind') or '').replace('_',' ').capitalize()),e.get('actor') or '',_human_utc(e.get('recorded_at')),e.get('reason') or '',('Attempt: '+str(e['attempt_id'])) if e.get('attempt_id') else '') if x) for e in events)
        self.history_text.setText((entries or 'No recorded outcomes on this page.')+'\nPrepared is not Performed and does not confirm a receipt.'); self._sync()

    def _populate_linked(self):
        previous=self.linked_combo.currentData()
        with QSignalBlocker(self.linked_combo):
            self.linked_combo.clear(); self.linked_combo.addItem('Choose a linked action…','')
            for action in self._context.get('actions',[]):
                if action.get('kind')=='linked_occurrence': self.linked_combo.addItem(str(action.get('title') or 'Action'),action.get('action_id'))
            self.linked_combo.setCurrentIndex(max(0,self.linked_combo.findData(previous)))
    def set_manual_choices(self,payload):
        self._manual_choices=deepcopy(payload or {}); previous=self.manual_combo.currentData()
        with QSignalBlocker(self.manual_combo):
            self.manual_combo.clear(); self.manual_combo.addItem('Choose a manual action…','')
            for row in self._manual_choices.get('steps',[]): self.manual_combo.addItem(str(row.get('title') or 'Action'),row.get('action_id'))
            self.manual_combo.setCurrentIndex(max(0,self.manual_combo.findData(previous)))
        self._show_manual_holds(); self._sync()
    def _show_manual_holds(self):
        ids={row.get('action_id') for row in self._context.get('actions',[]) if row.get('kind')=='manual'}
        holds=[row for row in self._manual_choices.get('needs_review',[]) if row.get('action_id') in ids]
        self.manual_holds.setText('\n'.join('Needs review: '+str(row.get('title') or 'Action')+' · '+str(row.get('reason') or 'Review required.') for row in holds[:200]))
        self.manual_holds.setVisible(self.kind_combo.currentData()=='manual' and bool(holds))
    def _kind_changed(self,*_):
        kind=self.kind_combo.currentData()
        for index,(_,widget) in enumerate(self._reg_fields):
            visible=(index<3 if kind=='calendar' else 3<=index<=6 if kind=='manual' else index==7)
            widget.setVisible(visible)
            label=self.reg_form.labelForField(widget)
            if label is not None: label.setVisible(visible)
        self.manual_end_edit.setEnabled(self.manual_end_check.isChecked()); self.reg_hint.setText('Up to 56 days and 500 slots, shown in UTC.' if kind=='calendar' else 'Choose an action and UTC time.' if kind=='manual' else 'Uses the Local Net occurrence frozen in the adopted revision.')
        self._invalidate(); self._show_manual_holds()
        if kind=='manual': self.manual_choices_requested.emit()
        self._sync()
    def _arguments_changed(self,*_): self.manual_end_edit.setEnabled(self.manual_end_check.isChecked()); self._invalidate(); self._sync()
    def _invalidate(self):
        if self._review is not None:
            self._review=None; self._review_timer.stop(); self.review_summary.clear(); self.review_summary.hide(); self.review_invalidated.emit()
    def _review_expired(self):
        self._invalidate(); self.review_summary.setPlainText('Review expired. Review reminders again before registering.'); self.review_summary.show(); self._sync()
    def registration_args(self):
        kind=str(self.kind_combo.currentData()); args={}
        if kind=='calendar':
            start,end=self.start_edit.dateTime().toPython().replace(tzinfo=timezone.utc),self.end_edit.dateTime().toPython().replace(tzinfo=timezone.utc)
            if not start or not end or not timedelta(0)<end-start<=timedelta(days=56): return kind,None
            args=dict(window_start=start.isoformat(),window_end=end.isoformat(),limit=int(self.limit_combo.currentData()))
        elif kind=='manual':
            due=self.due_edit.dateTime().toPython().replace(tzinfo=timezone.utc); end=self.manual_end_edit.dateTime().toPython().replace(tzinfo=timezone.utc) if self.manual_end_check.isChecked() else None
            if not self.manual_combo.currentData() or not due or (end and not timedelta(0)<end-due<=timedelta(days=1)): return kind,None
            args=dict(action_id=self.manual_combo.currentData(),due_utc=due.isoformat(),window_end=end.isoformat() if end else None)
        else:
            if not self.linked_combo.currentData(): return kind,None
            args=dict(action_id=self.linked_combo.currentData())
        return kind,args
    def _emit_review(self):
        kind,args=self.registration_args()
        if self.review_button.isEnabled() and args is not None: self.review_requested.emit(kind,args)
    def _emit_registration(self):
        if not self.register_button.isEnabled(): return
        self._submitted_review=deepcopy(self._review); self._submitted_args=deepcopy(self.registration_args()); self._submitted_context=self.selected_context_id()
        self.register_requested.emit(self.reg_actor.text().strip(),self.reg_reason.text().strip())
    def set_review(self,envelope):
        self._review=deepcopy(envelope); self._review_timer.stop()
        reviewed=_instant(str((envelope or {}).get('reviewed_utc') or ''))
        if reviewed:
            remaining=(reviewed+timedelta(minutes=5)-datetime.now(timezone.utc)).total_seconds()
            if remaining<=0: self._review_expired(); return
            self._review_timer.start(max(1,int(remaining*1000)))
        data=(envelope or {}).get('data') or {}; items=data.get('items') or []
        lines=[f"Review ready · {len(items)} calendar item(s). Review expires after five minutes."] if (envelope or {}).get('kind')=='calendar' else ['Review ready. Review expires after five minutes.']
        for row in items[:500]:
            meta=row.get('metadata') or {}; slot=meta.get('calendar') or {}
            lines.append(' · '.join(str(x) for x in (meta.get('title','Task'),_human_utc(row.get('due_utc')),_human_local_date(slot.get('local_date','')),slot.get('local_time',''),slot.get('timezone',''),('UTC offset '+str(slot['utc_offset'])) if slot.get('utc_offset') else '') if x))
        for row in (data.get('needs_review') or [])[:500]: lines.append('Needs review: '+str(row.get('reason') or row.get('title') or row))
        if any((row.get('metadata') or {}).get('calendar',{}).get('gap_adjusted') for row in items[:500]): lines.append('A local time was adjusted for a daylight saving time gap; the displayed resolved time and offset apply.')
        if data.get('truncated'): lines.append('Additional slots were omitted; narrow the review window.')

        for condition in list(((envelope or {}).get('conditions') or {}).values())[:200]:
            lines.append(' · '.join(str(condition.get(k) or '') for k in ('state','reason')).strip(' ·'))
        if data.get('item'):
            item=data['item']; meta=item.get('metadata') or {}; lines.append(' · '.join(str(x) for x in (meta.get('title','Task'),_human_utc(item.get('due_utc')),_human_utc(item.get('window_end_utc')))))
        if data.get('step'):
            lines.append(' · '.join(str(x) for x in (data['step'].get('title','Task'),_human_utc(data.get('due_utc')),_human_utc(data.get('window_end'))) if x))
        if data.get('linked_source'):
            source=data['linked_source']; lines.append(' · '.join(str(x) for x in (source.get('name',''),_human_utc(source.get('start_utc')),_human_utc(source.get('end_utc')),source.get('timezone',''),source.get('where_text','')) if x))
        self.review_summary.setPlainText('\n'.join(lines)); self.review_summary.show(); self._sync()
    def clear_review(self): self._review=None; self._review_timer.stop(); self.review_summary.clear(); self.review_summary.hide(); self._sync()
    @contextmanager
    def publication_update(self):
        """Apply a cached read atomically to controls without yielding to Qt."""
        with self.contacts._coalesce_state_sync():
            self._sync_depth+=1
            try:
                yield
            finally:
                self._sync_depth-=1
                if not self._sync_depth and self._sync_pending:
                    self._sync_pending=False
                    self._sync()
    def set_busy(self,busy,committing=False):
        busy=bool(busy); committing=bool(committing)
        if (busy,committing)==(self._busy,self._committing): return
        self._busy=busy; self._committing=committing; self._sync()
    def set_retry_available(self,available,message=''):
        self._retry_available=bool(available); self._retry_message=str(message or ''); self._sync()
    def set_status(self,text): self.status_label.setText(str(text or ''))
    def set_stale(self,text):
        self._stale=True; self._invalidate(); self.contacts.set_stale(text); self.status_label.setText(str(text or 'Refresh required.')); self._sync()
    def set_actor(self,text):
        if not self.actor_edit.text().strip() and not self._draft_limit_reached(): self.actor_edit.setText(str(text or ''))
        if not self.reg_actor.text().strip(): self.reg_actor.setText(str(text or ''))
    def outcome_recorded(self,occurrence_id, *, actor=None, reason=None, kind=None):
        identity=str(occurrence_id); self._save_draft()
        previous=self._drafts.get(identity); legacy=actor is None and reason is None and kind is None
        matches=legacy or bool(previous and previous[0]==kind and previous[1].strip()==str(actor or '').strip() and previous[2].strip()==str(reason or '').strip())
        if matches:
            self._drafts.pop(identity,None)
            if self.selected_task_id()==identity:
                self._draft_dirty=False; self._restoring=True
                with QSignalBlocker(self.reason_edit), QSignalBlocker(self.outcome_combo): self.reason_edit.clear(); self.outcome_combo.setCurrentIndex(0)
                self._restoring=False
        self._sync()
    def registration_recorded(self,result, *, context_id=None, actor=None, reason=None):
        legacy=context_id is None and actor is None and reason is None
        same_context=self.selected_context_id()==str(context_id or '')
        same_fields=self.reg_actor.text().strip()==str(actor or '').strip() and self.reg_reason.text().strip()==str(reason or '').strip()
        same_args=getattr(self,'_submitted_args',None)==self.registration_args()
        same_review=self._review is None or self._review==self._submitted_review
        matches=legacy or (same_context and same_fields and same_args and same_review)
        if matches:
            self.clear_review(); self.reg_reason.clear()
        lines=['Registration recorded.']
        for key,label in (('inserted','New reminders'),('existing','Already registered'),('retained','Original work retained'),('needs_review','Work needing review'),('unresolved_actions','Actions unresolved')):
            if key in result: lines.append(f"{label}: {result[key]}")
        if result.get('retained'): lines.append('Original work remains available for review.')
        if result.get('needs_review') or result.get('unresolved_actions'): lines.append('Review the listed work and source guidance before continuing.')
        if result.get('truncated'): lines.append('The review was incomplete; narrow the window and review again.')
        if matches:
            self.review_summary.setPlainText('\n'.join(lines)); self.review_summary.show()
        else:
            self.status_label.setText(' '.join(lines))
        self._sync()
    def _draft_limit_reached(self):
        return bool(self.selected_task_id() and self.selected_task_id() not in self._drafts and len(self._drafts)>=MAX_OUTCOME_DRAFTS)
    def _sync(self,*_):
        if self._sync_depth:
            self._sync_pending=True
            return
        self.contacts.set_busy(self._busy or self._committing)
        self.contacts.set_progress_retry(self._retry_available)
        selected=bool(self._selected); item=self._selected or {}; kind=self.outcome_combo.currentData()
        prior=bool(item.get('context_history')); hold=selected and (not item.get('source_current',True) or item.get('effective_status') in ('Superseded','Applicability needs review'))
        allowed=selected and not prior and (not hold or kind in ('performed','skipped'))
        if self._retry_available: why='An earlier action is unconfirmed. Retry it or resolve it before recording another outcome.'
        elif self._draft_limit_reached(): why='The limit of 50 unrecorded outcome drafts is reached. Record or discard an existing draft before starting another.'
        elif self._stale: why='The displayed task data is stale. Refresh before recording work.'
        elif prior: why='Previous adoption history: open its current procedure to record work.'
        elif hold: why=str(item.get('source_reason') or 'Source needs review.')+' Only Performed or Skipped can close original work.'
        else: why='This records the whole task. Destination progress is separate; neither confirms delivery.'
        self.outcome_why.setText(why)
        ready=allowed and not self._stale and not self._retry_available and not self._draft_limit_reached() and bool(kind) and bool(self.actor_edit.text().strip()) and bool(self.reason_edit.text().strip())
        self.outcome_button.setEnabled(bool(ready and not self._busy)); self.discard_draft_button.setEnabled(self.selected_task_id() in self._drafts and not self._busy); self.done_button.setEnabled(not self._committing); self.return_button.setEnabled(not self._busy)
        self.retry_button.setVisible(self._retry_available); self.retry_message.setVisible(self._retry_available); self.retry_message.setText(self._retry_message or 'The last action is unconfirmed. Retry it before starting another commit.'); self.retry_button.setEnabled(self._retry_available and not self._busy)
        self.refresh_button.setEnabled(not self._busy); self.context_combo.setEnabled(not self._busy); self.previous_contexts.setEnabled(not self._busy); self.scope_combo.setEnabled(not self._busy)
        self.more_contexts.setEnabled(bool(self._context_cursor) and not self._busy); self.prev_button.setEnabled(self._has_previous and not self._busy); self.next_button.setEnabled(bool(self._next) and not self._busy)
        self.table.setEnabled(not self._busy)
        for widget in (self.outcome_combo,self.actor_edit,self.reason_edit): widget.setEnabled(not self._committing and not self._draft_limit_reached())
        self.history_toggle.setEnabled(selected and not self._busy); self.history_prev.setEnabled(len(self._history_stack)>1 and not self._busy); self.history_next.setEnabled(self._history_next is not None and not self._busy)
        valid=self.registration_args()[1] is not None; active=bool(self._context.get('active',False)) and not self._stale
        self.review_button.setVisible(self._review is None); self.register_button.setVisible(self._review is not None)
        self.kind_combo.setEnabled(not self._committing)
        for _,widget in self._reg_fields: widget.setEnabled(not self._committing and (widget is not self.manual_end_edit or self.manual_end_check.isChecked()))
        self.reg_actor.setEnabled(not self._committing); self.reg_reason.setEnabled(not self._committing)
        self.review_button.setEnabled(active and valid and not self._retry_available and not self._busy); self.register_button.setEnabled(active and not self._retry_available and self._review is not None and bool(self.reg_actor.text().strip()) and bool(self.reg_reason.text().strip()) and not self._busy)
        if self._busy: reg_why='Please wait for the current action.'
        elif self._retry_available: reg_why='Recover the last unconfirmed action before reviewing or registering another.'
        elif self._stale: reg_why='Refresh the stale procedure before reviewing or registering.'
        elif not active: reg_why='Use the current adopted revision to register reminders.'
        elif self._review is None and not valid: reg_why='Choose an action and valid time or calendar window.'
        elif self._review is not None and (not self.reg_actor.text().strip() or not self.reg_reason.text().strip()): reg_why='Enter operator and reason to register.'
        else: reg_why=''
        self.registration_why.setText(reg_why)
    def _can_leave(self):
        if self._committing: return False
        if self._retry_available or self.contacts.has_notes() or self.reg_reason.text().strip() or any(str(draft[2]).strip() for draft in self._drafts.values()):
            message=('The last action is unconfirmed. Closing loses the current retry recovery information. ' if self._retry_available else '')
            if self.contacts.has_notes() or self.reg_reason.text().strip() or any(str(draft[2]).strip() for draft in self._drafts.values()): message+='Unrecorded outcome, contact or registration drafts will be discarded. '
            return QMessageBox.question(self,'Leave SOP work?', message+'Leave anyway?',QMessageBox.Discard | QMessageBox.Cancel,QMessageBox.Cancel) == QMessageBox.Discard
        return True
    def can_change_profile(self):
        return not (self._retry_available or self.contacts.has_draft() or self.reg_reason.text().strip()
                    or any(str(draft[2]).strip() for draft in self._drafts.values()))
    def reset_profile(self):
        """Clean refresh only; notes from another profile must remain in place."""
        if not self.can_change_profile():
            raise ValueError('Retain the previous profile notes before reopening SOP work.')
        self._clear_selection_for_context(); self._drafts.clear()
        self.contacts.reset_profile()
        self.actor_edit.clear(); self.reg_actor.clear()
    def _return_to_library(self):
        if self._can_leave(): self.return_to_library_requested.emit()
    def reject(self):
        if self._can_leave(): super().reject()
    def closeEvent(self,event):
        if self._committing: event.ignore(); return
        super().closeEvent(event)
    def _schedule_geometry(self):
        if not self._geometry_pending:
            self._geometry_pending=True; QTimer.singleShot(0,self,self._sync_geometry)
    def _invalidate_text_guards(self):
        self._font_guards_dirty=True
        self._schedule_geometry()
    def _sync_geometry(self):
        self._geometry_pending=False
        new_theme=active_app_theme(self._theme)
        if new_theme != self._theme:
            self._theme=dict(new_theme); self._register_mode(self.register_toggle.isChecked()); self.review_button.setStyleSheet(button_style('primary',self._theme)); self.register_button.setStyleSheet(button_style('primary',self._theme))
        if self._font_guards_dirty:
            self._font_guards_dirty=False
            try:
                apply_text_size_accessibility_guards(self,include_widths=False)
            except Exception:
                self._font_guards_dirty=True
                raise
        fm=self.fontMetrics(); row=max(self.table.verticalHeader().defaultSectionSize(),fm.height()+self.style().pixelMetric(QStyle.PM_FocusFrameVMargin)*2)
        self.table.setMinimumHeight(self.table.horizontalHeader().sizeHint().height()+row*3+self.table.frameWidth()*2)
        self.table.setMaximumHeight(self.table.horizontalHeader().sizeHint().height()+row*6+self.table.frameWidth()*2)
        self.guidance.setMinimumHeight(fm.lineSpacing()*4+fm.height()); self.guidance.setMaximumHeight(fm.lineSpacing()*9+fm.height()); self.review_summary.setMinimumHeight(fm.lineSpacing()*3+fm.height()); self.review_summary.setMaximumHeight(fm.lineSpacing()*8+fm.height())
        self.body_layout.setDirection(QVBoxLayout.TopToBottom if self.width()<fm.horizontalAdvance('M')*100 else QHBoxLayout.LeftToRight)
    def resizeEvent(self,event): super().resizeEvent(event); self._schedule_geometry()
    def changeEvent(self,event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange,QEvent.ApplicationFontChange,QEvent.StyleChange) and hasattr(self,'_font_guards_dirty'): self._invalidate_text_guards()
