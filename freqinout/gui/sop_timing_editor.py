"""Cached, presentation-only calendar bindings and preview for SOP procedures."""
from __future__ import annotations

from copy import deepcopy
from html import escape
from itertools import islice

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout,
    QGridLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QSpinBox,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from freqinout.core.sop_timing import FIELDS
from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import (ThemedCheckBox, active_app_theme, apply_text_size_accessibility_guards,
                                  button_style, font_derived_widget_height,
                                  item_view_height_for_rows, label_style)


class SOPTimingEditor(QWidget):
    """Edit supplied bindings; the caller owns validation, persistence and preview."""

    binding_edited = Signal(str, object)
    preview_requested = Signal()
    setup_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._choices = {}
        self._context = ({}, {}, {}, (), None)
        self._loading = False
        self._geometry_pending = False
        self._geometry_width = -1
        self._fields_hint = None
        self._has_preview = False
        self.controls = {}
        self._common_holders = []
        self._weekday_holders = []
        self._action_forms = []
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(max(1, self.fontMetrics().lineSpacing() // 2))
        self.heading = self._label('Calendar timing', 'text')
        self._root.addWidget(self.heading)
        self.intro = self._label('Set local calendar details for enabled actions. Missing values can be saved and completed later.', 'muted')
        self._root.addWidget(self.intro)
        self.setup_button = QPushButton('Add calendar setup', self)
        self.setup_button.clicked.connect(self.setup_requested.emit)
        self._root.addWidget(self.setup_button, 0, Qt.AlignLeft)
        self.setup_hint = self._label('Add calendar setup to edit timing for this saved procedure.', 'muted')
        self._root.addWidget(self.setup_hint)
        self.fields = QWidget(self)
        self.fields.installEventFilter(self)
        self.fields_layout = QVBoxLayout(self.fields)
        self.fields_layout.setContentsMargins(0, 0, 0, 0)
        self._root.addWidget(self.fields)
        self._root.addWidget(self._label('The 8-week preview covers all enabled actions in this procedure. Dates are illustrative planning dates, not active obligations.', 'muted'))
        self.preview_button = QPushButton('Preview 8 weeks', self)
        self.preview_button.setStyleSheet(button_style('secondary', active_app_theme()))
        self.preview_button.clicked.connect(self.preview_requested.emit)
        self._root.addWidget(self.preview_button, 0, Qt.AlignLeft)
        self.status_label = self._label('Preview has not been requested.', 'muted')
        self._root.addWidget(self.status_label)
        self.preview_table = QTreeWidget(self)
        self.preview_table.setObjectName('sopTimingPreview')
        self.preview_table.setColumnCount(4)
        self.preview_table.setHeaderLabels(['Action', 'Local date and time', 'Timezone / offset', 'Due UTC'])
        self.preview_table.setRootIsDecorated(False)
        self.preview_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.preview_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.preview_table.header().setSectionResizeMode(QHeaderView.Stretch)
        self.preview_table.setMaximumHeight(self.fontMetrics().lineSpacing() * 11)
        self._root.addWidget(self.preview_table)
        self._sync_geometry()
        self.set_context({}, {}, {}, ())

    @staticmethod
    def _label(text, role='text'):
        label = QLabel(str(text))
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setProperty('sopTimingRole', role)
        label.setStyleSheet(label_style(role, active_app_theme()))
        return label

    def set_choices(self, choices):
        """Replace cached per-binding choices (for example IANA timezones)."""
        choices = deepcopy(choices or {})
        if choices == self._choices:
            return
        self._choices = choices
        for key, control in self.controls.items():
            if not isinstance(control, QComboBox):
                continue
            edit = control.lineEdit()
            text, cursor = control.currentText(), edit.cursorPosition()
            blocked = control.blockSignals(True)
            edit_blocked = edit.blockSignals(True)
            control.clear()
            control.addItems([str(value) for value in choices.get(key, ())])
            control.setCurrentIndex(-1)
            control.setEditText(text)
            edit.setCursorPosition(min(cursor, len(text)))
            edit.blockSignals(edit_blocked)
            control.blockSignals(blocked)

    def set_context(self, procedure, definitions, bindings, enabled_actions, *, selected_action_id=None):
        incoming = deepcopy((procedure or {}, definitions or {}, bindings or {}, enabled_actions or (), selected_action_id))
        if incoming == self._context and self.fields_layout.count():
            return
        old_procedure = self._context[0]
        old_id = old_procedure.get('procedure_id',old_procedure.get('key'))
        new_id = (procedure or {}).get('procedure_id',(procedure or {}).get('key'))
        if self._has_preview and new_id != old_id:
            self.preview_table.clear()
            self.status_label.setText('Preview has not been requested for this procedure.')
            self._has_preview = False
        elif self._has_preview and (procedure != old_procedure or bindings != self._context[2] or enabled_actions != self._context[3]):
            self.mark_stale()
        self._context = incoming
        procedure, definitions, bindings, enabled, selected = self._context
        self._loading = True
        while self.fields_layout.count():
            item = self.fields_layout.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.controls = {}
        self._common_holders = []
        self._weekday_holders = []
        self._action_forms = []
        enabled_items = [a for a in procedure.get('actions', ()) if isinstance(a, dict)
                         and (a.get('action_id') in enabled or a.get('key') in enabled)]
        actions = [a for a in enabled_items
                   if selected is None or selected in (a.get('action_id'), a.get('key'))]
        calendars = [a for a in actions if (a.get('cadence') or {}).get('kind') in ('daily', 'weekly')]
        required = set(FIELDS)
        has_calendar = any((a.get('cadence') or {}).get('kind') in ('daily', 'weekly') for a in enabled_items)
        collision = any(key in definitions and definitions[key] != definition for key, definition in FIELDS.items())
        setup_available = (all(definitions.get(key) == definition for key, definition in FIELDS.items())
                           and required.issubset(set(procedure.get('binding_keys', ()))))
        needs_setup = has_calendar and not setup_available
        self.setup_button.setVisible(needs_setup)
        self.setup_hint.setVisible(needs_setup)
        self.setup_hint.setText('Calendar setup needs review; existing fields are preserved.' if collision else
                                'Add calendar setup to edit timing for this saved procedure.')
        self.preview_button.setEnabled(has_calendar and setup_available)
        if calendars and not collision:
            common = QWidget()
            common.setObjectName('sopTimingCommonFields')
            flow = WrappingControlLayout(common, alignment=Qt.AlignLeft, constrain_width=True)
            flow.setContentsMargins(0, 0, 0, 0)
            self.fields_layout.addWidget(common)
            common.setEnabled(not needs_setup)
            start_form = self._flow_form(flow)
            self._add_line(start_form, 'cp_calendar_start', 'Start date', bindings, 'YYYY-MM-DD')
            end_form = self._flow_form(flow)
            self._add_line(end_form, 'cp_calendar_end', 'End date (not included)', bindings, 'YYYY-MM-DD')
            form = self._flow_form(flow)
            spin = QSpinBox()
            spin.setRange(0, 1440)
            spin.setSpecialValueText('Choose window')
            try:
                spin.setValue(int(bindings.get('cp_task_window') or 0))
            except (ValueError, TypeError):
                spin.setValue(0)
            spin.valueChanged.connect(lambda value: self._edited('cp_task_window', str(value) if value else ''))
            spin.setAccessibleName('Task window in minutes')
            self.controls['cp_task_window'] = spin
            form.addRow('Task window (minutes)', spin)
        seen = set()
        descriptions = {'manual': 'Manual', 'on_entry': 'On condition entry',
                        'linked_occurrence': 'Linked occurrence'}
        for kind, label in descriptions.items():
            group = [a for a in actions if (a.get('cadence') or {}).get('kind') == kind]
            if group:
                guidance = self._label(f'{label}: {len(group)} action(s); no calendar dates generated.', 'muted')
                guidance.setToolTip('<qt>' + '<br>'.join(escape(str(a.get('title') or a.get('key') or 'Action')) for a in group) + '</qt>')
                self.fields_layout.addWidget(guidance)
        for action in actions:
            cadence = action.get('cadence') or {}
            kind = cadence.get('kind')
            title = action.get('title') or action.get('key') or 'Action'
            if kind not in ('daily', 'weekly'):
                continue
            self.fields_layout.addWidget(self._label(str(title), 'text'))
            form = self._form()
            form.parentWidget().setEnabled(not needs_setup)
            for pointer, label in (('weekdays_binding', 'Weekdays'), ('local_time_binding', 'Local time (HH:MM)'), ('timezone_binding', 'Timezone')):
                key = cadence.get(pointer)
                if not key or key in seen:
                    continue
                seen.add(key)
                if pointer == 'weekdays_binding':
                    self._add_days(form, key, bindings, definitions.get(key, {}))
                elif pointer == 'timezone_binding':
                    combo = QComboBox()
                    combo.setEditable(True)
                    combo.setInsertPolicy(QComboBox.NoInsert)
                    combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                    combo.setMinimumContentsLength(12)
                    combo.addItems([str(x) for x in self._choices.get(key, ())])
                    combo.setCurrentIndex(-1)
                    combo.setEditText(str(bindings.get(key) or ''))
                    combo.lineEdit().setPlaceholderText('Choose an IANA timezone')
                    combo.setAccessibleName(label)
                    combo.editTextChanged.connect(lambda text, k=key: self._edited(k, text))
                    self.controls[key] = combo
                    form.addRow(label, combo)
                else:
                    self._add_line(form, key, label, bindings, 'HH:MM')
        if not actions:
            text = 'The selected action is not enabled.' if selected is not None else 'Enable an action to configure its timing.'
            self.fields_layout.addWidget(self._label(text, 'muted'))
        self._loading = False
        self._schedule_geometry()

    def _flow_form(self, flow):
        holder = QWidget()
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.WrapAllRows)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self._common_holders.append(holder)
        flow.addWidget(holder)
        return form

    def _form(self):
        holder = QWidget()
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.WrapAllRows)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.fields_layout.addWidget(holder)
        self._action_forms.append(holder)
        return form

    def _add_line(self, form, key, label, bindings, placeholder):
        edit = QLineEdit(str(bindings.get(key) or ''))
        edit.setPlaceholderText(placeholder)
        edit.setAccessibleName(label)
        edit.textChanged.connect(lambda text, k=key: self._edited(k, text))
        self.controls[key] = edit
        form.addRow(label, edit)

    def _add_days(self, form, key, bindings, definition):
        holder = QWidget()
        grid = QGridLayout(holder)
        self._weekday_holders.append(holder)
        grid.setContentsMargins(0, 0, 0, 0)
        values = bindings.get(key) or []
        if not isinstance(values, (list, tuple, set)):
            values = []
        checks = []
        for i, name in enumerate(('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')):
            check = ThemedCheckBox(name)
            check.setAccessibleName(name)
            check.setChecked(i + 1 in values)
            checks.append(check)
            grid.addWidget(check, i // 4, i % 4)
        hint = self._label('', 'muted')
        def changed(checked, selected):
            maximum = definition.get('max_items')
            if checked and isinstance(maximum, int) and sum(c.isChecked() for c in checks) > maximum:
                if maximum == 1:
                    for other in checks:
                        if other is not selected and other.isChecked():
                            other.blockSignals(True)
                            other.setChecked(False)
                            other.blockSignals(False)
                else:
                    selected.blockSignals(True)
                    selected.setChecked(False)
                    selected.blockSignals(False)
                    hint.setText(f'Choose at most {maximum} weekdays.')
                    return
            hint.clear()
            self._edited(key, [i + 1 for i, c in enumerate(checks) if c.isChecked()])
        for check in checks:
            check.toggled.connect(lambda checked, c=check: changed(checked, c))
        self.controls[key] = checks
        minimum, maximum = definition.get('min_items'), definition.get('max_items')
        suffix = f' (choose {minimum})' if minimum and minimum == maximum else (f' (choose {minimum}–{maximum})' if minimum and maximum else '')
        form.addRow('Weekdays' + suffix, holder)
        form.addRow(hint)

    def _edited(self, key, value):
        if self._loading:
            return
        bindings = self._context[2]
        if value in ('', None, []):
            bindings.pop(key, None)
        else:
            bindings[key] = deepcopy(value)
        self.mark_stale()
        self.binding_edited.emit(key, value)

    def mark_stale(self):
        if self._has_preview:
            self.status_label.setText('Inputs changed; the previous preview is out of date. Preview again to refresh.')
            self._schedule_geometry()

    def set_preview(self, rows, status):
        """Display a supplied coherent result; no calendar work runs in this widget."""
        self.preview_table.clear()
        rows = list(islice(iter(rows or ()), 1001))
        for row in rows[:1000]:
            local = f"{row.get('local_date', '')} {row.get('local_time', '')}".strip()
            if row.get('gap_adjusted'):
                local += ' (adjusted for clock change)'
            zone = f"{row.get('timezone', '')} {row.get('utc_offset', '')}".strip()
            posture = row.get('condition', row.get('condition_levels', ''))
            if isinstance(posture, (list, tuple)):
                posture = ', '.join(map(str, posture))
            action = str(row.get('action', ''))
            if posture:
                action += f' · {posture}'
            item = QTreeWidgetItem([action, local, zone, str(row.get('due_utc', ''))])
            for column in range(4):
                item.setToolTip(column, '<qt>' + escape(item.text(column)) + '</qt>')
            self.preview_table.addTopLevelItem(item)
        text = str(status or '')
        if len(rows) > 1000:
            text += ' Showing the first 1,000 rows.'
        self.status_label.setText(text)
        self._has_preview = True
        self._schedule_geometry()

    def _schedule_geometry(self):
        if not self._geometry_pending:
            self._geometry_pending = True
            QTimer.singleShot(0, self, self._sync_geometry)

    def _sync_geometry(self):
        self._geometry_pending = False
        self._root.setSpacing(max(1, self.fontMetrics().lineSpacing() // 2))
        theme = active_app_theme()
        # The supported PySide builds retain wrappers returned by findChildren
        # on the receiver after descendant widgets are destroyed.
        # Scope traversal to stable direct controls and disposable field roots,
        # so a rebuilt form can release its descendant wrappers with the form.
        roots = [self._root.itemAt(i).widget() for i in range(self._root.count())]
        roots = [root for root in roots if root is not None and root is not self.fields]
        roots.extend(self.fields_layout.itemAt(i).widget() for i in range(self.fields_layout.count()))
        for root in roots:
            if root is None:
                continue
            labels = [root] if isinstance(root, QLabel) else root.findChildren(QLabel)
            for label in labels:
                role = label.property('sopTimingRole')
                if role:
                    label.setStyleSheet(label_style(role, theme))
            apply_text_size_accessibility_guards(root, include_widths=False)
        self.preview_button.setStyleSheet(button_style('secondary', theme))
        header = self.preview_table.header()
        header_height = max(header.minimumHeight(), header.sizeHint().height(),
                            font_derived_widget_height(header, vertical_padding=10, floor=0))
        scrollbar_height = self.preview_table.horizontalScrollBar().sizeHint().height()
        preview_minimum = (item_view_height_for_rows(self.preview_table, visible_rows=3, include_header=False)
                           + header_height + scrollbar_height)
        self.preview_table.setMaximumHeight(max(preview_minimum, self.fontMetrics().lineSpacing() * 11))
        self.preview_table.setMinimumHeight(preview_minimum)
        for holder in self._common_holders:
            form = holder.layout()
            field = form.itemAt(0, QFormLayout.FieldRole).widget()
            label = form.labelForField(field)
            if isinstance(field, QLineEdit):
                width = field.fontMetrics().horizontalAdvance('YYYY-MM-DD') + 2 * field.fontMetrics().height()
            else:
                width = field.sizeHint().width()
            holder.setMinimumWidth(max(width, label.sizeHint().width(), field.minimumSizeHint().width()))
            form.invalidate()
            holder.setMinimumHeight(form.sizeHint().height())
            holder.updateGeometry()
        for holder in self._weekday_holders:
            grid = holder.layout()
            grid.invalidate()
            holder.setMinimumHeight(grid.sizeHint().height())
            holder.updateGeometry()
        for holder in self._action_forms:
            form = holder.layout()
            form.invalidate()
            holder.setMinimumHeight(form.sizeHint().height())
            holder.updateGeometry()
        self.fields.layout().invalidate()
        self.fields.setMinimumHeight(self.fields.layout().minimumSize().height())
        self.fields.updateGeometry()
        self._root.invalidate()
        height = self._root.minimumSize().height()
        for index in range(self._root.count()):
            label = self._root.itemAt(index).widget()
            if isinstance(label, QLabel) and label.wordWrap() and not label.isHidden():
                height += max(0, label.heightForWidth(max(1, self.width())) - label.minimumSizeHint().height())
        self.setMinimumHeight(height)
        self.updateGeometry()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange,
                            QEvent.StyleChange, QEvent.PaletteChange,
                            QEvent.ApplicationPaletteChange) and hasattr(self, '_geometry_pending'):
            self._schedule_geometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_geometry_width') and self.width() != self._geometry_width:
            self._geometry_width = self.width()
            self._schedule_geometry()

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule_geometry()

    def eventFilter(self, watched, event):
        if watched is self.fields and event.type() == QEvent.LayoutRequest:
            hint = self.fields.layout().minimumSize()
            if hint != self._fields_hint:
                self._fields_hint = hint
                self._schedule_geometry()
        return super().eventFilter(watched, event)
