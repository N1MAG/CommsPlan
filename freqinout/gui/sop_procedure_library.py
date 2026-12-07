"""Cached reusable procedure editor. The owner supplies data and performs all I/O."""
from collections import OrderedDict
from copy import deepcopy
from html import escape

from PySide6.QtCore import Qt, Signal, QEvent, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QCompleter, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSplitter, QStackedWidget, QTabWidget, QHeaderView,
    QTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget, QSizePolicy)

from freqinout.gui.current_page_stack import CurrentPageStack, CurrentPageTabs
from freqinout.gui.sop_timing_editor import SOPTimingEditor
from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, button_style, ThemedItemCheckDelegate, apply_text_size_accessibility_guards


class SOPProcedureLibrary(QDialog):
    save_requested = Signal()
    share_requested = Signal()
    entry_selected = Signal(str)
    source_selected = Signal(str)
    template_requested = Signal()
    adoption_requested = Signal()
    timing_preview_requested = Signal()
    calendar_setup_requested = Signal()
    work_requested = Signal()
    local_net_lookup_requested = Signal(str, str, str)
    source_update_requested = Signal()

    def __init__(self, parent=None, theme=None):
        super().__init__(parent)
        self._theme = dict(theme or active_app_theme())
        self._model = None
        self._dirty = False
        self._busy = False
        self._adoption_available = False
        self._work_available = False
        self._source_update_available = False
        self._loading = False
        self._procedure = None
        self._action = None
        self._binding_controls = {}
        self._binding_choices = {}
        self._requirements = {}
        self._setup_cache = OrderedDict()
        self.setWindowTitle('Procedure library')
        outer = QVBoxLayout(self)
        intro = QLabel('Edit a reusable procedure and review local setup. Save preserves wording; adoption is a separate reviewed action.', self)
        intro.setWordWrap(True)
        outer.addWidget(intro)
        selectors = WrappingControlLayout(alignment=Qt.AlignLeft, constrain_width=True)
        self.entries = QComboBox(self)
        self.entries.setAccessibleName('Saved working procedures')
        self.entries.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.entries.setMinimumContentsLength(18)
        self.entries.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.sources = QComboBox(self)
        self.sources.setAccessibleName('Reviewed source packages')
        self.sources.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sources.setMinimumContentsLength(18)
        self.sources.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.templates = QPushButton('SOP templates…', self)
        self.work_button = QPushButton('SOP work…', self)
        self.source_update_button = QPushButton('Source update…', self)
        self.work_button.setToolTip('Review registered reminders from adopted procedures. Your working edits remain unchanged.')
        selectors.addWidget(self.entries)
        selectors.addWidget(self.sources)
        selectors.addWidget(self.templates)
        selectors.addWidget(self.source_update_button)
        selectors.addWidget(self.work_button)
        outer.addLayout(selectors)
        self.status_label = QLabel('Choose a saved procedure or reviewed package to begin.', self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.actions = QTreeWidget(self.splitter)
        self.actions.setHeaderLabels(['Use', 'Procedures and actions'])
        self.actions.setTreePosition(1)
        self.actions.setItemDelegateForColumn(0, ThemedItemCheckDelegate(self.actions))
        self.actions.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.actions.header().setSectionResizeMode(1, QHeaderView.Stretch)
        self.actions.setAccessibleName('Procedures and actions')
        self.actions.setUniformRowHeights(False)
        self.scroll = QScrollArea(self.splitter)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs = CurrentPageTabs(self.scroll)
        self.scroll.setWidget(self.tabs)
        self.splitter.addWidget(self.actions)
        self.splitter.addWidget(self.scroll)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setSizes([self.fontMetrics().horizontalAdvance("M") * 25, self.fontMetrics().horizontalAdvance("M") * 50])
        outer.addWidget(self.splitter, 1)
        self.procedure_page = QWidget()
        pf = QFormLayout(self.procedure_page)
        pf.setRowWrapPolicy(QFormLayout.WrapAllRows)
        pf.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.name_edit = QLineEdit()
        self.summary_edit = QTextEdit()
        self.common_edit = QTextEdit()
        pf.addRow('Procedure name', self.name_edit)
        pf.addRow('Summary', self.summary_edit)
        pf.addRow('Common instructions', self.common_edit)
        self.tabs.addTab(self.procedure_page, 'Procedure')
        self.action_page = QWidget()
        af = QFormLayout(self.action_page)
        af.setRowWrapPolicy(QFormLayout.WrapAllRows)
        af.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.title_edit = QLineEdit()
        self.purpose_edit = QTextEdit()
        self.instructions_edit = QTextEdit()
        self.completion_edit = QTextEdit()
        for label, widget in [('Action title', self.title_edit), ('Purpose', self.purpose_edit),
                              ('Instructions', self.instructions_edit), ('Completion guidance', self.completion_edit)]:
            af.addRow(label, widget)
        self.tabs.addTab(self.action_page, 'Action')
        self.setup_page = CurrentPageStack()
        self.setup_layout = None
        self.tabs.addTab(self.setup_page, 'Local setup')
        self.timing_page = CurrentPageStack(self)
        self.timing_editor = None
        self.tabs.addTab(self.timing_page, 'Timing')
        self.tabs.currentChanged.connect(self._timing_tab_changed)
        for widget in (self.name_edit, self.summary_edit, self.common_edit, self.title_edit,
                       self.purpose_edit, self.instructions_edit, self.completion_edit):
            widget.setAccessibleName(next(label for label, obj in [
                ('Procedure name', self.name_edit), ('Summary', self.summary_edit),
                ('Common instructions', self.common_edit), ('Action title', self.title_edit),
                ('Purpose', self.purpose_edit), ('Instructions', self.instructions_edit),
                ('Completion guidance', self.completion_edit)] if obj is widget))
            if isinstance(widget, QTextEdit):
                widget.setAcceptRichText(False)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            if isinstance(widget, QTextEdit):
                line = widget.fontMetrics().lineSpacing()
                padding = widget.fontMetrics().height()
                widget.setMinimumHeight(line * 2 + padding)
                widget.setMaximumHeight(line * (8 if widget in (self.instructions_edit, self.common_edit) else 3) + padding)
            widget.textChanged.connect(self._edit)
        footer = QHBoxLayout()
        self.adopt_button = QPushButton('Review adoption…', self)
        self.adopt_button.setToolTip('Saved procedures stay inactive while activation compatibility is reviewed.')
        self.adopt_button.setEnabled(False)
        footer.addWidget(self.adopt_button)
        self.adoption_reason = QLabel('Saved procedures stay inactive. Activation awaits compatibility review.', self)
        self.adoption_reason.setWordWrap(True)
        footer.addWidget(self.adoption_reason, 1)
        self.share_button = QPushButton('Share…', self)
        self.save_button = QPushButton('Save working SOP', self)
        self.save_button.setStyleSheet(button_style('eligible_primary', self._theme))
        footer.addWidget(self.share_button)
        footer.addWidget(self.save_button)
        outer.addLayout(footer)
        self.entries.currentIndexChanged.connect(self._entry_changed)
        self.sources.currentIndexChanged.connect(self._source_changed)
        self.templates.clicked.connect(self.template_requested.emit)
        self.actions.currentItemChanged.connect(self._select)
        self.actions.itemChanged.connect(self._item_enabled)
        self.save_button.clicked.connect(self.save_requested.emit)
        self.share_button.clicked.connect(self.share_requested.emit)
        self.adopt_button.clicked.connect(self.adoption_requested.emit)
        self.work_button.clicked.connect(self.work_requested.emit)
        self.source_update_button.clicked.connect(self.source_update_requested.emit)
        self.set_entries([])
        self.set_sources([])
        # Keep traversal ownership on stable controls or each disposable page,
        # never on the library that outlives rebuilt timing/setup descendants.
        self._geometry_roots = (intro, self.entries, self.sources, self.templates, self.source_update_button, self.work_button,
            self.status_label, self.actions, self.procedure_page, self.action_page,
            self.tabs.tabBar(), self.adopt_button, self.adoption_reason,
            self.share_button, self.save_button)
        self._geometry_pending = False
        self._sync_geometry()
        self._sync()
        self.resize(1000, 700)

    def _combo_rows(self, combo, rows, id_key, prompt):
        selected = combo.currentData()
        blocked = combo.blockSignals(True)
        combo.clear()
        combo.addItem(prompt, '')
        for row in rows or []:
            combo.addItem(str(row.get('name') or 'Untitled'), str(row.get(id_key) or ''))
        index = combo.findData(selected)
        combo.setCurrentIndex(max(index, 0))
        combo.blockSignals(blocked)

    def set_entries(self, rows):
        self._combo_rows(self.entries, rows, 'entry_id', 'Choose a saved working SOP…')

    def set_sources(self, rows):
        self._combo_rows(self.sources, rows, 'draft_id', 'Choose a reviewed package…')

    def set_requirements(self, requirements):
        self._requirements = {row['procedure_id']: deepcopy(row) for row in requirements}
        for proc_id, form in self._setup_cache.items():
            self._update_setup_status(proc_id, form['status'])

    def set_binding_choices(self, choices):
        choices = deepcopy(choices or {})
        if choices == self._binding_choices:
            return
        self._binding_choices = choices
        for form in self._setup_cache.values():
            form['timing'].set_choices(self._binding_choices)
            for key, control in form['controls'].items():
                if isinstance(control, QLineEdit):
                    self._set_completer(control, key)
                else:
                    from freqinout.gui.sop_local_net_choice import SOPLocalNetChoice
                    if isinstance(control, SOPLocalNetChoice):
                        control.set_choices(self._binding_choices.get('local_net_occurrences', {}))

    def set_local_net_choices(self, procedure_id, key, payload):
        form = self._setup_cache.get(procedure_id)
        if form is not None:
            from freqinout.gui.sop_local_net_choice import SOPLocalNetChoice
            control = form['controls'].get(key)
            if isinstance(control, SOPLocalNetChoice):
                control.set_choices(payload)

    def _set_completer(self, control, key):
        choices = self._binding_choices.get(key, [])
        # QLineEdit owns and deletes its previous parented completer on replacement.
        control.setCompleter(QCompleter([str(value) for value in choices], control) if choices else None)

    def _clear_setup_cache(self):
        for form in self._setup_cache.values():
            page = form['page']
            self.setup_page.removeWidget(page)
            page.hide()
            page.deleteLater()
            self.timing_page.removeWidget(form['timing'])
            form['timing'].hide()
            form['timing'].deleteLater()
        self._setup_cache.clear()
        self._binding_controls = {}
        self.setup_layout = None
        self.setup_status = None
        self.timing_editor = None

    def _update_setup_status(self, proc_id, label):
        from freqinout.core.sop_timing import binding_label
        requirement = self._requirements.get(proc_id, {})
        missing = requirement.get('missing', [])
        reason = ('Complete local setup: ' + ', '.join(binding_label(key) for key in missing)
                  if missing else requirement.get('status', 'Save to validate local setup.'))
        if self._dirty:
            reason = 'Unsaved local setup · Save to validate requirements.'
        label.setText(reason)

    def _entry_changed(self, _):
        if not self._dirty and not self._busy and self.entries.currentData():
            self.entry_selected.emit(str(self.entries.currentData()))

    def _source_changed(self, _):
        if not self._dirty and not self._busy and self.sources.currentData():
            self.source_selected.emit(str(self.sources.currentData()))

    def set_model(self, model):
        if model is not None and model == self._model and not self._dirty:
            revision = model.get('revision',0)
            self.status_label.setText(f'Saved working revision {revision} · inactive' if revision else 'Unsaved working copy · Save to resume it later')
            self._sync()
            return
        previous = self.actions.currentItem()
        selected = previous.data(0, Qt.UserRole) if previous else None
        same = bool(model and self._model and model['document'].get('package_id') == self._model['document'].get('package_id'))
        tab = self.tabs.currentIndex()
        scroll = self.scroll.verticalScrollBar().value()
        self._loading = True
        self._clear_setup_cache()
        self._model = deepcopy(model) if model else None
        self._dirty = False
        self._procedure = self._action = None
        self.actions.clear()
        if self._model:
            for proc in self._model['document'].get('procedures', []):
                root = QTreeWidgetItem(['', str(proc.get('name', 'Procedure'))])
                root.setToolTip(1, '<p>' + escape(str(proc.get('name', 'Procedure'))) + '</p>')
                root.setData(0, Qt.UserRole, (proc.get('procedure_id'), None))
                self.actions.addTopLevelItem(root)
                for action in proc.get('actions', []):
                    item = QTreeWidgetItem(['', str(action.get('title', 'Action'))])
                    item.setToolTip(1, '<p>' + escape(str(action.get('title', 'Action'))) + '</p>')
                    item.setData(0, Qt.UserRole, (proc.get('procedure_id'), action.get('action_id')))
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    enabled = action.get('action_id') in self._model['setup'][proc['procedure_id']]['enabled_actions']
                    item.setCheckState(0, Qt.Checked if enabled else Qt.Unchecked)
                    root.addChild(item)
                root.setExpanded(True)
            current = None
            if same and selected:
                for index in range(self.actions.topLevelItemCount()):
                    parent = self.actions.topLevelItem(index)
                    for item in [parent] + [parent.child(i) for i in range(parent.childCount())]:
                        if item.data(0, Qt.UserRole) == selected:
                            current = item
            if self.actions.topLevelItemCount():
                self.actions.setCurrentItem(current or self.actions.topLevelItem(0))
            if same:
                self.tabs.setCurrentIndex(tab)
                self.scroll.verticalScrollBar().setValue(scroll)
            entry_id = self._model.get('entry_id')
            if entry_id:
                index = self.entries.findData(entry_id)
                name = '; '.join(p['name'] for p in self._model['document']['procedures'])
                blocked = self.entries.blockSignals(True)
                if index < 0:
                    self.entries.addItem(name, entry_id)
                    index = self.entries.count() - 1
                else:
                    self.entries.setItemText(index, name)
                self.entries.setCurrentIndex(index)
                self.entries.blockSignals(blocked)
            revision = self._model.get('revision', 0)
            self.status_label.setText(f'Saved working revision {revision} · inactive' if revision else 'Unsaved working copy · Save to resume it later')
        self._loading = False
        self._sync()

    def model(self):
        return deepcopy(self._model)

    def mark_edited(self):
        self._dirty = True
        self._sync()

    def selected_procedure_id(self):
        return self._procedure.get('procedure_id') if self._procedure else None

    def show_timing_preview(self, result):
        if self.timing_editor is None:
            return
        issues = result.get('issues', ())
        text = result['status']
        if issues:
            text += '\n' + issues[0]
            if len(issues) > 1:
                text += f' ({len(issues)-1} other actions need setup.)'
        self.timing_editor.set_preview(result['rows'], text)
        self.timing_editor.status_label.setToolTip('<p>' + '<br>'.join(escape(str(issue)) for issue in issues) + '</p>')

    def _timing_context(self):
        if self._model and self._procedure and self.timing_editor is not None:
            local = self._model['setup'][self._procedure['procedure_id']]
            self.timing_editor.set_context(self._procedure, self._model['document']['binding_definitions'],
                local['bindings'], local['enabled_actions'],
                selected_action_id=self._action.get('action_id') if self._action and self.tabs.currentIndex()==3 else None)

    def _timing_tab_changed(self, index):
        if index == 3:
            self._timing_context()

    def _timing_binding(self, key, value, procedure_id):
        self._binding_edit(key, '' if value == [] else value, procedure_id)

    def _timing_request(self, procedure_id, signal):
        if self.selected_procedure_id() == procedure_id and not self._loading and not self._busy:
            signal.emit()

    def set_busy(self, busy):
        self._busy = bool(busy)
        self._sync()

    def set_adoption_available(self, available):
        self._adoption_available = bool(available)
        self.adopt_button.setToolTip('Review the selected saved procedure and local setup before enabling reminder guidance. No radio changes.')
        self._sync()

    def set_work_available(self, available):
        self._work_available = bool(available)
        self._sync()

    def set_source_update_available(self, available):
        self._source_update_available = bool(available)
        self._sync()

    def can_review_adoption(self):
        return bool(self._adoption_available and self._model and self._model.get('entry_id')
                    and self._model.get('revision') and self.selected_procedure_id() and not self._dirty and not self._busy)

    def set_status(self, text):
        message = str(text)
        if self._dirty and 'unsaved' not in message.casefold():
            message += ' · Unsaved changes.'
        self.status_label.setText(message)

    def _sync(self):
        available = bool(self._model) and not self._busy
        for widget in (self.entries, self.sources, self.templates):
            widget.setEnabled(not self._busy and not self._dirty)
        self.splitter.setEnabled(available)
        self.save_button.setEnabled(available and (self._dirty or not self._model.get('entry_id')))
        self.share_button.setEnabled(available and not self._dirty and bool(self._model.get('entry_id')) if self._model else False)
        self.adopt_button.setEnabled(self.can_review_adoption())
        self.work_button.setEnabled(self._work_available and not self._busy)
        saved = bool(self._model and self._model.get('entry_id') and self._model.get('revision'))
        self.source_update_button.setEnabled(self._source_update_available and saved and not self._busy)
        self.source_update_button.setToolTip(
            'Open Procedure library from SOP Builder to review an update in its confirmed profile.' if not self._source_update_available
            else 'Save the working SOP before reviewing a source update.' if not saved
            else 'Compare a new source version with this saved SOP and your current edits. The original stays in place.')
        self.adoption_reason.setText('Review adoption to manage reminder ownership separately from Save.' if self.can_review_adoption()
            else 'Save your changes and select a procedure before adoption review.' if self._adoption_available
            else 'Saved procedures stay inactive. Activation awaits compatibility review.')
        if self._dirty:
            self.status_label.setText('Unsaved changes · save before selecting another procedure.')
            for proc_id, form in self._setup_cache.items():
                self._update_setup_status(proc_id, form['status'])

    def _select(self, item, _previous):
        if not item or not self._model:
            return
        proc_id, action_id = item.data(0, Qt.UserRole)
        same_procedure = self._procedure is not None and self._procedure.get('procedure_id') == proc_id
        self._procedure = next((p for p in self._model['document']['procedures'] if p.get('procedure_id') == proc_id), None)
        self._action = next((a for a in self._procedure.get('actions', []) if a.get('action_id') == action_id), None)
        self._loading = True
        if not same_procedure:
            self.name_edit.setText(self._procedure.get('name', ''))
            self.summary_edit.setPlainText(self._procedure.get('summary', ''))
            self.common_edit.setPlainText(self._model['document'].get('common_instructions', ''))
        for widget, key in [(self.title_edit, 'title'), (self.purpose_edit, 'purpose'),
                            (self.instructions_edit, 'instructions'), (self.completion_edit, 'completion_text')]:
            value = (self._action or {}).get(key, '')
            widget.setText(value) if isinstance(widget, QLineEdit) else widget.setPlainText(value)
        self.tabs.setTabEnabled(1, self._action is not None)
        if self.tabs.currentIndex() not in (2, 3):
            self.tabs.setCurrentIndex(1 if self._action else 0)
        if not same_procedure or proc_id not in self._setup_cache:
            self._make_bindings()
        # Hidden timing forms are not part of action/wording navigation.
        # Publish their current detached inputs on the explicit Timing visit.
        if self.tabs.currentIndex()==3:
            self._timing_context()
        self._loading = False

    def _make_bindings(self):
        proc_id = self._procedure['procedure_id']
        if proc_id in self._setup_cache:
            form = self._setup_cache.pop(proc_id)
            self._setup_cache[proc_id] = form
        else:
            if len(self._setup_cache) == 2:
                _, old = self._setup_cache.popitem(last=False)
                self.setup_page.removeWidget(old['page'])
                old['page'].hide()
                old['page'].deleteLater()
                self.timing_page.removeWidget(old['timing'])
                old['timing'].hide()
                old['timing'].deleteLater()
            page = QWidget()
            layout = QFormLayout(page)
            layout.setRowWrapPolicy(QFormLayout.WrapAllRows)
            layout.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            status = QLabel()
            status.setTextFormat(Qt.PlainText)
            status.setWordWrap(True)
            layout.addRow(status)
            controls = {}
            bindings = self._model['setup'][proc_id]['bindings']
            definitions = self._model['document'].get('binding_definitions', {})
            calendar_keys = set()
            for action in self._procedure.get('actions', []):
                cadence = action.get('cadence', {})
                if cadence.get('kind') in {'daily','weekly'}:
                    calendar_keys.update(cadence[key] for key in ('local_time_binding','timezone_binding','weekdays_binding') if key in cadence)
            from freqinout.core.sop_timing import FIELDS
            calendar_keys.update(key for key,definition in FIELDS.items() if definitions.get(key)==definition)
            for key in self._procedure.get('binding_keys', []):
                if key in calendar_keys:
                    continue
                definition = definitions.get(key, {})
                kind = definition.get('type', 'local_reference')
                label = QLabel()
                label.setTextFormat(Qt.PlainText)
                label.setText(key.replace('_', ' ').capitalize() + '\n' + str(definition.get('required', 'Review before use')))
                label.setWordWrap(True)
                if kind == 'enum':
                    control = QComboBox()
                    control.addItem('Unresolved', '')
                    for value in definition.get('values', []):
                        display = str(value).replace('_',' ').capitalize() if key=='responsibility' else str(value)
                        control.addItem(display, value)
                    index = control.findData(bindings.get(key, ''))
                    control.setCurrentIndex(max(index, 0))
                    control.currentIndexChanged.connect(lambda _, k=key, c=control, pid=proc_id: self._binding_edit(k, c.currentData(), pid))
                elif kind == 'local_net_occurrence_reference':
                    from freqinout.gui.sop_local_net_choice import SOPLocalNetChoice
                    control = SOPLocalNetChoice(page)
                    control.set_choices(self._binding_choices.get('local_net_occurrences', {}))
                    control.set_reference(bindings.get(key, ''))
                    control.reference_changed.connect(lambda value, k=key, pid=proc_id: self._binding_edit(k, value, pid))
                    control.search_requested.connect(lambda query, k=key, pid=proc_id: self.local_net_lookup_requested.emit(pid, k, query))
                else:
                    control = QLineEdit()
                    value = bindings.get(key, '')
                    control.setText(', '.join(map(str, value)) if isinstance(value, list) else str(value or ''))
                    if kind == 'iso_weekday_list': control.setPlaceholderText('Days 1–7, separated by commas')
                    self._set_completer(control, key)
                    control.textChanged.connect(lambda text, k=key, t=kind, pid=proc_id: self._binding_text(k, t, text, pid))
                control.setAccessibleName(key.replace('_', ' ').capitalize())
                controls[key] = control
                layout.addRow(label, control)
            timing = SOPTimingEditor(self.timing_page)
            timing.set_choices(self._binding_choices)
            timing.binding_edited.connect(lambda key,value,pid=proc_id:self._timing_binding(key,value,pid))
            timing.preview_requested.connect(lambda pid=proc_id:self._timing_request(pid,self.timing_preview_requested))
            timing.setup_requested.connect(lambda pid=proc_id:self._timing_request(pid,self.calendar_setup_requested))
            self.timing_page.addWidget(timing)
            form = {'page': page, 'layout': layout, 'status': status, 'controls': controls, 'timing': timing}
            self._setup_cache[proc_id] = form
            self.setup_page.addWidget(page)
        self.setup_page.setCurrentWidget(form['page'])
        self.timing_editor = form['timing']
        self.timing_page.setCurrentWidget(self.timing_editor)
        self.setup_layout = form['layout']
        self.setup_status = form['status']
        self._binding_controls = form['controls']
        self._update_setup_status(proc_id, self.setup_status)

    def _item_enabled(self, item, _column):
        if self._loading or not self._model or _column != 0:
            return
        proc_id, action_id = item.data(0, Qt.UserRole)
        if not action_id:
            return
        actions = self._model['setup'][proc_id]['enabled_actions']
        enabled = item.checkState(0) == Qt.Checked
        if enabled and action_id not in actions:
            actions.append(action_id)
        if not enabled and action_id in actions:
            actions.remove(action_id)
        self._dirty = True
        if self.tabs.currentIndex()==3:
            self._timing_context()
        else:
            self.timing_editor.mark_stale()
        self._sync()

    def _binding_text(self, key, kind, text, proc_id=None):
        value = text
        if kind == 'iso_weekday_list' and text.strip():
            parts = [part.strip() for part in text.split(',')]
            if all(part.isdigit() for part in parts): value = [int(part) for part in parts]
        self._binding_edit(key, value, proc_id)

    def _binding_edit(self, key, value, proc_id=None):
        if self._loading or not self._procedure or (proc_id is not None and proc_id != self._procedure['procedure_id']): return
        bindings = self._model['setup'][self._procedure['procedure_id']]['bindings']
        if value == '' or value is None:
            bindings.pop(key, None)
        else:
            bindings[key] = value
        self._dirty = True
        self.timing_editor.mark_stale()
        self._sync()

    def _edit(self):
        if self._loading or not self._procedure: return
        self._procedure.update(name=self.name_edit.text(), summary=self.summary_edit.toPlainText())
        self._model['document']['common_instructions'] = self.common_edit.toPlainText()
        if self._action:
            self._action.update(title=self.title_edit.text(), purpose=self.purpose_edit.toPlainText(),
                instructions=self.instructions_edit.toPlainText(), completion_text=self.completion_edit.toPlainText())
        item = self.actions.currentItem()
        if item:
            item.setText(1, self._action['title'] if self._action else self._procedure['name'])
            if item.parent() is not None:
                item.parent().setText(1, self._procedure['name'])
        self._dirty = True
        self.timing_editor.mark_stale()
        self._sync()

    def _sync_geometry(self):
        self._geometry_pending = False
        for root in self._geometry_roots:
            apply_text_size_accessibility_guards(root)
        for form in self._setup_cache.values():
            apply_text_size_accessibility_guards(form['page'])
            form['timing']._schedule_geometry()
        for widget in (self.summary_edit, self.common_edit, self.purpose_edit,
                       self.instructions_edit, self.completion_edit):
            line = widget.fontMetrics().lineSpacing()
            padding = widget.fontMetrics().height()
            widget.setMinimumHeight(line * 2 + padding)
            widget.setMaximumHeight(line * (8 if widget in (self.instructions_edit, self.common_edit) else 3) + padding)
        threshold = self.fontMetrics().horizontalAdvance('M') * 75
        orientation = Qt.Vertical if self.width() < threshold else Qt.Horizontal
        if self.splitter.orientation() != orientation:
            self.splitter.setOrientation(orientation)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) and hasattr(self, '_geometry_pending'):
            if not self._geometry_pending:
                self._geometry_pending = True
                QTimer.singleShot(0, self, self._sync_geometry)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        threshold = self.fontMetrics().horizontalAdvance('M') * 75
        orientation = Qt.Vertical if self.width() < threshold else Qt.Horizontal
        if self.splitter.orientation() != orientation: self.splitter.setOrientation(orientation)

    def reject(self):
        if self._busy: return
        if self._dirty:
            answer = QMessageBox.question(self, 'Unsaved changes', 'Discard unsaved procedure changes?',
                QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Discard: return
        super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)
