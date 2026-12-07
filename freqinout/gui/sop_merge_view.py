"""Cached source-update review; the controller owns every source and command."""
from __future__ import annotations

from copy import deepcopy
from html import escape

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QButtonGroup, QDialog, QHBoxLayout,
    QHeaderView, QLabel, QPushButton, QRadioButton, QScrollArea, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget, QBoxLayout)

from freqinout.gui.collapsible_section import CollapsibleSection
from freqinout.gui.responsive_geometry import NaturalWrapLabel, WrappingControlLayout
from freqinout.gui.theme import active_app_theme, apply_text_size_accessibility_guards, button_style, label_style

PAGE_SIZE = 25


def _text(value=''):
    label=NaturalWrapLabel(str(value or '')); label.setTextFormat(Qt.PlainText); label.setWordWrap(True)
    return label


class SOPSourceUpdateView(QDialog):
    """Present worker-prepared pages without reading, comparing or saving data."""
    choose_requested=Signal()
    compare_requested=Signal()
    choice_requested=Signal(str,str)
    create_requested=Signal()
    open_created_requested=Signal()

    def __init__(self,theme=None,parent=None):
        super().__init__(parent)
        self._theme=dict(theme or active_app_theme()); self._source_name=''; self._projection={}; self._changes=[]
        self._list_page=0; self._selected_id=''; self._word_pages={'current':0,'updated':0,'technical':0}
        self._pending=False; self._stale=False; self._error=''; self._committing=False; self._created=False; self._can_open=False
        self._reason=''; self._invalid=''; self._create_error=''; self._geometry_pending=False
        self.setWindowTitle('Review source update')
        root=QVBoxLayout(self)
        self.scroll=QScrollArea(); self.scroll.setWidgetResizable(True); self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff); root.addWidget(self.scroll,1)
        page=QWidget(); self.scroll.setWidget(page); content=QVBoxLayout(page)
        self.context_label=_text('Select a source update to compare.'); self.context_label.setStyleSheet(label_style('text',self._theme,weight=700)); content.addWidget(self.context_label)
        self.source_label=_text('No source file selected.'); content.addWidget(self.source_label)
        source_controls=QWidget(); source_flow=WrappingControlLayout(source_controls,alignment=Qt.AlignLeft,constrain_width=True)
        self.choose_button=QPushButton('Choose source file…'); self.compare_button=QPushButton('Compare source')
        source_flow.addWidget(self.choose_button); source_flow.addWidget(self.compare_button); content.addWidget(source_controls)
        self.status_label=_text('Choose a source file, then compare it with the saved procedure.'); content.addWidget(self.status_label)
        self.blockers_label=_text(); content.addWidget(self.blockers_label)
        self.empty_label=_text('No changes to show yet.'); content.addWidget(self.empty_label)
        self.body=QWidget(); self.body_layout=QHBoxLayout(self.body); self.body_layout.setContentsMargins(0,0,0,0); content.addWidget(self.body)
        self.list_box=QWidget(); listing=QVBoxLayout(self.list_box); listing.setContentsMargins(0,0,0,0); listing.addWidget(_text('Changes to review'))
        self.list=QTreeWidget(); self.list.setAccessibleName('Source changes'); self.list.setHeaderLabels(['Change','Decision']); self.list.setRootIsDecorated(False)
        self.list.setSelectionBehavior(QAbstractItemView.SelectRows); self.list.setSelectionMode(QAbstractItemView.SingleSelection); self.list.setEditTriggers(QAbstractItemView.NoEditTriggers); self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.header().setSectionResizeMode(0,QHeaderView.Stretch); self.list.header().setSectionResizeMode(1,QHeaderView.ResizeToContents); listing.addWidget(self.list)
        lp=QHBoxLayout(); self.list_previous=QPushButton('Previous changes'); self.list_count=_text('Page 1 of 1'); self.list_next=QPushButton('Next changes')
        lp.addWidget(self.list_previous);lp.addWidget(self.list_count);lp.addWidget(self.list_next);lp.addStretch();listing.addLayout(lp); listing.addStretch()
        self.detail_box=QWidget(); details=QVBoxLayout(self.detail_box); details.setContentsMargins(0,0,0,0)
        self.detail_title=_text('Select a change to review its wording.'); self.detail_title.setStyleSheet(label_style('text',self._theme,weight=700)); details.addWidget(self.detail_title)
        self.detail_why=_text(); details.addWidget(self.detail_why)
        self.current_title=_text('Current'); details.addWidget(self.current_title); self.current_text=_text(); self.current_text.setTextInteractionFlags(Qt.TextSelectableByMouse); details.addWidget(self.current_text)
        self.current_previous,self.current_count,self.current_next=self._page_controls(details,'current')
        self.updated_title=_text('Updated source'); details.addWidget(self.updated_title); self.updated_text=_text(); self.updated_text.setTextInteractionFlags(Qt.TextSelectableByMouse); details.addWidget(self.updated_text)
        self.updated_previous,self.updated_count,self.updated_next=self._page_controls(details,'updated')
        self.decision_label=_text('Choose how to handle this change.'); details.addWidget(self.decision_label)
        self.current_choice=QRadioButton('Keep current'); self.updated_choice=QRadioButton('Use update'); self.choice_group=QButtonGroup(self); self.choice_group.setExclusive(True); self.choice_group.addButton(self.current_choice);self.choice_group.addButton(self.updated_choice)
        choice_row=QWidget(); choices=WrappingControlLayout(choice_row,alignment=Qt.AlignLeft,constrain_width=True);choices.addWidget(self.current_choice);choices.addWidget(self.updated_choice);details.addWidget(choice_row)
        self.technical=CollapsibleSection('Technical details'); self.technical_body=QWidget(); technical=QVBoxLayout(self.technical_body); technical.setContentsMargins(0,0,0,0)
        self.technical_text=_text(); self.technical_text.setTextInteractionFlags(Qt.TextSelectableByMouse); technical.addWidget(self.technical_text)
        self.technical_previous,self.technical_count,self.technical_next=self._page_controls(technical,'technical')
        self.technical.layout().addWidget(self.technical_body); self.technical_body.hide(); self.technical.toggled.connect(self.technical_body.setVisible); details.addWidget(self.technical); details.addStretch()
        self.body_layout.addWidget(self.list_box,2);self.body_layout.addWidget(self.detail_box,3);content.addStretch()
        self.footer_why=_text('A new inactive procedure is created; the original and current draft are retained.');root.addWidget(self.footer_why)
        actions=QWidget(); action_flow=WrappingControlLayout(actions,alignment=Qt.AlignRight,constrain_width=True)
        self.close_button=QPushButton('Close'); self.open_button=QPushButton('Open updated procedure'); self.create_button=QPushButton('Create updated procedure')
        self.create_button.setStyleSheet(button_style('primary',self._theme));action_flow.addWidget(self.close_button);action_flow.addWidget(self.open_button);action_flow.addWidget(self.create_button);root.addWidget(actions)
        self.choose_button.clicked.connect(self.choose_requested.emit);self.compare_button.clicked.connect(self.compare_requested.emit)
        self.close_button.clicked.connect(self.reject); self.open_button.clicked.connect(self.open_created_requested.emit);self.create_button.clicked.connect(self.create_requested.emit)
        self.list.currentItemChanged.connect(self._selected);self.list_previous.clicked.connect(lambda:self._change_list_page(-1));self.list_next.clicked.connect(lambda:self._change_list_page(1))
        self.current_choice.clicked.connect(lambda:self._choose('current'));self.updated_choice.clicked.connect(lambda:self._choose('update'))
        # Include existing review buttons in Cocoa keyboard traversal without
        # changing the operator's OS keyboard preferences.
        for button in self.findChildren(QAbstractButton):
            button.setFocusPolicy(Qt.StrongFocus)
        self.detail_box.hide();self._sync();self._schedule_geometry();self.resize(1000,700)

    def _page_controls(self,parent,kind):
        row=QHBoxLayout(); previous=QPushButton('Previous'); count=_text('Page 1 of 1'); next_button=QPushButton('Next')
        for control in (previous,count,next_button): row.addWidget(control)
        row.addStretch(); parent.addLayout(row)
        previous.setAccessibleName('Previous '+kind+' wording page');next_button.setAccessibleName('Next '+kind+' wording page')
        previous.clicked.connect(lambda:self._change_word_page(kind,-1));next_button.clicked.connect(lambda:self._change_word_page(kind,1))
        return previous,count,next_button

    def set_source_name(self,text):
        value=str(text or '')
        if value != self._source_name and (self._projection or self._pending):
            self._pending=False;self._stale=True;self._error='';self._reason='Source file changed. Compare it again before creating an update.'
        self._source_name=value;self.source_label.setText(value or 'No source file selected.');self._sync()

    def set_projection(self,data):
        """Publish detached display data and retain stable selection and viewport."""
        projection=deepcopy(data or {}); old_id=self._selected_id; old_context=self._projection.get('context'); old_scroll=self.scroll.verticalScrollBar().value();old_list_scroll=self.list.verticalScrollBar().value();old_focus=self.focusWidget()
        self._projection=projection; all_changes=list(projection.get('changes') or []); self._changes=all_changes[:1000]
        self._invalid=('Too many changes to display safely. Compare a supported source update.' if len(all_changes)>1000 else '')
        if not self._invalid and any(len(str(page))>6000 for row in self._changes for key in ('current_pages','updated_pages','technical_pages') for page in (row.get(key) or [])):
            self._invalid='A comparison page exceeds the supported size. Compare the source again.'
        self._pending=False;self._stale=False;self._error='';self._create_error='';self._reason=''
        same=old_context==projection.get('context')
        ids=[str(row.get('change_id') or '') for row in self._changes]
        if not same:
            self._selected_id='';self._list_page=0;self._word_pages=dict(current=0,updated=0,technical=0)
        elif old_id and old_id in ids:
            self._selected_id=old_id;self._list_page=ids.index(old_id)//PAGE_SIZE
        else:
            self._selected_id='';self._list_page=min(self._list_page,max(0,(len(ids)-1)//PAGE_SIZE))
        self._render_list();self._render_detail();self._sync()
        if same:
            self.scroll.verticalScrollBar().setValue(old_scroll);self.list.verticalScrollBar().setValue(old_list_scroll)
            if old_focus is not None and old_focus.isVisible() and old_focus.isEnabled(): old_focus.setFocus(Qt.OtherFocusReason)

    def set_pending(self,message): self._pending=True;self._error='';self._reason=str(message or 'Updating the comparison…');self._sync()
    def mark_stale(self,message): self._pending=False;self._stale=True;self._error='';self._reason=str(message or 'Review is out of date. Compare again.');self._sync()
    def set_error(self,message): self._error=str(message or 'The comparison could not be completed.');self._pending=False;self._stale=True;self._sync()
    def set_create_error(self,message):
        self._create_error=str(message or 'The creation result is uncertain. Retry the same request or close.');self._pending=False;self._committing=False;self._sync()
    def set_busy(self,busy,message=''):
        self._committing=bool(busy)
        if message:self._reason=str(message)
        elif not busy and not self._pending and not self._stale:self._reason=''
        self._sync()
    def set_created(self,label,can_open=False,why=''):
        self._created=True;self._committing=False;self._pending=False;self._create_error='';self._can_open=bool(can_open)
        self._reason=str(why or 'The new procedure is inactive. The original and current draft are retained.')
        self.status_label.setText('Created: '+str(label or 'Updated procedure')+' · inactive');self._sync()

    def _page_rows(self): return self._changes[self._list_page*PAGE_SIZE:(self._list_page+1)*PAGE_SIZE]
    def _render_list(self):
        with QSignalBlocker(self.list):
            self.list.clear()
            selected=None
            for row in self._page_rows():
                choice=row.get('choice'); explicit=bool(row.get('explicit'))
                decision=('Decision needed' if row.get('required') and not choice else
                          ('Kept current' if choice=='current' else 'Using update') if explicit and choice in ('current','update') else
                          ('Proposed: keep current' if choice=='current' else 'Proposed: use update') if choice in ('current','update') else 'Review')
                title=str(row.get('label') or 'Change');item=QTreeWidgetItem([title,decision]);item.setData(0,Qt.UserRole,str(row.get('change_id') or ''))
                item.setToolTip(0,'<qt>'+escape(title)+'</qt>');self.list.addTopLevelItem(item)
                if item.data(0,Qt.UserRole)==self._selected_id: selected=item
            if selected:self.list.setCurrentItem(selected)
        total=max(1,(len(self._changes)+PAGE_SIZE-1)//PAGE_SIZE);self.list_count.setText(f'Page {self._list_page+1} of {total}')

    def _selected(self,item,_previous):
        identity=str(item.data(0,Qt.UserRole) or '') if item else ''
        if identity!=self._selected_id:self._selected_id=identity;self._word_pages=dict(current=0,updated=0,technical=0)
        self._render_detail();self._sync()

    def _selected_row(self): return next((row for row in self._changes if str(row.get('change_id') or '')==self._selected_id),None)
    def _render_detail(self):
        row=self._selected_row();self.detail_box.setVisible(bool(row))
        if not row:return
        self.detail_title.setText(str(row.get('label') or 'Change'));self.detail_why.setText(str(row.get('why') or ''))
        self.current_title.setText(str(row.get('current_title') or 'Current'));self.updated_title.setText(str(row.get('updated_title') or 'Updated source'))
        self.current_choice.setText(str(row.get('decision_current') or 'Keep current'));self.updated_choice.setText(str(row.get('decision_update') or 'Use update'))
        choice=row.get('choice'); explicit=bool(row.get('explicit'))
        self.decision_label.setText('Decision required.' if row.get('required') and not choice else 'Chosen decision.' if explicit else 'Proposed decision; you may change it.' if choice else 'Choose how to handle this change.')
        self.choice_group.setExclusive(False)
        with QSignalBlocker(self.current_choice),QSignalBlocker(self.updated_choice):
            self.current_choice.setChecked(choice=='current');self.updated_choice.setChecked(choice=='update')
        self.choice_group.setExclusive(True)
        for kind in ('current','updated','technical'):self._render_word_page(kind,row)
        has_technical=bool(row.get('technical_pages'));self.technical.setVisible(has_technical)

    def _render_word_page(self,kind,row):
        pages=row.get(kind+'_pages') or []; pages=list(pages); index=min(self._word_pages[kind],max(0,len(pages)-1));self._word_pages[kind]=index
        label=getattr(self,kind+'_text');label.setText(str(pages[index]) if pages else 'No wording provided.')
        getattr(self,kind+'_count').setText(f'Page {index+1} of {max(1,len(pages))}')

    def _change_list_page(self,direction):
        next_page=self._list_page+direction
        if not 0<=next_page<max(1,(len(self._changes)+PAGE_SIZE-1)//PAGE_SIZE):return
        self._list_page=next_page;self._selected_id='';self._word_pages=dict(current=0,updated=0,technical=0);self._render_list();self._render_detail();self._sync()

    def _change_word_page(self,kind,direction):
        row=self._selected_row()
        if not row:return
        pages=row.get(kind+'_pages') or []; target=self._word_pages[kind]+direction
        if 0<=target<len(pages):self._word_pages[kind]=target;self._render_word_page(kind,row);self._sync()

    def _choose(self,value):
        row=self._selected_row()
        if not row or self._stale or self._error or self._committing or self._created or self._create_error:return
        row['choice']=value;row['explicit']=True;self._pending=True;self._reason='Updating the comparison…';position=self.list.verticalScrollBar().value();self._render_list();self.list.verticalScrollBar().setValue(position);self._render_detail();self._sync()
        self.choice_requested.emit(self._selected_id,value)

    def _sync(self):
        blocked=self._committing;row=self._selected_row();state=str(self._projection.get('state') or '')
        if not self._created:
            if self._create_error: text=self._create_error
            elif self._pending: text=self._reason
            elif self._error: text=self._error
            elif self._invalid: text=self._invalid
            elif self._stale: text=self._reason
            else: text=str(self._projection.get('status') or 'Choose a source file, then compare it with the saved procedure.')
            self.status_label.setText(text)
        self.context_label.setText(str(self._projection.get('context') or 'Select a source update to compare.'))
        blockers=self._projection.get('blockers') or [];self.blockers_label.setText('\n'.join(str(value) for value in blockers))
        if not self._changes: self.empty_label.setText('No source changes.' if state=='unchanged' else 'No changes to show yet.')
        elif not row: self.empty_label.setText('Select a change to review its complete wording.')
        else: self.empty_label.clear()
        if self._committing: why=self._reason or 'Creating the updated procedure. Close is unavailable until it finishes.'
        elif self._created: why=self._reason
        elif self._create_error: why=self._create_error
        elif self._pending: why=self._reason
        elif self._error: why=self._error
        elif self._invalid: why=self._invalid
        elif self._stale: why=self._reason
        elif blockers: why='Resolve the listed issues before creating the update.'
        elif state=='unchanged':why='No source changes need a new procedure.'
        elif state=='needs_review' or any(row.get('required') and row.get('choice') not in ('current','update') for row in self._changes):why='Review the required decisions before creating the update.'
        else:why='A new inactive procedure is created; the original and current draft are retained.'
        self.footer_why.setText(why)
        self.scroll.setEnabled(not blocked);self.close_button.setEnabled(not blocked);self.choose_button.setEnabled(not blocked and not self._created and not self._create_error);self.compare_button.setEnabled(not blocked and not self._created and not self._create_error and bool(self._source_name))
        self.open_button.setVisible(self._created);self.open_button.setEnabled(self._created and self._can_open and not blocked)
        undecided=any(row.get('required') and row.get('choice') not in ('current','update') for row in self._changes)
        self.create_button.setText('Retry creation' if self._create_error else 'Create updated procedure')
        ordinary_ready=not self._pending and not self._stale and not self._error and not self._invalid and state=='ready' and not blockers and not undecided
        self.create_button.setEnabled(not blocked and not self._created and (bool(self._create_error) or ordinary_ready))
        self.current_choice.setEnabled(bool(row) and not blocked and not self._stale and not self._error and not self._created and not self._create_error);self.updated_choice.setEnabled(bool(row) and not blocked and not self._stale and not self._error and not self._created and not self._create_error)
        self.list_previous.setEnabled(not blocked and self._list_page>0);self.list_next.setEnabled(not blocked and (self._list_page+1)*PAGE_SIZE<len(self._changes))
        for kind in ('current','updated','technical'):
            pages=(row or {}).get(kind+'_pages') or []; index=self._word_pages[kind]
            getattr(self,kind+'_previous').setEnabled(not blocked and index>0);getattr(self,kind+'_next').setEnabled(not blocked and index+1<len(pages))

    def reject(self):
        if self._committing:
            self.footer_why.setText('Creating the updated procedure. Close is unavailable until it finishes.');return
        super().reject()
    def closeEvent(self,event):
        if self._committing:event.ignore();self.footer_why.setText('Creating the updated procedure. Close is unavailable until it finishes.');return
        super().closeEvent(event)
    def _schedule_geometry(self):
        if not self._geometry_pending:self._geometry_pending=True;QTimer.singleShot(0,self,self._sync_geometry)
    def _sync_geometry(self):
        self._geometry_pending=False;theme=active_app_theme(self._theme)
        if theme!=self._theme:
            self._theme=dict(theme);self.create_button.setStyleSheet(button_style('primary',self._theme));self.context_label.setStyleSheet(label_style('text',self._theme,weight=700));self.detail_title.setStyleSheet(label_style('text',self._theme,weight=700))
        apply_text_size_accessibility_guards(self,include_widths=False)
        fm=self.fontMetrics();row=max(self.list.fontMetrics().height(),self.list.sizeHintForRow(0))
        row=max(row,fm.lineSpacing());height=self.list.header().sizeHint().height()+row*6+2*self.list.frameWidth()
        self.list.setMinimumHeight(height);self.list.setMaximumHeight(height)
        direction=QBoxLayout.TopToBottom if self.scroll.viewport().width()<fm.horizontalAdvance('M')*90 else QBoxLayout.LeftToRight
        if self.body_layout.direction()!=direction:self.body_layout.setDirection(direction)
    def resizeEvent(self,event):super().resizeEvent(event);self._schedule_geometry()
    def changeEvent(self,event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange,QEvent.ApplicationFontChange,QEvent.StyleChange) and hasattr(self,'_geometry_pending'):self._schedule_geometry()
