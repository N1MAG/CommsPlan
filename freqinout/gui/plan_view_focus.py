"""Display-only plan focus. Full source/projection/save/guard models stay intact."""
from __future__ import annotations
import datetime as dt
from dataclasses import dataclass
from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import QLabel, QPushButton
from freqinout.core.plan_view_focus import matches_categories, window_contains, focus_key, prepare_focus_descriptor
from .theme import button_style, label_style, resolve_theme, PlannedWindowDelegate, PLANNED_WINDOW_ROLE

PLAN_BOUNDS_ROLE = Qt.UserRole + 48
PLAN_ORIGINAL_ROLE = Qt.UserRole + 49


@dataclass
class _FocusItem:
    item: object
    categories: frozenset
    text: str
    tooltip: str
    flags: object
    choices: dict



class PlanViewFocus:
    def _init_plan_view_focus(self):
        self._plan_filter_state = (False, False)
        self._plan_focus_items = []
        self._plan_hidden_table_selection = None
        self._plan_hidden_table_mode = None
        self._plan_table_mode = None
        self._plan_focus_zone = dt.timezone.utc
        self.plan_nets_chip = QPushButton('Nets')
        self.plan_sop_chip = QPushButton('SOP')
        for button, name in ((self.plan_nets_chip,'Nets'),(self.plan_sop_chip,'SOP')):
            button.setCheckable(True)
            button.setAccessibleName('Show '+name+' activities')
            button.setToolTip('Display filter only. Both chips combine Nets or SOP. With neither selected, show all activities. Full-plan validation is unchanged.')
            button.toggled.connect(self._on_plan_focus_filter_changed)
            self.plan_windows_header.layout().addWidget(button)
        self.plan_all_activities_btn = QPushButton('All activities')
        self.plan_all_activities_btn.clicked.connect(self._clear_plan_focus_filters)
        self.plan_windows_header.layout().addWidget(self.plan_all_activities_btn)
        self.plan_filter_count = QLabel()
        self.plan_filter_count.setWordWrap(False)
        self.plan_filter_count.setAccessibleName('Displayed plan activity count')
        self.plan_windows_header.layout().addWidget(self.plan_filter_count)
        self.plan_now_label = QLabel()
        self.plan_now_label.setWordWrap(False)
        self.plan_now_label.setToolTip('Now identifies a planned window, not radio tuning, execution or scheduler ownership.')
        self.plan_windows_header.layout().addWidget(self.plan_now_label)
        self.table.setItemDelegate(PlannedWindowDelegate(self.table))
        self._style_plan_focus_controls()

    def _style_plan_focus_controls(self):
        theme = resolve_theme(self.settings)
        for button, label in ((self.plan_nets_chip,'Nets'),(self.plan_sop_chip,'SOP')):
            button.setText(('✓ ' if button.isChecked() else '') + label)
            button.setStyleSheet(button_style('eligible_primary' if button.isChecked() else 'secondary', theme))
        self.plan_all_activities_btn.setStyleSheet(button_style('secondary',theme))
        self.plan_all_activities_btn.setEnabled(any(self._plan_filter_state))
        self.plan_filter_count.setStyleSheet(label_style('text_muted',theme))
        self.plan_now_label.setStyleSheet(label_style('text',theme))

    def _on_plan_focus_filter_changed(self, *_args):
        new = (self.plan_nets_chip.isChecked(), self.plan_sop_chip.isChecked())
        if self._inline_draft_dirty():
            for button, value in zip((self.plan_nets_chip,self.plan_sop_chip),self._plan_filter_state):
                with QSignalBlocker(button): button.setChecked(value)
            self._set_action_feedback('Your window edits are retained. Finish or cancel them before filtering the display.')
            return
        self._plan_filter_state = new
        self._style_plan_focus_controls()
        self._apply_plan_focus_filters()

    def _clear_plan_focus_filters(self):
        if self._inline_draft_dirty():
            self._set_action_feedback('Your window edits are retained. Finish or cancel them before filtering the display.')
            return
        for button in (self.plan_nets_chip,self.plan_sop_chip):
            with QSignalBlocker(button):button.setChecked(False)
        self._on_plan_focus_filter_changed()

    def _plan_matches(self, categories):
        nets, sop = self._plan_filter_state
        return matches_categories(categories,nets=nets,sop=sop)

    def _set_plan_focus_count(self, shown, total, noun):
        nets,sop = self._plan_filter_state
        scope = 'Nets + SOP' if nets and sop else 'Nets' if nets else 'SOP' if sop else 'All'
        self.plan_filter_count.setText(f'{scope} · {shown} of {total} {noun}' + (' · No matches' if not shown and (nets or sop) else ''))
        self.plan_filter_count.setToolTip('Counts describe the loaded display only. Source limits, complete-plan validation and warnings still apply.')

    def _apply_plan_focus_filters(self):
        if self._planner_view_mode()=='canvas':
            self._canvas_apply_display_filter()
            return
        if self._plan_table_mode != self._planner_view_mode():return
        grid = self._plan_table_mode in {'blended','operational'}
        total = shown = 0
        selected = self.table.currentItem()
        # Row hiding follows item identity after sorting, never a remembered row.
        with QSignalBlocker(self.table):
            for entry in self._plan_focus_items:
                item = entry.item
                matches = self._plan_matches(entry.categories)
                total += 1;shown += bool(matches)
                if grid:
                    text = entry.text
                    if any(self._plan_filter_state):
                        text = entry.choices[self._plan_filter_state][1][0 if self._show_band else 1]
                    item.setText(text if matches else '')
                    item.setToolTip(('Filtered display; full source context:\n' if any(self._plan_filter_state) and matches else '') + entry.tooltip if matches else 'Hidden by display filters. Choose All activities to see the complete context.')
                    item.setFlags(entry.flags if matches else Qt.NoItemFlags)
                else:
                    self.table.setRowHidden(item.row(),not matches)
                if selected is not None and not matches and (selected is item or (not grid and selected.row()==item.row())):
                    self._plan_hidden_table_selection = (item.data(Qt.UserRole),selected.column())
                    self._plan_hidden_table_mode = self._plan_table_mode
                    self.table.clearSelection();self.table.setCurrentCell(-1,-1)
                    self.selected_window_card.hide()
                    self._selected_projection_cell = None
                    self._inline_edit_segment = None
                    self.inline_editor_card.hide()
                    self._window_primary_edit = None
            remembered = self._plan_hidden_table_selection
            if remembered is not None:
                match = next((entry.item for entry in self._plan_focus_items
                              if entry.item.data(Qt.UserRole)==remembered[0] and self._plan_matches(entry.categories)),None)
                if match is not None:
                    self.table.setCurrentCell(match.row(),remembered[1])
                    self.table.setItemSelected(self.table.item(match.row(),remembered[1]),True)
                    self._plan_hidden_table_selection = None
                    if not self._projection_pending and not self._input_read_error:
                        self._on_schedule_cell_clicked(match.row(),remembered[1])
        self._set_plan_focus_count(shown,total,'cells' if grid else 'rows')
        self._refresh_plan_time_focus()

    def _invalidate_plan_item_focus(self):
        # QTableWidget destroys its items on clearContents, including failure
        # restoration. Never leave borrowed C++ wrappers in a clock cache.
        self._plan_focus_items = []
        self._plan_table_mode = None

    def _prepare_plan_table_focus(self, result):
        self._plan_focus_items = []
        if self._plan_hidden_table_mode is not None and self._plan_hidden_table_mode != result.mode:
            self._plan_hidden_table_selection = None
        self._plan_table_mode = result.mode
        self._plan_focus_zone = getattr(result,'display_timezone',dt.timezone.utc)
        if result.mode=='canvas':return
        grid = result.mode in {'blended','operational'}
        for row in range(self.table.rowCount()):
            self.table.setRowHidden(row,False)
            for column in range(self.table.columnCount()):
                item = self.table.item(row,column)
                if item is None:continue
                cell = item.data(Qt.UserRole)
                if cell is None:continue
                original = item.data(PLAN_ORIGINAL_ROLE)
                if original is None:
                    original = item.text(),item.toolTip(),item.flags().value
                    item.setData(PLAN_ORIGINAL_ROLE,original)
                descriptor = (getattr(result,'focus_descriptors',None) or {}).get(focus_key(cell))
                if descriptor is None:
                    # Isolated legacy/test publications may lack derived metadata;
                    # the production worker always supplies it with the result.
                    descriptor = prepare_focus_descriptor(cell,result.week_sunday)
                categories,choices=descriptor
                bounds = item.data(PLAN_BOUNDS_ROLE)
                if bounds is not None:
                    choices={state:(tuple(bounds) if matches_categories(categories,nets=state[0],sop=state[1]) else (),labels)
                             for state,(_windows,labels) in choices.items()}
                self._plan_focus_items.append(_FocusItem(item,categories,original[0],original[1],
                                                        Qt.ItemFlag(original[2]),choices))
                if not grid:break
        self._apply_plan_focus_filters()

    def _restore_plan_item_focus(self):
        published = getattr(self,'_published_window_view',None)
        result = self._window_view_results.get(published[0]) if published else None
        if result is not None:self._prepare_plan_table_focus(result)

    def _refresh_plan_time_focus(self, now=None):
        if not hasattr(self,'plan_now_label') or not getattr(self,'_tab_active',True):return
        now = now or dt.datetime.now(dt.timezone.utc)
        ready = not (self._input_read_error or self._projection_pending or self._catalog_pending)
        active = 0
        if self._planner_view_mode()=='canvas':
            ready = ready and self._canvas_publication == getattr(self,'_latest_projection_snapshot',None)
            self.week_canvas.set_now(now if ready else None)
            active = sum(bool(bounds and window_contains(*bounds,now)) for _item,bounds,*_ in self.week_canvas._clock_items.values()) if ready else 0
            zone = self.week_canvas._timezone
        else:
            ready = ready and self._plan_table_mode == self._planner_view_mode()
            zone = self._plan_focus_zone
            for entry in self._plan_focus_items:
                current = ready and any(window_contains(*window,now) for window in entry.choices[self._plan_filter_state][0])
                item = entry.item
                if bool(item.data(PLANNED_WINDOW_ROLE)) != bool(current):
                    item.setData(PLANNED_WINDOW_ROLE,bool(current))
                    item.setData(Qt.AccessibleTextRole,('Now · planned window. ' if current else '')+entry.text)
                if current:active+=1
        # The worker's existing projection owns zone/date and the GUI caches
        # own freshness flags. No Settings lookup, JSON rebuild or sort-key edit.
        local = now.astimezone(zone)
        detail = ' · Pattern view' if self._planner_view_mode()=='radio' else f' · {active} planned'
        value = local.strftime('Now · %a %H:%M %Z') + (detail if ready else ' · Updating')
        if self.plan_now_label.text()!=value:self.plan_now_label.setText(value)
