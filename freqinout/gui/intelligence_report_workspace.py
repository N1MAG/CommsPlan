"""Scope-first Message Intelligence. Qt handles cached state only."""
from __future__ import annotations

import threading
from copy import deepcopy

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QScrollArea, QStackedWidget, QMenu, QMessageBox, QDialog, QPlainTextEdit)

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.collapsible_section import CollapsibleSection
from freqinout.gui.intelligence_report_criteria import ReportCriteriaWidget
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions
from freqinout.gui.theme import active_app_theme, button_style
from freqinout.gui.responsive_geometry import WrappingControlLayout


def _catalog(db_path):
    from freqinout.core.intelligence_report_preview import read_report_catalog
    return read_report_catalog(db_path)


def _preview(db_path, criteria, target, style, excluded, station, cancellation):
    from freqinout.core.intelligence_report_preview import build_report_preview
    values = dict(criteria); search = values.pop('search', '')
    return build_report_preview(db_path, values, search=search, target_minutes=target,
        rf_style=style, excluded_ids=excluded, station_callsign=station, cancelled=cancellation.is_set)


class IntelligenceReportWorkspace(QWidget):
    # Secondary routes retain existing reviewed incident/analyst/correction flows.
    reportRequested = Signal(object, str)
    preparedReportRequested = Signal(object)
    incidentRequested = Signal(str, object)
    analystRequested = Signal(object)
    timeReportRequested = Signal()
    feedbackRequested = Signal()
    incidentsRequested = Signal()
    analystEntriesRequested = Signal()
    itemCorrectionsRequested = Signal()

    def __init__(self, db_path, parent=None, *, station_callsign=''):
        super().__init__(parent)
        self.db_path = str(db_path); self.station_callsign = station_callsign
        self._executor = DaemonSerialExecutor(thread_name_prefix='intelligence-report')
        self._closed = False; self._generation = 0; self._busy = False
        self._cancel = threading.Event(); self._preview = None; self._applied = None
        self._excluded = set(); self._request = None
        self._draft = None; self._rendered = None; self._render_revision = -1
        self._input_error = ''
        self._input_errors = {}
        self._render_inflight = False
        self._render_timer = QTimer(self); self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(250); self._render_timer.timeout.connect(self._render_edits)
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        self.scope_section = CollapsibleSection('Report scope')
        self.criteria = ReportCriteriaWidget()
        self.scope_scroll = QScrollArea(); self.scope_scroll.setWidgetResizable(True)
        self.scope_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scope_scroll.setWidget(self.criteria)
        self.scope_section.layout().addWidget(self.scope_scroll)
        self.scope_section.toggled.connect(self._scope_visibility)
        outer.addWidget(self.scope_section)
        self.criteria.changed.connect(self._scope_changed)
        self.applied_label = QLabel('Choose a received time frame and any filters, then Build preview.')
        self.applied_label.setTextFormat(Qt.PlainText); self.applied_label.setWordWrap(True); outer.addWidget(self.applied_label)
        toolbar_widget = QWidget(); toolbar = WrappingControlLayout(toolbar_widget, alignment=Qt.AlignLeft, constrain_width=True)
        self.style_combo = QComboBox(); self.style_combo.addItem('Standard', 'standard'); self.style_combo.addItem('Concise', 'concise-v2')
        self.style_combo.setAccessibleName('Report style')
        self.target_combo = QComboBox()
        for text, value in (('90 seconds', 1.5), ('3 minutes', 3), ('5 minutes', 5), ('10 minutes', 10)):
            self.target_combo.addItem(text, value)
        self.target_combo.setAccessibleName('Target report length')
        toolbar.addWidget(QLabel('Style')); toolbar.addWidget(self.style_combo)
        toolbar.addWidget(QLabel('Target')); toolbar.addWidget(self.target_combo)
        self.style_combo.currentIndexChanged.connect(self._scope_changed)
        self.target_combo.currentIndexChanged.connect(self._scope_changed)
        self.tools_button = QPushButton('More actions…'); tools = QMenu(self)
        for text, signal in (('Saved incidents…', self.incidentsRequested), ('Analyst entries…', self.analystEntriesRequested),
            ('Item corrections…', self.itemCorrectionsRequested), ('Topic feedback…', self.feedbackRequested),
            ('Saved / time-period reports…', self.timeReportRequested)):
            tools.addAction(text, signal.emit)
        self.tools_button.setMenu(tools); toolbar.addWidget(self.tools_button)
        tools.addSeparator()
        tools.addAction('Create incident from report sources…', lambda: self._incident('create'))
        tools.addAction('Link report sources to incident…', lambda: self._incident('link'))
        tools.addAction('Create analyst entry from selected source…', self._analyst)
        self.undo_button = QPushButton('Undo'); self.undo_button.clicked.connect(self._undo); toolbar.addWidget(self.undo_button)
        self.reconcile_button = QPushButton('Review changed wording…'); self.reconcile_button.clicked.connect(self._reconcile)
        toolbar.addWidget(self.reconcile_button); self.reconcile_button.hide()
        outer.addWidget(toolbar_widget)
        self.preview_stack = QStackedWidget(); outer.addWidget(self.preview_stack, 1)
        empty = QLabel('Your report preview will appear here, grouped by topic with its sources available for review.')
        empty.setWordWrap(True); empty.setAlignment(Qt.AlignCenter); self.preview_stack.addWidget(empty)
        self.preview_view = None
        self.status = QLabel(); self.status.setTextFormat(Qt.PlainText); self.status.setWordWrap(True); outer.addWidget(self.status)
        actions = QHBoxLayout()
        self.clear_button = QPushButton('Clear filters'); self.clear_button.clicked.connect(self.criteria.clear); actions.addWidget(self.clear_button)
        self.cancel_button = QPushButton('Cancel'); self.cancel_button.clicked.connect(self._cancel_job); self.cancel_button.hide(); actions.addWidget(self.cancel_button)
        actions.addStretch(1)
        self.primary = QPushButton('Build preview'); self.primary.setStyleSheet(button_style('primary', active_app_theme()))
        self.primary.clicked.connect(self._primary_action); actions.addWidget(self.primary); outer.addLayout(actions)
        self.scope_section.setChecked(True)
        self._refresh()
        # Metadata lookup is safe at entry; no traffic rows or report are loaded.
        submit_gui_work(self, self._executor, _catalog, (self.db_path,), {}, 'catalog', 0)

    def _inputs(self):
        return (self.criteria.values(), self.target_combo.currentData(), self.style_combo.currentData(), tuple(sorted(self._excluded)))

    def _scope_visibility(self, expanded):
        self.scope_scroll.setVisible(expanded)
        self.layout().setStretch(0, 1 if expanded else 0)
        if hasattr(self, 'preview_stack'):
            self.preview_stack.setVisible(not expanded)

    def _scope_changed(self, *_):
        self._refresh()

    def _refresh(self):
        dirty = self._preview is not None and self._inputs() != self._applied
        self.primary.setText('Building preview…' if self._busy else 'Build preview' if self._preview is None else 'Update preview' if dirty else 'Generate final report')
        self.primary.setEnabled(not self._busy and not bool(self.criteria.validation_error()))
        self.cancel_button.setVisible(self._busy)
        self.undo_button.setEnabled(bool(self._draft and self._draft.history) and not self._busy)
        self.reconcile_button.setVisible(bool(self._draft and self._draft.conflicts))
        if self._draft and self._draft.conflicts:
            self.primary.setEnabled(False)
            self.status.setText('Supporting sources or wording changed. Review changed wording before finalizing. Your earlier edits are retained.')
        if self._input_error:
            self.primary.setEnabled(False); self.status.setText(self._input_error)
        if dirty:
            self.status.setText('Scope or report options changed. Update preview to apply them; the current draft is preserved.')

    def _primary_action(self):
        if self._busy: return
        if self._preview is not None and self._inputs() == self._applied:
            self._finalize()
            return
        error = self.criteria.validation_error()
        if error:
            self.status.setText(error); return
        self.criteria.refresh_relative_period()
        self._request = deepcopy(self._inputs())
        self._generation += 1; self._busy = True; self._cancel = threading.Event()
        self.status.setText('Building a topic report from the matching received traffic…')
        self._refresh()
        criteria, target, style, excluded = self._request
        submit_gui_work(self, self._executor, _preview,
            (self.db_path, criteria, target, style, excluded, self.station_callsign, self._cancel), {}, 'preview', self._generation)

    def _cancel_job(self):
        self._cancel.set(); self._generation += 1; self._busy = False
        self.status.setText('Preview cancelled. The previous draft is preserved.'); self._refresh()

    def _publish_completion(self, kind, generation, value, error):
        if self._closed: return
        if kind == 'catalog':
            if error is None: self.criteria.set_catalog(value)
            else: self.status.setText('Filter choices are unavailable. Existing scope controls remain available: ' + str(error))
            return
        if kind == 'render':
            self._render_inflight = False
            if not self._draft: return
            if generation != self._draft.revision:
                if not self._input_error: self._render_timer.start(0)
                return
            if error is not None:
                self._rendered = None; self.status.setText('Draft needs attention: ' + str(error))
            else:
                self._rendered = value; self._render_revision = generation
                self._show_estimate(value)
            return
        if kind == 'final':
            if generation[0] != self._generation: return
            self._busy = False
            if not self._draft or self._input_error or generation[1] != self._draft.revision or self._inputs() != self._applied:
                self.status.setText('The draft or scope changed during verification. Review the current preview again.'); self._refresh(); return
            if error is not None:
                self.status.setText('Unable to finalize: ' + str(error)); self._refresh(); return
            self.preparedReportRequested.emit(value); self._refresh(); return
        if generation != self._generation: return
        self._busy = False
        if error is not None:
            self.status.setText(str(error)); self._refresh(); return
        value['_applied_inputs'] = deepcopy(self._request)
        from freqinout.core.intelligence_report_draft import ReportDraft
        if self._draft is None:
            self._draft = ReportDraft(value, excluded_ids=set(self._excluded))
        else:
            self._draft.regenerate(value)
        self._preview = value; self._applied = self._request
        self.criteria.set_applied(self._applied[0])
        if self.preview_view is None:
            from freqinout.gui.intelligence_report_preview_view import ReportPreviewView
            self.preview_view = ReportPreviewView(self)
            self.preview_stack.addWidget(self.preview_view)
            self.preview_view.paragraphEdited.connect(self._edit_paragraph)
            self.preview_view.commentEdited.connect(self._edit_comment)
            self.preview_view.sourceToggled.connect(self._source_toggled)
        self.preview_view.set_preview(value); self.preview_stack.setCurrentWidget(self.preview_view)
        self.preview_view.update_edits(self._draft.edits, self._draft.comments)
        self.scope_section.setChecked(False)
        self.applied_label.setText(self._scope_description(value))
        self.status.setText('Preview ready. Review topic wording and its sources.')
        self._refresh()
        self._schedule_render()

    def _schedule_render(self):
        self._rendered = None
        self._render_timer.start()

    def _job_draft(self):
        from freqinout.core.intelligence_report_draft import ReportDraft
        return ReportDraft(self._draft.preview, edits=dict(self._draft.edits), comments=dict(self._draft.comments),
            excluded_ids=set(self._excluded), conflicts=deepcopy(self._draft.conflicts), revision=self._draft.revision)

    def _render_edits(self):
        if self._closed or not self._draft or self._draft.conflicts or self._input_error or self._render_inflight: return
        from freqinout.core.intelligence_report_draft import render_draft
        self._render_inflight = True
        submit_gui_work(self, self._executor, render_draft, (self._job_draft(),), {}, 'render', self._draft.revision)

    def _edit_paragraph(self, identity, text):
        try: self._draft.edit(identity, text)
        except ValueError as exc:
            self._draft.revision += 1; self._rendered = None
            if self._busy:
                self._cancel.set(); self._generation += 1; self._busy = False
            self._input_errors['paragraph:' + identity] = str(exc)
            self._input_error = next(iter(self._input_errors.values())); self._refresh(); return
        self._input_errors.pop('paragraph:' + identity, None)
        self._input_error = next(iter(self._input_errors.values()), '')
        self._schedule_render(); self._refresh()

    def _edit_comment(self, topic, text):
        try: self._draft.comment(topic, text)
        except ValueError as exc:
            self._draft.revision += 1; self._rendered = None
            if self._busy:
                self._cancel.set(); self._generation += 1; self._busy = False
            self._input_errors['comment:' + topic] = str(exc)
            self._input_error = next(iter(self._input_errors.values())); self._refresh(); return
        self._input_errors.pop('comment:' + topic, None)
        self._input_error = next(iter(self._input_errors.values()), '')
        self._schedule_render(); self._refresh()

    def _source_toggled(self, identity, included):
        self._draft.set_included(identity, included); self._excluded = set(self._draft.excluded_ids)
        # A cached pending indicator never claims the old draft was regenerated.
        pending = {**self._preview, 'sources': tuple({**s, 'removed': s['item_id'] in self._excluded}
            for s in self._preview['sources'])}
        self.preview_view.set_preview(pending)
        self.preview_view.update_edits(self._draft.edits, self._draft.comments)
        self._refresh()

    def _undo(self):
        if not self._draft or not self._draft.undo(): return
        self._input_error = ''
        self._input_errors.clear()
        self._preview = self._draft.preview; self._applied = self._preview['_applied_inputs']
        self._excluded = set(self._draft.excluded_ids)
        self.preview_view.set_preview(self._preview); self.preview_view.update_edits(self._draft.edits, self._draft.comments)
        self.applied_label.setText(self._scope_description(self._preview)); self._refresh(); self._schedule_render()

    def _reconcile(self):
        if not self._draft: return
        for identity, conflict in tuple(self._draft.conflicts.items()):
            dialog = QMessageBox(self); dialog.setWindowTitle('Review changed wording')
            dialog.setText(conflict['topic'] + ': ' + conflict['reason'])
            dialog.setInformativeText('Your edit/comment:\n' + conflict['text'] + '\n\nRegenerated wording:\n' + (conflict['generated'] or 'No supporting paragraph remains.'))
            use_new = dialog.addButton('Use regenerated wording', QMessageBox.AcceptRole)
            keep = dialog.addButton('Keep my edit/comment', QMessageBox.ActionRole) if conflict['target'] else None
            dialog.addButton(QMessageBox.Cancel); dialog.exec()
            if dialog.clickedButton() is use_new: self._draft.resolve(identity)
            elif keep is not None and dialog.clickedButton() is keep: self._draft.resolve(identity, keep_edit=True)
            else: break
        self.preview_view.update_edits(self._draft.edits, self._draft.comments); self._refresh(); self._schedule_render()

    def _show_estimate(self, rendered):
        self.applied_label.setText(self._scope_description({**self._preview, 'airtime_seconds': rendered['airtime_seconds']}))
        if rendered['airtime_seconds'] > self._preview['target_minutes'] * 60:
            self.status.setText('This draft exceeds the selected target. Refine the topic/time frame, choose Concise, or increase the target and Update preview.')
        else: self.status.setText('Preview ready. Review wording and sources, then Generate final report.')
        self._refresh()

    def _finalize(self):
        if not self._draft or self._draft.conflicts: return
        if self._rendered is None or self._render_revision != self._draft.revision:
            self.status.setText('Wait for the current wording to finish validation.'); self._schedule_render(); return
        answer = QMessageBox.question(self, 'Generate final report',
            self.applied_label.text() + '\n\nI have reviewed this draft wording and applied scope. Generate this exact report revision?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes: return
        from freqinout.core.intelligence_report_draft import finalize_draft
        self._busy = True; self._generation += 1; self._refresh()
        submit_gui_work(self, self._executor, finalize_draft, (self.db_path, self._job_draft()),
            {'review_confirmed': True}, 'final', (self._generation, self._draft.revision))

    @staticmethod
    def _scope_description(preview):
        import datetime as dt
        filters = preview['filters']
        period = ' – '.join(dt.datetime.fromtimestamp(filters[k], dt.timezone.utc).strftime('%Y-%m-%d %H:%M') for k in ('start_ts', 'end_ts')) + ' UTC'
        names = {'source':'Source', 'topic':'Topic', 'area':'Reported area', 'traffic_type':'Traffic',
            'from_call':'From', 'message_group':'To', 'operator_group':'Operator group', 'role':'Role',
            'operator_state':'Operator state', 'fema_region':'FEMA region', 'operator_grid':'Operator grid',
            'message_type':'Message type', 'status':'Status'}
        refinements = ', '.join(label + ': ' + str(filters[k]) for k, label in names.items() if filters.get(k))
        if preview.get('search'): refinements += ', Keyword: ' + preview['search']
        if any(filters.get(k) for k in ('from_call','message_group','operator_group','role')):
            refinements += ', Identity: match ' + str(filters.get('match') or 'all')
        coverage = preview['coverage']
        return (f"{period}{' · ' + refinements if refinements else ''} · {len(preview['collection']['sources'])} sources · "
            f"Estimated {preview['airtime_seconds']/60:.1f} minutes / target {preview['target_minutes']:g} minutes. "
            f"Global index: {coverage['indexed_visible_parents']:,} of {coverage['visible_parents']:,} retained messages. "
            + ('Indexing is incomplete; this preview does not cover all retained traffic. ' if coverage['indexed_visible_parents'] < coverage['visible_parents'] else '')
            + (f"{coverage['partial_parents']:,} indexed messages globally have incomplete bodies; Normal reports exclude incomplete/conflicting traffic. " if coverage.get('partial_parents') else '')
            + (f"{preview['unavailable_count']} matching sources unavailable or ineligible; see Source detail. " if preview['unavailable_count'] else '')
            + 'Sources reflect the preview query; update to include later arrivals.')

    def incident_action_saved(self, result): self.status.setText('Incident review saved.')
    def incident_action_closed(self, result=0): pass

    def apply_theme(self, theme=None):
        self.primary.setStyleSheet(button_style('primary', theme or active_app_theme()))
        if self.preview_view: self.preview_view.apply_theme(theme)

    def _incident(self, action):
        if not self._preview or self._inputs() != self._applied or self._busy:
            self.status.setText('Build or update the preview before using its report sources.'); return
        self.incidentRequested.emit(action, deepcopy(self._preview['collection']))

    def _analyst(self):
        identity = self.preview_view._source if self.preview_view else ''
        source = next((s for s in self._preview['sources'] if s['item_id'] == identity), None) if self._preview else None
        if not source or source.get('report_blockers'):
            self.status.setText('Select an available source in the source reader first.'); return
        self.analystRequested.emit(deepcopy(source))

    def shutdown(self):
        if self._closed: return
        self._closed = True; self._cancel.set(); self._generation += 1
        self._render_timer.stop()
        cancel_gui_completions(self); self._executor.shutdown(wait=False, cancel_futures=True)

    def closeEvent(self, event):
        self.shutdown(); super().closeEvent(event)
