"""Operator report controller: cached widgets, coalesced worker requests."""
from __future__ import annotations
import threading
import time
from copy import deepcopy
from PySide6.QtCore import Qt,Signal,QTimer,QSignalBlocker
from PySide6.QtWidgets import QWidget,QVBoxLayout,QHBoxLayout,QLabel,QComboBox,QPushButton,QMenu,QMessageBox
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.worker_completions import submit_gui_work,cancel_gui_completions
from freqinout.gui.impact_report_criteria import ImpactReportCriteriaWidget
from freqinout.gui.operator_report_view import OperatorReportView


def _catalog(db_path):
    from freqinout.core.intelligence_report_preview import read_report_catalog
    return read_report_catalog(db_path)


def _preview(db_path,inputs,station,cancel,pool):
    from freqinout.core.intelligence_report_preview import build_report_preview
    from freqinout.core.traffic_summary import SummaryCancelled
    from freqinout.core.logger import log
    criteria,target,style,excluded=inputs
    criteria=dict(criteria); search=criteria.pop('search','')
    started=time.monotonic()
    try:
        result=build_report_preview(db_path,criteria,search=search,target_minutes=target,rf_style=style,
            excluded_ids=excluded,station_callsign=station,cancelled=cancel.is_set,operator_builder=True,source_pool=pool)
    except SummaryCancelled:
        raise
    except ValueError as exc:
        log.info('Operator report build needs review: %s (elapsed %.3fs)', exc, time.monotonic()-started)
        raise
    except Exception:
        log.exception('Operator report build failed (elapsed %.3fs)', time.monotonic()-started)
        raise
    log.info('Operator report build completed: sources=%s elapsed=%.3fs cached=%s',
             len(result.get('sources', ())),time.monotonic()-started,pool is not None)
    return result


class IntelligenceReportWorkspace(QWidget):
    reportRequested=Signal(object,str)
    preparedReportRequested=Signal(object)
    incidentRequested=Signal(str,object)
    analystRequested=Signal(object)
    timeReportRequested=Signal()
    feedbackRequested=Signal()
    incidentsRequested=Signal()
    analystEntriesRequested=Signal()
    itemCorrectionsRequested=Signal()

    def __init__(self,db_path,parent=None,*,station_callsign=''):
        super().__init__(parent)
        self.db_path=str(db_path); self.station_callsign=station_callsign
        self._executor=DaemonSerialExecutor(thread_name_prefix='operator-report')
        self._roster_revision=0; self._catalog_generation=0
        self._closed=False; self._generation=0; self._inflight=False; self._pending=None
        self._cancel=threading.Event(); self._draft=None; self._preview=None; self._excluded=set()
        self._report_epoch=0; self._saved_version=None
        self._built=False; self._error=''; self._state='empty'; self._validated=-1; self._seconds=0
        self._validate_inflight=False; self._finalizing=False; self._navigation_epoch=0; self._accepted=None; self._groups_cache_key=None; self._groups_cache=(); self._notice=''; self._staged_history=[]; self._search_profiles=();self._profiles_busy=False;self._profiles_generation=0
        self._timer=QTimer(self); self._timer.setSingleShot(True); self._timer.setInterval(250)
        self._timer.timeout.connect(self._validate)
        outer=QVBoxLayout(self); outer.setContentsMargins(0,0,0,0)
        self.style_combo=QComboBox(); self.style_combo.addItem('Standard','standard'); self.style_combo.addItem('Concise','concise-v2')
        self.style_combo.setAccessibleName('Report style')
        self.target_combo=QComboBox()
        for label,value in (('90 seconds',1.5),('3 minutes',3),('5 minutes',5),('10 minutes',10)): self.target_combo.addItem(label,value)
        self.target_combo.setAccessibleName('Target report length')
        tools=QMenu(self); self.tools_menu=tools; self.tools_button=QPushButton('Advanced…');self.tools_button.setMenu(tools)
        tools.addAction('Saved reports…',self.timeReportRequested.emit)
        notes=tools.addMenu('Manual source entries (optional)');self.manual_entries_menu=notes
        notes.addAction('About manual entries…',lambda:self._tool_help('Manual source entries','Use Add operator note for commentary in this report. Manual source entries are for information received outside the Inbox, such as a phone or voice report. Create or review an entry here; saving does not publish it or turn it into an incident.'))
        notes.addAction('Create from selected received source…',self._analyst)
        notes.addAction('Create / review manual entries…',self.analystEntriesRequested.emit)
        events=tools.addMenu('Track an event across reports (optional)');self.event_tracking_menu=events
        events.addAction('About event tracking…',lambda:self._tool_help('Optional event tracking','An incident links received reports about one continuing event, such as an outage, into a saved timeline. It is optional: build and send an ordinary report without creating one. Build a current report, then create an incident from its sources or link them to an existing incident.'))
        events.addAction('Create incident from current sources…',lambda:self._incident('create'))
        events.addAction('Link current sources to incident…',lambda:self._incident('link'))
        events.addAction('Review saved incidents…',self.incidentsRequested.emit)
        tools.addSeparator()
        tools.addAction('Correct source items…',self.itemCorrectionsRequested.emit)
        tools.addAction('Review topic suggestions…',self.feedbackRequested.emit)
        self.reconcile_button=QPushButton('Review changed edits…');self.reconcile_button.clicked.connect(self._reconcile)
        self.criteria=ImpactReportCriteriaWidget()
        self.preview_view=OperatorReportView(self,criteria=self.criteria, header_controls=(QLabel('Style'), self.style_combo, QLabel('Target'), self.target_combo, self.tools_button, self.reconcile_button));outer.addWidget(self.preview_view,1)
        self.preview_view.reportTextEdited.connect(self._edit)
        self.preview_view.groupInclusionRequested.connect(self._group)
        self.preview_view.receiptInclusionRequested.connect(self._receipt)
        self.preview_view.undoRequested.connect(self._undo)
        self.preview_view.startNewRequested.connect(self._start_new)
        self.preview_view.retryRequested.connect(self._build)
        self.preview_view.revertRequested.connect(self._revert)
        self.preview_view.composeRequested.connect(self._finalize)
        self.preview_view.saveRequested.connect(self._save)
        self.preview_view.filtersCommitted.connect(self._build)
        self.criteria.committed.connect(self._committed)
        self.criteria.changed.connect(self._changed)
        self.criteria.profileLoadRequested.connect(self._load_profile)
        self.criteria.profileSaveRequested.connect(lambda identity,name:self._profile_job('save',identity,name))
        self.criteria.profileRenameRequested.connect(lambda identity,name:self._profile_job('rename',identity,name))
        self.criteria.profileDeleteRequested.connect(lambda identity:self._profile_job('delete',identity))
        self.style_combo.currentIndexChanged.connect(self._committed)
        self.target_combo.currentIndexChanged.connect(self._committed)
        self._refresh()
        submit_gui_work(self,self._executor,_catalog,(self.db_path,),{},'catalog',0)
        self._profile_job('list')

    def on_operator_roster_changed(self):
        """Retain edits, fence old classification and require explicit Refresh."""
        if self._closed:return
        self._roster_revision+=1;self._catalog_generation+=1
        self._cancel.set();self._generation+=1;self._pending=None
        self._state='ready' if self._preview else 'empty'
        self._validated=-1;self._groups_cache_key=None;self._timer.stop()
        self._notice='Operator metadata changed. Refresh report to use current groups, roles and trust; your wording is retained.'
        submit_gui_work(self,self._executor,_catalog,(self.db_path,),{},'catalog',self._catalog_generation)
        self._refresh()

    def _profile_job(self,action,identity='',name=''):
        if self._closed or self._profiles_busy:return
        from freqinout.core.intelligence_search_profiles import manage_search_profiles
        self._profiles_busy=True;self._profiles_generation+=1
        payload=self.criteria.profile_snapshot() if action=='save' else None
        record=next((p for p in self._search_profiles if p['id']==identity),{})
        revision=record.get('revision')
        self._profile_load_inputs=deepcopy(self._inputs()) if action=='load' else None
        self._profile_load_epoch=self._report_epoch
        self.criteria.set_profiles_busy(True)
        submit_gui_work(self,self._executor,manage_search_profiles,(self.db_path,action),{'profile_id':identity,'name':name,'profile':payload,'expected_revision':revision},'profiles',(self._profiles_generation,action))

    def _load_profile(self,identity):
        if self._profiles_busy:return
        self._profile_job('load',identity)

    def _apply_loaded_profile(self,identity):
        record=next((p for p in self._search_profiles if p['id']==identity),None)
        if record is None:self._notice='Select a saved search profile first.';self._refresh();return
        before=deepcopy(self._inputs());valid=bool(self._draft and self._validated==self._draft.revision)
        try:self.criteria.apply_profile(record)
        except ValueError as exc:self._notice='Could not apply search profile: '+str(exc)
        else:
            if self._draft:
                self._draft.checkpoint();self._staged_history.append((self._draft.history[-1],self._draft.preview,before));self._staged_history=self._staged_history[-20:]
                if valid:self._validated=self._draft.revision
            self._excluded.clear()
            self._notice='Search profile loaded. Build or Refresh report to apply it; your draft is preserved.'
        self._refresh()

    def _inputs(self):
        return (self.criteria.values(),self.target_combo.currentData(),self.style_combo.currentData(),tuple(sorted(self._excluded)))

    def _changed(self,*_):
        self._refresh()

    def _committed(self,*_):
        # Operators stage a scope deliberately. Only Build/Refresh starts I/O.
        self._refresh()

    def _build(self, *, force_query=True):
        if self._closed: return
        error=self.criteria.validation_error()
        if error:
            self._error=error;self._refresh();return
        if force_query: self.criteria.refresh_relative_period()
        if self._draft and self._state!='error' and not self._draft.conflicts:
            from freqinout.core.operator_report_draft import OperatorDraft
            self._accepted=OperatorDraft(self._draft.preview,self._draft.text,deepcopy(self._draft.conflicts),list(self._draft.history),self._draft.revision)
        self._built=True; self._error=''; self._notice=''; self._validated=-1; self._state='loading'
        inputs=deepcopy(self._inputs());self._generation+=1;self._cancel.set()
        # Cached source re-rendering is permitted only for the same applied
        # query; target/style/exclusions do not require an all-history scan.
        pool=self._preview if not force_query and self._preview and self._preview.get('_roster_revision',0)==self._roster_revision and self._preview.get('_inputs',(None,))[0]==inputs[0] else None
        self._pending=(self._generation,inputs,pool)
        self._refresh();self._start_pending()

    def _start_pending(self):
        if self._inflight or not self._pending or self._closed:return
        generation,inputs,pool=self._pending;self._pending=None
        self._inflight=True;self._cancel=threading.Event()
        submit_gui_work(self,self._executor,_preview,(self.db_path,inputs,self.station_callsign,self._cancel,pool),{},'preview',(generation,inputs))

    def _publish_completion(self,kind,generation,value,error):
        if self._closed:return
        if kind=='profiles':
            if generation[0]!=self._profiles_generation:return
            self._profiles_busy=False;self.criteria.set_profiles_busy(False)
            if error is not None:
                self._notice='Search profiles unavailable: '+str(error)
                if generation[1]!='list':self._profile_job('list')
            else:
                self._search_profiles=value['profiles'];self.criteria.set_search_profiles(value['profiles'],value['selected_id'])
                if generation[1]=='load':
                    if self._profile_load_epoch==self._report_epoch:
                        if self._inputs()==self._profile_load_inputs:self._apply_loaded_profile(value['selected_id'])
                        else:self._notice='Criteria changed while loading. Choose Load again to apply the search profile.'
                elif generation[1]!='list':self._notice='Search profile '+{'save':'saved','rename':'renamed','delete':'deleted'}[generation[1]]+'.'
            self._refresh();return
        if kind=='catalog':
            if generation!=self._catalog_generation:return
            if error is None:self.criteria.set_catalog(value)
            else:self._error='Filter choices unavailable: '+str(error)
            self._refresh();return
        if kind=='preview':
            self._inflight=False
            if generation[0]!=self._generation:
                self._start_pending()
                if not self._inflight:self._timer.start(0)
                self._refresh();return
            if error is not None:
                self._state='error';self._error='Unable to update report: '+str(error)
            else:
                from freqinout.core.operator_report_draft import OperatorDraft
                value['_inputs']=deepcopy(generation[1])
                value['_roster_revision']=self._roster_revision
                try:
                    if self._draft is None:candidate=OperatorDraft(value)
                    else:
                        d=self._draft
                        candidate=OperatorDraft(d.preview,d.text,deepcopy(d.conflicts),list(d.history),d.revision)
                        candidate.regenerate(value)
                except (ValueError,KeyError,TypeError) as exc:
                    self._state='error';self._error='Unable to reconcile the draft: '+str(exc)
                    self._refresh();self._start_pending();return
                self._draft=candidate;self._preview=value;self._staged_history.clear()
                self.criteria.set_applied(generation[1][0]);self._state='ready' if value['snapshot'] else 'empty'
                self._error='';self._seconds=value.get('airtime_seconds',0);self._timer.start(0)
            self._refresh();self._start_pending();return
        if kind=='validate':
            self._validate_inflight=False
            if not self._draft:return
            if generation!=(self._generation,self._draft.revision):
                self._timer.start(0);return
            if self._state=='error': self._refresh();return
            if error is not None:self._error='Draft needs attention: '+str(error);self._validated=-1
            else:
                self._error='';self._seconds=value;self._validated=self._draft.revision
                from freqinout.core.operator_report_draft import OperatorDraft
                self._accepted=OperatorDraft(self._draft.preview,self._draft.text,deepcopy(self._draft.conflicts),list(self._draft.history),self._draft.revision)
            self._refresh();return
        if kind=='save':
            self._finalizing=False
            if generation[0]!=self._generation:self._refresh();return
            if error is not None and (not self._draft or generation!=(self._generation,self._draft.revision)):
                self._notice='An earlier version could not be saved. Current wording is retained; review it and Save draft.'
            elif isinstance(error,OSError):self._notice='Unable to save draft: '+str(error)+'. Your draft is retained; retry Save draft.'
            elif error is not None:self._error='Unable to save draft: '+str(error)
            else:
                self._saved_version=generation
                self._notice=('Saved RF draft and Detailed companion: '+value if self._draft and generation==(self._generation,self._draft.revision)
                              else 'Earlier version saved. Current wording has unsaved changes.')
            self._refresh();return
        if kind=='final':
            self._finalizing=False
            if generation[0]!=self._generation:self._refresh();return
            if not self._draft or generation!=(self._generation,self._draft.revision,self._navigation_epoch) or not self.isVisible() or self._dirty():
                self._error='The report changed during verification. Review the current draft before Compose.'
            elif error is not None:self._error='Unable to open Compose: '+str(error)
            else:self.preparedReportRequested.emit(value)
            self._refresh()

    def _has_working_report(self):
        return bool(self._built or self._draft or self._preview)

    def _report_label(self):
        if not self._draft or not self._preview or not self._preview.get('snapshot'):
            return 'Outgoing report'
        if self._saved_version == (self._generation, self._draft.revision) and not self._dirty():
            return 'Outgoing report · Saved draft'
        return 'Outgoing report · '+('Unsaved changes' if self._saved_version else 'Unsaved draft')

    def _start_new(self):
        if self._closed or self._finalizing or not self._has_working_report():return
        box=QMessageBox(self);box.setWindowTitle('Start a new report')
        saved=self._saved_version == (self._generation,getattr(self._draft,'revision',None)) and not self._dirty()
        box.setText('Start a new report?' if saved else 'Discard the current unsaved report?')
        box.setInformativeText('This clears the working report, operator notes, source exclusions and undo history. '
            'Current filters, style and target are kept; choose Build report when ready. '
            'Saved drafts, search profiles and Settings are preserved.')
        accept=box.addButton('Start new report' if saved else 'Discard and start new',QMessageBox.DestructiveRole)
        cancel=box.addButton(QMessageBox.Cancel);box.setDefaultButton(cancel);box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is accept:self._reset_report()

    def _reset_report(self):
        # Retire ownership, not the worker: its callback drains the serial lane.
        if self._closed or self._finalizing:return
        self._report_epoch+=1;self._generation+=1;self._cancel.set();self._pending=None;self._timer.stop()
        self._draft=None;self._preview=None;self._accepted=None;self._excluded.clear()
        self._saved_version=None;self._staged_history.clear();self._groups_cache_key=None;self._groups_cache=()
        self._built=False;self._state='empty';self._validated=-1;self._seconds=0;self._error=''
        self._notice='New report. Current filters are kept; choose Build report when ready.'
        self.criteria.set_applied({});self.preview_view.reset_report_navigation()
        self._refresh();self.preview_view.show_filters()

    def _dirty(self):
        return bool(self._preview and (self._preview.get('_roster_revision',0)!=self._roster_revision or self._inputs()!=self._preview.get('_inputs') or (self._preview.get('snapshot') and self._preview['snapshot'].station_callsign!=self.station_callsign)))

    def _edit(self,text):
        if not self._draft:return
        try:self._draft.edit(text)
        except ValueError as exc:self._error=str(exc);self._validated=-1;self._refresh();return
        self._validated=-1;self._error='';self._notice='';self._timer.start();self._refresh()

    def _validate(self):
        if self._closed or not self._draft or self._validate_inflight or self._inflight or self._pending or self._draft.conflicts or not self._preview.get('snapshot'):return
        from freqinout.core.operator_report_draft import validate_text
        self._validate_inflight=True
        submit_gui_work(self,self._executor,validate_text,(self._draft.preview,self._draft.text),{},'validate',(self._generation,self._draft.revision))

    def _group(self,identity,included):
        group=next((g for g in self._preview.get('groups',()) if g['id']==identity),None) if self._preview else None
        if group:self._inclusion(group['item_ids'],included)

    def _receipt(self,identity,included):self._inclusion((identity,),included)

    def _inclusion(self,ids,included):
        if not self._draft:return
        before=deepcopy(self._inputs());valid=self._validated==self._draft.revision
        self._draft.checkpoint()
        self._staged_history.append((self._draft.history[-1],self._draft.preview,before))
        self._staged_history=self._staged_history[-20:]
        if valid:self._validated=self._draft.revision
        for key in ids:
            if included:self._excluded.discard(key)
            else:self._excluded.add(key)
        self._refresh()

    def _undo(self):
        if not self._draft:return
        restore=None;old_preview=self._draft.preview
        if self._staged_history:
            token,preview,inputs=self._staged_history[-1]
            if self._draft.history and token is self._draft.history[-1] and preview is old_preview:
                self._staged_history.pop();restore=inputs
        if not self._draft.undo():return
        self._cancel.set();self._generation+=1;self._pending=None
        self._preview=self._draft.preview
        if restore is not None:
            self._excluded=set(restore[3]);self._restore_inputs(restore)
        elif self._preview is not old_preview:
            self._excluded=set(self._preview.get('excluded_ids',()))
            self._restore_inputs(self._preview['_inputs']);self._staged_history.clear()
        self._state='ready' if self._preview.get('snapshot') else 'empty';self._validated=-1;self._error=''
        self._timer.start(0);self._refresh()

    def _restore_inputs(self,inputs):
        self.criteria.set_values(inputs[0])
        with QSignalBlocker(self.style_combo): self.style_combo.setCurrentIndex(self.style_combo.findData(inputs[2]))
        with QSignalBlocker(self.target_combo): self.target_combo.setCurrentIndex(self.target_combo.findData(inputs[1]))

    def _revert(self):
        if not self._accepted:return
        from freqinout.core.operator_report_draft import OperatorDraft
        d=self._accepted
        if self._draft and self._draft.preview is d.preview:d=self._draft
        self._draft=OperatorDraft(d.preview,d.text,deepcopy(d.conflicts),list(d.history),d.revision+1)
        self._staged_history.clear()
        self._cancel.set();self._generation+=1;self._pending=None
        self._preview=d.preview;self._excluded=set(d.preview.get('excluded_ids',()))
        self._restore_inputs(d.preview['_inputs']);self._state='ready';self._error='';self._validated=-1
        self._timer.start(0);self._refresh()

    def _reconcile(self):
        if not self._draft or not self._draft.conflicts:return
        old='\n\n'.join(c['text'] for c in self._draft.conflicts)
        box=QMessageBox(self);box.setWindowTitle('Review changed edits')
        box.setText('Supporting traffic changed. The current editor contains regenerated wording with unaffected edits preserved.')
        box.setInformativeText('Use the regenerated wording, or return to the editor and copy any applicable wording from the retained edits below.')
        box.setDetailedText(old)
        accept=box.addButton('Use regenerated wording',QMessageBox.AcceptRole);box.addButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is accept:
            self._draft.checkpoint();self._draft.conflicts=[];self._validated=-1;self._timer.start(0);self._refresh()

    def _finalize(self):
        if not self._can_compose() or not self.station_callsign:return
        from freqinout.core.operator_report_draft import finalize_operator_report
        self._finalizing=True;self._refresh()
        submit_gui_work(self,self._executor,finalize_operator_report,(self.db_path,self._preview,self._draft.text),{'review_confirmed':True},'final',(self._generation,self._draft.revision,self._navigation_epoch))

    def _save(self):
        if not self._can_compose():return
        from pathlib import Path
        from freqinout.core.operator_report_draft import save_operator_report
        root=str(Path(self.db_path).parent.parent/'reports'/'traffic-summaries')
        self._finalizing=True;self._refresh()
        submit_gui_work(self,self._executor,save_operator_report,(self.db_path,self._preview,self._draft.text,root),{},'save',(self._generation,self._draft.revision))

    def _can_compose(self):
        return bool(self._draft and self._preview.get('snapshot') and (self._preview.get('sections') or self._preview.get('computed_status')) and not self._inflight and not self._pending and not self._finalizing and not self._dirty() and not self._error and not self._draft.conflicts and self._validated==self._draft.revision and self._seconds<=self._preview['target_minutes']*60)

    def _refresh(self):
        if self._closed:return
        p=self._preview or {}
        cache_key=(id(self._preview),frozenset(self._excluded))
        if cache_key!=self._groups_cache_key:
            groups=[]
            for g in p.get('groups',()):
                sources=[{**s,'included':s['item_id'] not in self._excluded and s.get('report_eligible',not s.get('report_blockers'))} for s in g['sources']]
                groups.append({**g,'sources':sources,'included_ids':[s['item_id'] for s in sources if s['included']]})
            self._groups_cache=tuple(groups);self._groups_cache_key=cache_key
        groups=self._groups_cache
        state=self._state
        if self._draft and self._draft.conflicts:state='conflict'
        message=self._error or self._notice
        if not message:
            if self._finalizing:message='Verifying this exact report and its sources before Compose…'
            elif self._built and (self._inflight or self._pending):message='Rebuilding report from your staged filters and source choices…'
            elif self.criteria.validation_error():message=self.criteria.validation_error()
            elif self._dirty():message='Changes staged. Refresh report to apply filters, source choices, style or target.'
            elif state=='conflict':message='Review changed edits before Compose. Earlier wording is retained for comparison.'
            elif not p.get('snapshot'):message='No included sources match. Adjust the filters or restore an excluded source.' if self._built else 'Choose a received time frame and filters, then Build report.'
            elif not p.get('sections') and not p.get('computed_status'):message='No topic-relevant development was extracted. Review sources or change the filters.'
            elif self._validated!=self._draft.revision:message='Checking edited wording…'
            elif self._seconds>p.get('target_minutes',1.5)*60:message='Report exceeds the target. Narrow the period or topics, choose Concise, or increase the target.'
            elif not self.station_callsign:message='Set your station callsign in Station settings before opening Compose.'
            else:message='Review the wording and sources, then open this draft in Compose.'
        filters=p.get('filters',{});scope=''
        if filters:
            import datetime as dt
            scope=' – '.join(dt.datetime.fromtimestamp(filters[k],dt.timezone.utc).strftime('%d %b %H:%M') for k in ('start_ts','end_ts'))+' UTC'
            scope+=' · '+str(len(p.get('collection',{}).get('sources',())))+' applied source items'
            if filters.get('trusted_only'):scope+=' · Trusted operators only'
            if filters.get('include_exercises'):scope+=' · Includes exercise/test'
            if filters.get('report_categories'):scope+=' · '+', '.join(filters['report_categories'])
            if filters.get('reported_region'):scope+=' · '+filters['reported_region']
            if filters.get('reported_regions'):scope+=' · Regions '+', '.join(v.removeprefix('R').lstrip('0') for v in filters['reported_regions'])
            if filters.get('report_statuses'):scope+=' · '+'/'.join(c.title() for c in filters['report_statuses'])
            if filters.get('reported_states'):scope+=' / '+', '.join(filters['reported_states'])
        if self._dirty() and (self._error or self._notice):message+=' Changes staged; Refresh report to apply them.'
        coverage=p.get('coverage',{})
        if coverage.get('indexed_visible_report_parents',coverage.get('indexed_visible_parents',0))<coverage.get('visible_report_parents',coverage.get('visible_parents',0)):
            message+=' Some retained traffic is not indexed; this draft may be incomplete.'
        if coverage.get('unavailable_originals'):
            message+=f" Across all retained traffic: {coverage['unavailable_originals']:,} original full messages are unavailable for recovery; previews are not used as full sources."
        self.reconcile_button.setVisible(state=='conflict')
        duration=f'Estimated {self._seconds/60:.1f} min · applied target {p.get("target_minutes",self.target_combo.currentData()):g} min' if p.get('snapshot') else ''
        self.preview_view.set_presentation({'text':self._draft.text if self._draft else '', 'groups':groups,'sections':p.get('sections',()),
            'state':state,'status':message,'pending_changes':self._dirty(),'rebuilding':bool(self._built and (self._inflight or self._pending)),'build_enabled':not bool(self.criteria.validation_error()) and (not self._built or (not self._inflight and not self._pending)),'compose_enabled':self._can_compose() and bool(self.station_callsign), 'save_enabled':self._can_compose(),'compose_reason':message,
            'report_label':self._report_label(),'new_report_enabled':self._has_working_report() and not self._finalizing,
            'new_report_reason':'Wait for saving or final verification to finish.' if self._finalizing else 'Discard the working report and start again; keep filters and saved drafts.',
            'scope_summary':scope,'duration':duration,'can_undo':bool(self._draft and self._draft.history)})

    def set_station_callsign(self,callsign):
        callsign=str(callsign or '').strip().upper()
        if callsign==self.station_callsign:return
        self.station_callsign=callsign
        self._refresh()

    def _tool_help(self,title,text):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(self,title,text)

    def _incident(self,action):
        if not self._preview or not self._preview.get('snapshot') or self._dirty() or self._inflight or self._pending:
            self._notice='Build or Refresh report before using its sources for an optional event timeline.';self._refresh();return
        snapshot=self._preview['snapshot']
        options=snapshot.item_diagnostics.get('operator_report_v1') or {}
        from freqinout.core.impact_report_policy import partition
        contexts=options.get('contexts',{})
        partitions={partition(e,contexts.get(e.message_id,{})) for e in snapshot.entries}
        if len(partitions)!=1 or any(c.get('effective_kind',c.get('kind'))!=c.get('kind') or c.get('effective_kind')=='test' for c in contexts.values()):
            self._notice='Event tracking needs one compatible normal or named exercise context. Review source context in Correct source items, or refine the report sources first.';self._refresh();return
        self.incidentRequested.emit(action,deepcopy(self._preview['collection']))

    def _analyst(self):
        identity=self.preview_view._reader_identity
        source=self.preview_view._source_for(*identity) if identity else None
        if not source or source.get('report_blockers') or self._dirty() or self._inflight or self._pending:
            self._notice='Open Sources and read a current source first. Use Add operator note for commentary in this report.';self._refresh();return
        snapshot=self._preview.get('snapshot')
        contexts=(snapshot.item_diagnostics.get('operator_report_v1') or {}).get('contexts',{}) if snapshot else {}
        entry=next((e for e in snapshot.entries if e.item_id==source['item_id']),None) if snapshot else None
        context=contexts.get(entry.message_id,{}) if entry else {}
        if context.get('effective_kind',context.get('kind'))!=context.get('kind') or context.get('effective_kind')=='test':
            self._notice='Review this simulated source context in Correct source items before creating a manual entry. Report notes remain available.';self._refresh();return
        self.analystRequested.emit(deepcopy(source))

    def incident_action_saved(self,result):pass
    def incident_action_closed(self,result=0):pass
    def apply_theme(self,theme=None):self.preview_view.apply_theme(theme)
    def shutdown(self):
        if self._closed:return
        self._closed=True;self._cancel.set();self._generation+=1;self._timer.stop();cancel_gui_completions(self)
        self._executor.shutdown(wait=False,cancel_futures=True)
    def hideEvent(self,event):
        self._navigation_epoch+=1
        super().hideEvent(event)

    def closeEvent(self,event):self.shutdown();super().closeEvent(event)
