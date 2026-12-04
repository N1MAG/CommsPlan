"""Week canvas bridge to existing Planner ownership, review and save routes.

No persistence or scheduling authority lives here. The worker publishes the
dated model; each operator gesture resolves through the existing source owner.
"""
from __future__ import annotations

import datetime as dt

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QBoxLayout, QFrame, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget, QMessageBox

from freqinout.core.schedule_source_sets import LIVE_SOURCE_SET_ID, SELECTED_HF_DAILY_SOURCE_SET_KEY, SELECTED_HF_NET_SOURCE_SET_KEY
from freqinout.gui.plan_week_canvas import PlanWeekCanvas
from freqinout.gui.plan_view_focus import PlanViewFocus
from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import ThemedCheckBox, button_style, label_style, resolve_theme


class PlanWeekWorkspace(PlanViewFocus):
    def _init_week_workspace(self, layout):
        self._canvas_week_offset = 0
        self._canvas_cells = {}
        self._canvas_activities = {}
        self._canvas_selected_key = None
        self._canvas_publication = None
        self._canvas_prepared = None
        self._canvas_add_date = None
        self._canvas_route_note = ''
        self._canvas_header = QWidget()
        row = WrappingControlLayout(self._canvas_header, alignment=Qt.AlignLeft)
        self.canvas_previous_btn = QPushButton('‹ Previous')
        self.canvas_today_btn = QPushButton('This week')
        self.canvas_next_btn = QPushButton('Next ›')
        for button, amount in ((self.canvas_previous_btn, -1), (self.canvas_next_btn, 1)):
            button.clicked.connect(lambda _checked=False, n=amount: self._canvas_change_week(n))
        self.canvas_today_btn.clicked.connect(lambda: self._canvas_change_week(0, reset=True))
        self.canvas_week_label = QLabel('Week canvas')
        self.canvas_week_label.setWordWrap(True)
        self.canvas_week_label.setTextFormat(Qt.PlainText)
        self.canvas_sources_btn = QPushButton('Activity sources')
        self.canvas_sources_btn.setCheckable(True)
        self.canvas_sources_btn.toggled.connect(self._canvas_sources_visibility)
        self.canvas_local_check = ThemedCheckBox('Station local activities')
        self.canvas_local_check.setChecked(True)
        self.canvas_local_check.setToolTip('Show station-wide VHF/UHF/GMRS/Mesh reminders alongside this plan. These are saved in Local Nets and do not tune a radio.')
        self.canvas_local_check.toggled.connect(lambda: self.rebuild_table())
        self.canvas_add_btn = QPushButton('Add activity…')
        self.canvas_add_btn.setCheckable(True)
        self.canvas_add_btn.toggled.connect(self._canvas_show_library)
        for control in (self.canvas_previous_btn, self.canvas_today_btn, self.canvas_next_btn,
                        self.canvas_week_label, self.canvas_sources_btn, self.canvas_local_check, self.canvas_add_btn):
            row.addWidget(control)
        self.canvas_library = QFrame()
        self.canvas_library.setFrameShape(QFrame.StyledPanel)
        library_layout = QVBoxLayout(self.canvas_library)
        self.canvas_library_context = QLabel()
        self.canvas_library_context.setWordWrap(True)
        self.canvas_library_context.setTextFormat(Qt.PlainText)
        library_layout.addWidget(self.canvas_library_context)
        choices = QWidget()
        choice_layout = WrappingControlLayout(choices, alignment=Qt.AlignLeft)
        self.canvas_library_buttons = {}
        for owner, title in (('HF', 'Scheduled radio window…'), ('NET', 'Scheduled radio net…'), ('SOP', 'SOP duty…'), ('LOCAL', 'Manual / Mesh reminder…')):
            button = QPushButton(title)
            button.clicked.connect(lambda _checked=False, kind=owner: self._canvas_add_source(kind))
            choice_layout.addWidget(button)
            self.canvas_library_buttons[owner] = button
        library_layout.addWidget(choices)
        self.canvas_library.hide()
        self.week_canvas = PlanWeekCanvas()
        self.week_canvas.setObjectName('freqPlannerWeekCanvas')
        self.week_canvas.activity_selected.connect(self._canvas_select)
        self.week_canvas.activity_activated.connect(self._canvas_activate)
        self.week_canvas.add_requested.connect(self._canvas_add_for_day)
        self.week_canvas.move_requested.connect(self._canvas_move)
        self.week_canvas.content_geometry_changed.connect(self._queue_geometry_settle)
        self._canvas_workspace = QWidget()
        self._canvas_workspace_layout = QBoxLayout(QBoxLayout.LeftToRight, self._canvas_workspace)
        self._canvas_workspace_layout.setContentsMargins(0, 0, 0, 0)
        self._canvas_inspector = QWidget()
        self._canvas_inspector.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        inspector_layout = QVBoxLayout(self._canvas_inspector)
        inspector_layout.setContentsMargins(0, 0, 0, 0)
        self.canvas_details_btn = QPushButton('Activity details')
        self.canvas_details_btn.setCheckable(True)
        self.canvas_details_btn.setAccessibleName('Show selected activity details')
        self.canvas_details_btn.toggled.connect(self._canvas_details_toggled)
        inspector_layout.addWidget(self.canvas_details_btn)
        self._canvas_details_content = QWidget()
        self._canvas_details_layout = QVBoxLayout(self._canvas_details_content)
        self._canvas_details_layout.setContentsMargins(0, 0, 0, 0)
        self._canvas_empty_hint = QLabel('Select an activity to review its source and details.')
        self._canvas_empty_hint.setWordWrap(True)
        self._canvas_details_layout.addWidget(self._canvas_empty_hint)
        self._canvas_details_layout.addStretch(1)
        self.selected_window_card.installEventFilter(self)
        inspector_layout.addWidget(self._canvas_details_content, 0, Qt.AlignTop)
        inspector_layout.addStretch(1)
        self._canvas_workspace_layout.addWidget(self.week_canvas, 3)
        self._canvas_workspace_layout.addWidget(self._canvas_inspector, 1)
        # The page owns scrolling; virtual day lists expose all published cards.
        index = layout.indexOf(self.plan_windows_header)
        layout.insertWidget(index, self._canvas_header)
        layout.insertWidget(index + 1, self.canvas_library)
        layout.insertWidget(layout.indexOf(self.table), self._canvas_workspace)
        self.planner_view_combo.show()
        self.planner_view_combo.setAccessibleName('Plan view, including detailed views')
        self.window_view_tabs.hide()
        self.plan_windows_header.layout().addWidget(self.planner_view_combo)
        self._init_plan_view_focus()
        self.review_rf_guard_btn.setText('Review plan')
        self.review_rf_guard_btn.setToolTip('Review the full plan, including activities hidden by filters. Assignment remains a separate action.')
        self._canvas_apply_theme()
        self.planner_view_combo.blockSignals(True)
        self.window_view_tabs.blockSignals(True)
        index = self.planner_view_combo.findData('canvas')
        self.planner_view_combo.setCurrentIndex(index)
        self.window_view_tabs.setCurrentIndex(index)
        self.planner_view_combo.blockSignals(False)
        self.window_view_tabs.blockSignals(False)
        self._canvas_update_visibility()

    def _update_canvas_details_label(self):
        if not hasattr(self, 'canvas_details_btn'):
            return
        selected = bool(self._canvas_selected_key is not None and not self.selected_window_card.isHidden())
        title = self.selected_window_title_label.text().strip() if selected else ''
        full = 'Activity details: ' + (title or 'Select an activity')
        width = self.canvas_details_btn.fontMetrics().horizontalAdvance('M') * 32
        visible = self.canvas_details_btn.fontMetrics().elidedText(full, Qt.ElideRight, width)
        if self.canvas_details_btn.text() != visible:
            self.canvas_details_btn.setText(visible)
        self.canvas_details_btn.setAccessibleName(full)
        self.canvas_details_btn.setToolTip(full)
        self._canvas_empty_hint.setVisible(not selected)

    def _canvas_apply_theme(self):
        if not hasattr(self, 'week_canvas'):
            return
        theme = resolve_theme(self.settings)
        self.week_canvas.apply_theme(theme)
        if hasattr(self, 'plan_nets_chip'):
            self._style_plan_focus_controls()
        metrics = self.canvas_local_check.fontMetrics()
        self.canvas_local_check.setMinimumWidth(metrics.horizontalAdvance(self.canvas_local_check.text()) + 2 * metrics.lineSpacing())
        self.canvas_week_label.setStyleSheet(label_style('text', theme, weight=700))
        self.canvas_add_btn.setStyleSheet(button_style('eligible_primary', theme))
        for button in (self.canvas_previous_btn, self.canvas_today_btn, self.canvas_next_btn,
                       self.canvas_sources_btn, *self.canvas_library_buttons.values()):
            button.setStyleSheet(button_style('secondary', theme))

    def _canvas_update_visibility(self):
        if not hasattr(self, 'week_canvas'):
            return
        canvas = self._planner_view_mode() == 'canvas'
        self._canvas_workspace.setVisible(canvas)
        self.table.setVisible(not canvas)
        self._apply_canvas_inspector_layout()
        self._update_responsive_height_bounds()
        self._canvas_header.setVisible(canvas)
        self.canvas_library.setVisible(canvas and self.canvas_add_btn.isChecked())
        self.window_view_tabs.hide()
        self.band_toggle_btn.setVisible(not canvas)
        self.band_legend.setVisible(not canvas)
        self.plan_windows_heading.setText('Plan View')
        self._canvas_sources_visibility()

    @staticmethod
    def _move_plan_widget(widget, layout, index):
        """Move an existing control while retaining its explicit hidden state."""
        if layout.indexOf(widget) == index:
            return
        hidden = widget.isHidden()
        focus = QApplication.focusWidget()
        had_focus = focus is not None and (focus is widget or widget.isAncestorOf(focus))
        layout.insertWidget(index, widget)
        widget.setVisible(not hidden)
        if had_focus and focus.isVisible():
            focus.setFocus(Qt.OtherFocusReason)

    def _canvas_details_toggled(self, checked):
        if not checked and self._inline_draft_dirty():
            self.canvas_details_btn.blockSignals(True)
            self.canvas_details_btn.setChecked(True)
            self.canvas_details_btn.blockSignals(False)
            self._set_action_feedback('Your window edits are retained. Finish or cancel them before hiding activity details.')
            return
        self._canvas_details_content.setVisible(checked)
        self._queue_geometry_settle()

    def _apply_canvas_inspector_layout(self):
        if not hasattr(self, '_canvas_workspace'):
            return
        canvas = self._planner_view_mode() == 'canvas'
        compact = getattr(self, '_responsive_layout_mode', '') == 'compact'
        body = self.planner_body.layout()
        details = self._canvas_details_layout
        body.setStretch(body.indexOf(self._canvas_workspace), 1 if canvas else 0)
        if canvas:
            self._move_plan_widget(self.selected_window_card, details, 0)
            if compact:
                self._move_plan_widget(self.inline_editor_card, details, 1)
            else:
                self._move_plan_widget(self.inline_editor_card, body, body.indexOf(self.cell_inspector_label) + 1)
            direction = QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight
            if self._canvas_workspace_layout.direction() != direction:
                self._canvas_workspace_layout.setDirection(direction)
            desired = 0 if compact else 1
            if self._canvas_workspace_layout.indexOf(self._canvas_inspector) != desired:
                self._canvas_workspace_layout.removeWidget(self._canvas_inspector)
                self._canvas_workspace_layout.insertWidget(desired, self._canvas_inspector, 0 if compact else 1)
            self._canvas_workspace_layout.setStretch(self._canvas_workspace_layout.indexOf(self.week_canvas), 1 if compact else 3)
            self.canvas_details_btn.setVisible(compact)
            if compact and self._inline_draft_dirty() and not self.canvas_details_btn.isChecked():
                self.canvas_details_btn.setChecked(True)
            self._canvas_details_content.setVisible(not compact or self.canvas_details_btn.isChecked())
        else:
            self._move_plan_widget(self.selected_window_card, body, body.indexOf(self.plan_windows_header) + 1)
            self._move_plan_widget(self.inline_editor_card, body, body.indexOf(self.cell_inspector_label) + 1)
        self._update_canvas_details_label()

    def _canvas_sources_visibility(self, *_args):
        if not hasattr(self, 'canvas_sources_btn'):
            return
        canvas = self._planner_view_mode() == 'canvas'
        expanded = (not canvas or self.canvas_sources_btn.isChecked()
                    or (self._creating_new_frequency_plan and self.hf_daily_source_combo.currentIndex() < 0))
        self.source_workspace_host.setVisible(expanded)
        self.plan_source_link_label.setVisible(expanded)
        self.relink_plan_btn.setVisible(expanded)

    def _canvas_change_week(self, amount, *, reset=False):
        if self._inline_draft_dirty():
            self._set_action_feedback('Your window edits are retained. Finish or cancel them before changing the displayed week.')
            return
        self._canvas_week_offset = 0 if reset else max(-8, min(8, self._canvas_week_offset + amount))
        self._cancel_window_source_load()
        self.rebuild_table()

    def _canvas_publish(self, result):
        prepared = result.canvas_week
        if prepared is None:
            return
        from freqinout.gui.freq_planner_tab import EffectiveWindowCell
        self._canvas_cells = {
            activity['key']: EffectiveWindowCell(segment,
                hf_segments=(segment,) if segment.source == 'HF' else (),
                net_segments=(segment,) if segment.source == 'NET' else (),
                sop_segments=(segment,) if segment.source == 'SOP' else ()) if segment is not None else None
            for activity, segment in zip(prepared.activities, prepared.cells)
        }
        self._canvas_activities = {a['key']: a for a in prepared.activities}
        self._canvas_publication = result.snapshot
        self.canvas_week_label.setText(prepared.title)
        if self._canvas_selected_key not in self._canvas_cells:
            self._canvas_selected_key = None
            if not self._inline_draft_dirty():self.selected_window_card.hide()
        self._canvas_prepared = prepared
        self._canvas_apply_display_filter()
        self.week_canvas.setEnabled(True)
        self.canvas_previous_btn.setEnabled(self._canvas_week_offset > -8)
        self.canvas_next_btn.setEnabled(self._canvas_week_offset < 8)
        self._canvas_update_visibility()
        self.frequency_plan_action_hint_label.setText(
            'Select an activity for Where, When and What. Detailed views retain effective priority and radio lanes.')
        self._queue_geometry_settle()

    def _canvas_apply_display_filter(self):
        prepared = self._canvas_prepared
        if prepared is None:return
        activities = tuple(a for a in prepared.activities if self._plan_matches(a.get('categories',())))
        self.week_canvas.set_week(prepared.days,activities,prepared.status,
                                  timezone_name=getattr(prepared,'timezone_name','UTC'),
                                  display_timezone=getattr(prepared,'display_timezone',dt.timezone.utc))
        self._set_plan_focus_count(len(activities),len(prepared.activities),'activities')
        key = self._canvas_selected_key
        if key in self.week_canvas._by_key:
            self.week_canvas.set_selected_key(key)
            if self._canvas_current() and not self._inline_draft_dirty():
                self._canvas_select(key)
        elif key is not None and not self._inline_draft_dirty():
            self.selected_window_card.hide()
            self._selected_projection_cell = None
            self._inline_edit_segment = None
            self.inline_editor_card.hide()
            self._window_primary_edit = None
        self._refresh_plan_time_focus()

    def _canvas_uses_saved_snapshot(self):
        plan = self._selected_frequency_plan_row()
        return bool(plan and not self._frequency_plan_layers_dirty and not any(
            ref.startswith(('hf_daily_schedule:', 'hf_net_schedule:', 'sop_schedule_plan:'))
            for ref in self._source_refs_from_plan_row(plan)))

    def _canvas_current(self):
        return (not self._input_read_error and not self._projection_pending
                and not self._catalog_pending and self._planner_view_mode() == 'canvas'
                and self._canvas_publication == self._snapshot((), (), (), ()))

    def _canvas_select(self, key):
        if not self._canvas_current() or key not in self._canvas_cells:
            self._set_action_feedback('The week is updating. Your last view is retained; select the activity after it is ready.')
            return False
        if self._inline_draft_dirty():
            self.week_canvas.set_selected_key(self._canvas_selected_key)
            self._set_action_feedback('Your window edits are retained. Finish or cancel them before selecting another activity.')
            return False
        self._cancel_window_source_load()
        self._canvas_selected_key = key
        cell = self._canvas_cells[key]
        activity = self._canvas_activities[key]
        if activity.get('owner') == 'LOCAL':
            self._selected_projection_cell = None
            self._inline_edit_segment = None
            self._set_selected_window_card(activity['title'],
                f'Where: {activity["where"]}\nWhen: {activity["date"]} · {activity["time"]} · {activity["repeat"]}\n'
                f'What: {activity["what"]}\n{activity["reason"]}')
            for button in (*self._window_edit_buttons.values(), self.inline_update_plan_btn, self.inline_update_hf_daily_btn):
                button.setEnabled(False)
            self.other_window_layers.hide()
            self._window_primary_edit = lambda: self._canvas_open_local(activity['local_schedule_key'])
            self.window_edit_button.setText('Review local activity…')
            self.window_edit_button.show()
            self._update_canvas_details_label()
            return True
        self._set_projection_inspector(cell)
        segment = cell.segment
        raw = segment.raw
        what = str(raw.get('action_label') or raw.get('description') or raw.get('comment') or
                   ('Follow net and NCS instructions.' if segment.source == 'NET' else
                    'Follow the configured SOP.' if segment.source == 'SOP' else 'Monitor the configured operating group.'))
        source_detail = ('Saved plan snapshot; source editing requires explicit source links.'
                         if activity.get('source_label') == 'Saved plan window' else
                         self._window_source_name(segment) + '. Source edits may affect other linked plans.')
        self.selected_window_title_label.setText(self._effective_window_label(segment))
        self.selected_window_detail_label.setText(
            f'Where: {segment.group_name or "Group not specified"} · {segment.band} {segment.frequency} · {segment.mode}\n'
            f'When: {activity["date"]} · {activity["time"]} · {activity["repeat"]}\n'
            f'What: {what}\nSource: {source_detail}')
        if segment.source == 'SOP' and self._selected_sop_plan_source_id() != LIVE_SOURCE_SET_ID:
            # Named SOP-plan references belong to that plan, even when a ref
            # retains a valid legacy sop_profile_id. Never edit the live owner.
            self._window_primary_edit = self._canvas_open_sop_lanes
            self.window_edit_button.setText('Review SOP plan entry…')
            self.window_edit_button.show()
            self.other_window_layers.hide()
            for button in (*self._window_edit_buttons.values(), self.inline_update_plan_btn, self.inline_update_hf_daily_btn):
                button.setEnabled(False)
        if not activity.get('editable'):
            self._window_primary_edit = None
            self.window_edit_button.hide()
            self.other_window_layers.hide()
            for button in (*self._window_edit_buttons.values(), self.inline_update_plan_btn, self.inline_update_hf_daily_btn):
                button.setEnabled(False)
            self._set_action_feedback(activity.get('reason') or 'This source needs review before editing.')
        self._update_canvas_details_label()
        return True

    def _canvas_open_local(self, schedule_key=None):
        if not self._canvas_current():
            self._set_action_feedback('Wait for the current local activities before opening their source.')
            return
        self._navigate_to_tab('Local Nets')
        tab = getattr(self.window(), 'local_nets_tab', None)
        if tab is not None:
            self._install_window_source_return(tab, False)
            focused = tab.focus_cached_schedule(schedule_key) if schedule_key else False
            if schedule_key and not focused:
                self._set_action_feedback('Local Nets is open. Use its search to find the activity; no other entry was substituted.')

    def _canvas_open_sop_lanes(self):
        if not self._canvas_current():
            self._set_action_feedback('Wait for the current SOP plan inputs before opening its entries.')
            return
        self.planner_view_combo.setCurrentIndex(self.planner_view_combo.findData('operational'))
        self._set_action_feedback('Opened the selected SOP Schedule Plan lanes. Select its entry to edit the plan-local rule; the active SOP Builder was not substituted.')

    def _canvas_activate(self, key):
        if self._canvas_select(key):
            if not self._canvas_activities[key].get('editable'):
                self._set_action_feedback(self._canvas_activities[key].get('reason') or 'Review this activity in its source before editing.')
                return
            self._invoke_window_edit()

    def _canvas_move(self, key, target_date):
        if not self._canvas_select(key):
            return
        if not self._canvas_activities[key].get('editable'):
            self._set_action_feedback(self._canvas_activities[key].get('reason') or 'Review the source before moving this activity.')
            return
        try:
            target = dt.date.fromisoformat(target_date)
        except (TypeError, ValueError):
            return
        if self._canvas_activities[key].get('owner') == 'LOCAL':
            self._set_action_feedback('Local activity timing is edited in Local Nets, using its existing recurrence and exceptions. Nothing was moved.')
            self._canvas_open_local(self._canvas_activities[key]['local_schedule_key'])
            return
        snapshot = self._snapshot((), (), (), ())
        segment = self._canvas_cells[key].segment
        zone = self._current_timezone_label()[0] if self._show_local else 'UTC'
        note = (f'Move request: {target.strftime("%A %d %b %Y")} ({zone}). '
                f'This activity uses {segment.recurrence} recurrence. The existing editor changes its pattern; '
                'a one-date exception is not supported. Review the source day/time and all affected plans before Save.')
        reply = QMessageBox.question(self, 'Review repeating activity', note + '\n\nOpen the existing activity editor?',
                                     QMessageBox.Open | QMessageBox.Cancel, QMessageBox.Cancel)
        if reply != QMessageBox.Open:
            return
        if not self._canvas_current() or snapshot != self._snapshot((), (), (), ()):
            self._set_action_feedback('The plan changed while the move was being reviewed. Your schedules are unchanged.')
            return
        self._canvas_route_note = note
        try:
            self._invoke_window_edit()
        finally:
            self._canvas_route_note = ''
        self._set_action_feedback(note)

    def _canvas_show_library(self, checked):
        self.canvas_library.setVisible(bool(checked))
        self._canvas_library_text()
        if checked:
            self.planner_scroll.ensureWidgetVisible(self.canvas_library)

    def _canvas_add_for_day(self, date):
        if not self._canvas_current():
            self._set_action_feedback('Wait for the current week before choosing an activity source.')
            return
        self._canvas_add_date = date
        self.canvas_add_btn.setChecked(True)
        self._canvas_library_text()

    def _canvas_library_text(self):
        day = f' for {self._canvas_add_date}' if self._canvas_add_date else ''
        self.canvas_library_context.setText(
            f'Add an activity{day}: choose its owner below. Select or create the source under Activity sources. '
            'The source editor retains all recurrence, modem and SOP settings. Save there explicitly, then return to this plan. '
            'Shared sources can affect other plans; no schedule is changed by opening them.')

    def _canvas_add_source(self, owner):
        if not self._canvas_current():
            self._set_action_feedback('Wait for the current plan inputs before opening an activity source.')
            return
        if owner == 'LOCAL':
            self._canvas_open_local()
            return
        if self._canvas_uses_saved_snapshot():
            self.canvas_sources_btn.setChecked(True)
            self._set_action_feedback('This saved plan is a snapshot. Link the intended source schedules before adding shared activities; no source was substituted.')
            return
        settings_key = SELECTED_HF_DAILY_SOURCE_SET_KEY if owner == 'HF' else SELECTED_HF_NET_SOURCE_SET_KEY
        source_id = self._selected_source_set_id(settings_key) if owner != 'SOP' else None
        if owner != 'SOP' and (not source_id or (source_id != LIVE_SOURCE_SET_ID and source_id.startswith('__'))):
            self.canvas_sources_btn.setChecked(True)
            self._set_action_feedback('Choose the named Daily or Net source for this plan, then add the activity. No source was substituted.')
            return
        if owner == 'SOP':
            source_id = self._selected_sop_plan_source_id()
            if not source_id or (source_id != LIVE_SOURCE_SET_ID and source_id.startswith('__')):
                self.canvas_sources_btn.setChecked(True)
                self._set_action_feedback('Choose an active SOP source or a saved SOP Schedule Plan. Imported inactive packages are not active schedule layers.')
                return
            if source_id != LIVE_SOURCE_SET_ID:
                self.planner_view_combo.setCurrentIndex(self.planner_view_combo.findData('operational'))
                self._set_action_feedback('Opened the selected SOP Schedule Plan lanes. Review its exact entries here; the active SOP Builder was not substituted.')
                return
            self._on_build_sop_layer_clicked()
            tab = getattr(self.window(), 'sop_tab', None)
            if tab is not None:
                self._install_window_source_return(tab, False)
            return
        note = ('Add a new activity using the source editor’s Add Row action. '
                + (f'Requested date: {self._canvas_add_date}; enter its matching UTC recurrence day/time. ' if self._canvas_add_date else '')
                + 'This opens the existing source; it does not add or save a row automatically.')
        self._request_window_source(owner, source_id, None, source_name='HF Daily' if owner == 'HF' else 'HF Nets',
                                    instructions=note)
