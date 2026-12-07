"""Qt views for the offline reference tools. The owning tab performs timezone work."""
from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QDate, QEvent, QSignalBlocker, QTime, QTimer, Qt, Signal
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QButtonGroup, QComboBox, QCompleter, QDateEdit,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QLineEdit, QPushButton, QRadioButton,
    QScrollArea, QSizePolicy, QTimeEdit, QVBoxLayout, QWidget,
)

from freqinout.core.operator_reference_tools import (
    AmbiguousWallTime, MAX_SPELLING_CHARACTERS, PHONETIC_ALPHABET, RADIO_DIGITS, TimeConversion,
    find_phonetics, find_numeric_pronunciations, phonetic_spelling, time_season_text, utc_offset_text,
)
from freqinout.gui.responsive_geometry import NaturalWrapLabel, WrappingControlLayout, soft_wrap_display_text
from freqinout.gui.theme import (
    active_app_theme, button_height_for_font, button_style, control_height_for_font, label_style, reference_readout_font,
)


class _ReferencePage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._labels = {}
        self._buttons = {}
        self._fields = []
        self._flows = []
        self._field_layouts = []
        self._page_layout = QVBoxLayout(self)
        self._page_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setAccessibleName("Reference tool content")
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._page_layout.addWidget(self.scroll_area)
        body = QWidget(self.scroll_area)
        self._body_layout = QVBoxLayout(body)
        self.content = QWidget(body)
        self._body_layout.addWidget(self.content)
        self._body_layout.addStretch(1)
        self.scroll_area.setWidget(body)
        self.scroll_area.viewport().installEventFilter(self)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit)

    def _em(self) -> int:
        return max(1, self.fontMetrics().horizontalAdvance("M"))

    def _label(self, text="", *, role="text", weight=400, wrap=True):
        label = NaturalWrapLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(wrap)
        self._set_role(label, role, weight)
        return label

    def _set_role(self, label, role, weight):
        self._labels[label] = (role, weight)
        style = label_style(role, active_app_theme(), weight=weight)
        if label.styleSheet() != style:
            label.setStyleSheet(style)

    def _button(self, text, role="secondary"):
        button = QPushButton(text)
        button.setAutoDefault(False)
        self._buttons[button] = role
        return button

    def _field(self, caption, widget):
        holder = QWidget(self.content)
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        self._field_layouts.append(layout)
        label = self._label(caption, weight=650, wrap=False)
        label.setBuddy(widget)
        widget.setAccessibleName(caption)
        self._fields.append(widget)
        layout.addWidget(label)
        layout.addWidget(widget)
        return holder

    def _flow(self, *widgets):
        holder = QWidget(self.content)
        layout = WrappingControlLayout(holder, alignment=Qt.AlignLeft, constrain_width=True)
        self._flows.append(layout)
        for widget in widgets:
            layout.addWidget(widget)
        return holder

    def apply_theme(self, theme=None):
        theme = theme or active_app_theme()
        if hasattr(self, "result_time"):
            font = reference_readout_font(self.result_time)
            if self.result_time.font() != font:
                self.result_time.setFont(font)
        for label, (role, weight) in self._labels.items():
            label.setMinimumHeight(label.fontMetrics().height())
            style = label_style(role, theme, weight=weight)
            if label.styleSheet() != style:
                label.setStyleSheet(style)
        for button, role in self._buttons.items():
            style = button_style(role, theme)
            if button.styleSheet() != style:
                button.setStyleSheet(style)
            button.setMinimumHeight(button_height_for_font(button))
        for widget in self._fields:
            if isinstance(widget, QRadioButton):
                height = control_height_for_font(widget, vertical_padding=2, floor=1)
            else:
                height = control_height_for_font(widget)
            widget.setMinimumHeight(height)
        self._request_fit()

    def _fit(self):
        em = self._em()
        self._body_layout.setContentsMargins(em // 2, em, em // 2, em)
        self.content.setMaximumWidth(em * 120)
        for layout in self._field_layouts:
            layout.setSpacing(max(2, em // 2))
        for layout in self._flows:
            layout.setSpacing(max(2, em // 2))
        # Use the scroll area's outer width to avoid flipping modes as its
        # vertical scrollbar appears or disappears near the breakpoint.
        self._fit_content(min(self.scroll_area.width() - 3 * em, self.content.maximumWidth()), em)

    def _request_fit(self):
        if not self._fit_timer.isActive():
            self._fit_timer.start(0)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.Resize and hasattr(self, "_fit_timer")
                and watched is self.scroll_area.viewport()):
            self._request_fit()
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, "_fit_timer") and event.type() in (
            QEvent.Type.FontChange, QEvent.Type.ApplicationFontChange, QEvent.Type.ApplicationPaletteChange,
        ):
            self.apply_theme()


class TimeConverterView(_ReferencePage):
    """Collect wall-time input and present worker results without resolving zones."""

    convert_requested = Signal()
    swap_requested = Signal()
    now_requested = Signal()
    inputs_changed = Signal()

    _MAX_ZONE_NAMES = 1024

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ready = False
        self._busy = False
        self._availability_message = "Loading timezones…"
        self._result = None
        self._result_current = False
        self._error = False
        self._fold = None
        self._need_fold = False
        self._pane_columns = 0
        self._field_columns = 0
        self._build()
        self.apply_theme()
        self._sync_state()

    def _zone_combo(self):
        combo = QComboBox(self.content)
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(12)
        combo.lineEdit().setMaxLength(128)
        combo.lineEdit().setPlaceholderText("Search timezones")
        combo.setToolTip("Use UTC or a full region and city timezone name.")
        completer = combo.completer()
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        return combo

    def _build(self):
        self.date_edit = QDateEdit(QDate(2000, 1, 1), self.content)
        self.date_edit.setDisplayFormat("yyyy-MM-dd")
        self.date_edit.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        self.date_edit.setCalendarPopup(True)
        self.time_edit = QTimeEdit(QTime(0, 0), self.content)
        self.time_edit.setDisplayFormat("HH:mm")
        self.time_edit.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.from_combo = self._zone_combo()
        self.to_combo = self._zone_combo()
        self._inputs = (self.date_edit, self.time_edit, self.from_combo, self.to_combo)

        self._form = QWidget(self.content)
        self._form_layout = QVBoxLayout(self._form)
        self._form_layout.setContentsMargins(0, 0, 0, 0)
        self._form_layout.addWidget(self._label("Source time", weight=700))
        self._field_grid = QGridLayout()
        self._field_holders = tuple(
            self._field(name, widget) for name, widget in zip(
                ("Date", "Time (24-hour)", "From timezone", "To timezone"), self._inputs, strict=True,
            )
        )
        self._form_layout.addLayout(self._field_grid)
        self.availability_label = self._label(role="muted")
        self._form_layout.addWidget(self.availability_label)
        self.error_label = self._label(role="warning", weight=700)
        self._form_layout.addWidget(self.error_label)
        self._occurrences = QButtonGroup(self)
        first = QRadioButton(self._form)
        second = QRadioButton(self._form)
        self.fold_buttons = (first, second)
        for index, button in enumerate(self.fold_buttons):
            self._fields.append(button)
            self._occurrences.addButton(button, index)
            button.toggled.connect(lambda checked, place=index: self._choose_fold(place, checked))
            self._form_layout.addWidget(button)
        self.convert_btn = self._button("Convert", "primary")
        self.swap_btn = self._button("Swap zones")
        self.now_btn = self._button("Use current time", "muted")
        self._form_layout.addWidget(self._flow(self.convert_btn, self.swap_btn, self.now_btn))

        self._result_box = QGroupBox("Converted time", self.content)
        self._result_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._result_layout = QVBoxLayout(self._result_box)
        self.day_change_label = self._label(role="info", weight=700)
        self.result_date = self._label(weight=700)
        self.result_time = self._label(weight=700)
        self.result_time.setFont(reference_readout_font(self.result_time))
        self.result_details = self._label()
        self.result_status = self._label(role="muted")
        self._result_labels = (self.day_change_label, self.result_date, self.result_time, self.result_details)
        for label in (*self._result_labels, self.result_status):
            self._result_layout.addWidget(label)
        self.copy_btn = self._button("Copy result")
        self._result_layout.addWidget(self.copy_btn, 0, Qt.AlignmentFlag.AlignLeft)

        self._pane_grid = QGridLayout(self.content)
        self._pane_grid.setContentsMargins(0, 0, 0, 0)
        self._fit_content(0, self._em())
        self.date_edit.dateChanged.connect(self._on_fields_changed)
        self.time_edit.timeChanged.connect(self._on_fields_changed)
        self.date_edit.lineEdit().textEdited.connect(self._on_fields_changed)
        self.time_edit.lineEdit().textEdited.connect(self._on_fields_changed)
        self.from_combo.currentTextChanged.connect(self._on_fields_changed)
        self.to_combo.currentTextChanged.connect(self._on_fields_changed)
        self.convert_btn.clicked.connect(self.convert_requested)
        self.swap_btn.clicked.connect(self.swap_requested)
        self.now_btn.clicked.connect(self.now_requested)
        self.copy_btn.clicked.connect(self._copy_result)

    def _fit_content(self, width, em):
        self._form_layout.setSpacing(em)
        self._field_grid.setSpacing(em)
        self._result_layout.setContentsMargins(em, em, em, em)
        self._result_layout.setSpacing(max(2, em // 2))
        self._pane_grid.setHorizontalSpacing(2 * em)
        self._pane_grid.setVerticalSpacing(em)
        wide = width >= 93 * em
        pane_columns = 2 if wide else 1
        field_columns = 2 if width >= 44 * em else 1
        if pane_columns != self._pane_columns:
            self._pane_columns = pane_columns
            self._pane_grid.removeWidget(self._form)
            self._pane_grid.removeWidget(self._result_box)
            self._pane_grid.addWidget(self._form, 0, 0, Qt.AlignmentFlag.AlignTop)
            self._pane_grid.addWidget(self._result_box, 0 if wide else 1, 1 if wide else 0, Qt.AlignmentFlag.AlignTop)
            self._pane_grid.setColumnStretch(0, 5)
            self._pane_grid.setColumnStretch(1, 4 if wide else 0)
        if field_columns != self._field_columns:
            self._field_columns = field_columns
            for index, field in enumerate(self._field_holders):
                self._field_grid.removeWidget(field)
                self._field_grid.addWidget(field, index // field_columns, index % field_columns)
            self._field_grid.setColumnStretch(0, 1)
            self._field_grid.setColumnStretch(1, int(field_columns == 2))

    def set_catalog(self, names, local_zone: str, now_utc: datetime) -> None:
        """Initialize from an already-loaded set of timezone names and UTC time."""
        seen = {"UTC"}
        zone_names = ["UTC"]
        for name in names:
            if len(zone_names) == self._MAX_ZONE_NAMES:
                break
            if isinstance(name, str) and "/" in name and name not in seen:
                seen.add(name)
                zone_names.append(name)
        for combo in (self.from_combo, self.to_combo):
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItems(zone_names)
        has_local = local_zone in seen
        self.set_inputs(now_utc.replace(tzinfo=None, second=0, microsecond=0), "UTC", local_zone if has_local else "UTC")
        message = "" if has_local else "Local timezone unavailable. Choose a destination timezone."
        self.set_ready(True, message)

    def set_ready(self, ready=True, message="") -> None:
        self._ready = bool(ready)
        self._availability_message = message
        self._sync_state()

    def input_values(self) -> tuple[datetime, str, str, int | None]:
        date = self.date_edit.date()
        time = self.time_edit.time()
        wall = datetime(date.year(), date.month(), date.day(), time.hour(), time.minute(), time.second(), time.msec() * 1000)
        return wall, self.from_combo.currentText().strip(), self.to_combo.currentText().strip(), self._fold

    def set_inputs(self, wall: datetime, from_zone: str, to_zone: str, fold: int | None = None) -> None:
        with (QSignalBlocker(self.date_edit), QSignalBlocker(self.time_edit),
              QSignalBlocker(self.from_combo), QSignalBlocker(self.to_combo)):
            self.date_edit.setDate(QDate(wall.year, wall.month, wall.day))
            self.time_edit.setDisplayFormat("HH:mm:ss" if wall.second else "HH:mm")
            self.time_edit.setTime(QTime(wall.hour, wall.minute, wall.second, wall.microsecond // 1000))
            self.from_combo.setCurrentText(from_zone)
            self.to_combo.setCurrentText(to_zone)
        self._reset_occurrence()
        self._fold = fold
        self._clear_error()
        self.mark_stale()

    def _reset_occurrence(self):
        self._fold = None
        self._need_fold = False
        self._occurrences.setExclusive(False)
        for button in self.fold_buttons:
            with QSignalBlocker(button):
                button.setChecked(False)
        self._occurrences.setExclusive(True)

    def _clear_error(self):
        self._error = False
        self.error_label.clear()

    def _on_fields_changed(self, *_):
        self._reset_occurrence()
        self._clear_error()
        self._availability_message = "" if self._ready else self._availability_message
        self.mark_stale()
        self.inputs_changed.emit()

    def _choose_fold(self, index, checked):
        if checked:
            self._fold = index
            self.mark_stale()
            self.inputs_changed.emit()

    def mark_stale(self) -> None:
        self._result_current = False
        self._busy = False
        self._sync_state()

    def set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._sync_state()

    def show_result(self, result: TimeConversion) -> None:
        self._busy = False
        self._clear_error()
        self._need_fold = False
        self._result = result
        self._result_current = True
        difference = result.day_difference
        day_change = ("Previous day" if difference == -1 else "Next day" if difference == 1 else
                      f"{abs(difference)} days {'earlier' if difference < 0 else 'later'}" if difference else "Same day")
        self.day_change_label.setText(day_change)
        self.result_date.setText(self._format_date(result.target))
        self.result_time.setText(self._format_time(result.target))
        details = self._result_context(result)
        self.result_details.setText(soft_wrap_display_text(details))
        self.result_details.setAccessibleName(details)
        self._sync_state()

    def show_error(self, error: Exception) -> None:
        self._busy = False
        self._result_current = False
        self._error = True
        self._reset_occurrence()
        self.error_label.setText(soft_wrap_display_text(str(error) or "Could not convert the entered time."))
        if isinstance(error, AmbiguousWallTime):
            self._need_fold = True
            for button, name, value in zip(self.fold_buttons, ("Earlier", "Later"), error.choices, strict=True):
                button.setText(f"{name} · {time_season_text(value)} · {utc_offset_text(value)}")
        self._sync_state()

    def _sync_state(self):
        for widget in self._inputs:
            widget.setEnabled(self._ready)
        self.availability_label.setText(soft_wrap_display_text(self._availability_message))
        self.availability_label.setVisible(bool(self._availability_message))
        self.error_label.setVisible(self._error)
        for button in self.fold_buttons:
            button.setVisible(self._need_fold)
        self.convert_btn.setEnabled(self._ready and not self._busy and (not self._need_fold or self._fold is not None))
        self.swap_btn.setEnabled(self._ready)
        self.now_btn.setEnabled(self._ready)
        for label in self._result_labels:
            label.setVisible(self._result is not None)
        self.copy_btn.setVisible(self._result is not None)
        self.copy_btn.setEnabled(self._result_current and not self._busy)
        if self._busy:
            message = "Converting…"
        elif self._result_current:
            message = "The selected date determines the timezone offset."
        elif self._need_fold:
            message = "Choose an occurrence, then Convert." if self._result is None else "Previous result. Choose an occurrence, then Convert."
        elif self._result is not None:
            message = "Previous result. Convert to update it."
        elif not self._ready:
            message = "Timezone choices are unavailable." if self._error else "Waiting for timezone choices."
        elif self._error:
            message = "Correct the source fields and convert."
        else:
            message = "Choose a date, time and timezones, then Convert."
        self.result_status.setText(message)

    @staticmethod
    def _format_date(value):
        return f"{value:%A}, {value.day} {value:%B} {value.year}"

    @staticmethod
    def _format_time(value):
        return value.strftime("%H:%M:%S" if value.second else "%H:%M")

    @staticmethod
    def _result_context(result):
        return f"{result.to_zone} · {utc_offset_text(result.target)} · {time_season_text(result.target)}"

    def _copy_result(self):
        if self._result_current and not self._busy:
            value = self._result.target
            QApplication.clipboard().setText(
                f"{self._format_date(value)} · {self._format_time(value)} · {self._result_context(self._result)}"
            )
            self.result_status.setText("Copied converted time.")


class _SpellingLength(QValidator):
    def validate(self, value, position):
        status = self.State.Acceptable if len(value) <= MAX_SPELLING_CHARACTERS else self.State.Invalid
        return status, value, position


class PhoneticAlphabetView(_ReferencePage):
    """Spell bounded text and look up the complete international alphabet."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._spelling = ""
        self._groups = []
        self._entry_labels = {}
        self._alphabet_columns = 0
        self._numeric_columns = 0
        self._numeric_groups = []
        self._numeric_labels = {}
        self._build()
        self.apply_theme()
        self._update_spelling("")

    def _build(self):
        self._layout = QVBoxLayout(self.content)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.addWidget(self._label("Spell text", weight=700))
        self.text_input = QLineEdit(self.content)
        self.text_input.setAccessibleName("Text to spell")
        self.text_input.setPlaceholderText("Enter a callsign or text")
        # Qt counts UTF-16 units. The validator and spelling core count code
        # points, so astral characters retain the same 256-character limit.
        self.text_input.setMaxLength(2 * MAX_SPELLING_CHARACTERS)
        self.text_input.setValidator(_SpellingLength(self.text_input))
        self._fields.append(self.text_input)
        self._layout.addWidget(self.text_input)
        self.spelling_output = self._label(role="muted")
        self.spelling_output.setAccessibleName("Spelled text")
        self.spelling_output.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.spelling_output.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.spelling_output.installEventFilter(self)
        self.copy_btn = self._button("Copy spelling")
        self._spelling_row = QWidget(self.content)
        self._spelling_layout = QHBoxLayout(self._spelling_row)
        self._spelling_layout.setContentsMargins(0, 0, 0, 0)
        self._spelling_layout.addWidget(self.spelling_output, 1)
        self._spelling_layout.addWidget(self.copy_btn, 0, Qt.AlignmentFlag.AlignTop)
        self._layout.addWidget(self._spelling_row)
        self._layout.addWidget(self._label("Digits are read individually. A slash marks a space. Typed punctuation is kept or named.", role="muted"))
        divider = QFrame(self.content)
        divider.setFrameShape(QFrame.HLine)
        self._layout.addWidget(divider)
        self.lookup = QLineEdit(self.content)
        self.lookup.setAccessibleName("Find a letter, digit or word")
        self.lookup.setPlaceholderText("Find a letter, digit or word")
        self.lookup.setMaxLength(32)
        self.lookup.setToolTip("The standard spellings are Alfa and Juliett. Alpha and Juliet also work in search.")
        self._fields.append(self.lookup)
        self._reference_heading = QWidget(self.content)
        self._reference_layout = QGridLayout(self._reference_heading)
        self._reference_layout.setContentsMargins(0, 0, 0, 0)
        self._alphabet_heading = self._label("A–Z reference", weight=700)
        self._layout.addWidget(self._reference_heading)
        self.lookup_status = self._label(role="muted")
        self._layout.addWidget(self.lookup_status)
        self.lookup_status.hide()
        self._alphabet_grid = QGridLayout()
        self._layout.addLayout(self._alphabet_grid)
        for start in (0, 9, 18):
            self._groups.append(self._make_group(PHONETIC_ALPHABET[start:start + 9]))
        self._layout.addWidget(self._label("0–9 pronunciation", weight=700))
        self._layout.addWidget(self._label(
            "Radio pronunciation aids for clarity. The spelling tool uses ordinary number words.", role="muted"))
        self._numeric_grid = QGridLayout()
        self._layout.addLayout(self._numeric_grid)
        for start in (0, 5):
            self._numeric_groups.append(self._make_group(RADIO_DIGITS[start:start + 5], numeric=True))
        self._fit_content(0, self._em())
        self.text_input.textChanged.connect(self._update_spelling)
        self.lookup.textChanged.connect(self._update_lookup)
        self.copy_btn.clicked.connect(self._copy_spelling)

    def _make_group(self, entries, *, numeric=False):
        group = QWidget(self.content)
        grid = QGridLayout(group)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setColumnStretch(2, 1)
        for column, heading in enumerate(("Digit" if numeric else "Letter", "Word", "Say it")):
            grid.addWidget(self._label(heading, role="muted", weight=700, wrap=False), 0, column)
        for row, entry in enumerate(entries, 1):
            letter = self._label(entry.letter, role="info", weight=700, wrap=False)
            word = self._label(entry.word, weight=650, wrap=False)
            say = self._label(entry.pronunciation, role="muted", wrap=False)
            labels = self._numeric_labels if numeric else self._entry_labels
            labels[entry.letter] = (letter, word, say)
            for column, label in enumerate((letter, word, say)):
                grid.addWidget(label, row, column)
        return group

    def _fit_content(self, width, em):
        self._layout.setSpacing(em)
        self._spelling_layout.setSpacing(em)
        self._spelling_row.setMaximumWidth(em * 70)
        self.text_input.setMaximumWidth(em * 54)
        self.lookup.setMinimumWidth(self.lookup.fontMetrics().horizontalAdvance(self.lookup.placeholderText()) + 2 * em)
        self.lookup.setMaximumWidth(em * 33)
        self._reference_layout.setSpacing(em)
        for group in (*self._groups, *self._numeric_groups):
            group.layout().setHorizontalSpacing(em)
            group.layout().setVerticalSpacing(max(2, em // 3))
        widest = max(group.minimumSizeHint().width() for group in self._groups)
        gap = 2 * em
        columns = next((count for count in (3, 2) if width >= count * widest + (count - 1) * gap), 1)
        self._alphabet_grid.setHorizontalSpacing(gap)
        self._alphabet_grid.setVerticalSpacing(em)
        numeric_width = max(group.minimumSizeHint().width() for group in self._numeric_groups)
        numeric_columns = 2 if width >= 2 * numeric_width + gap else 1
        self._numeric_grid.setHorizontalSpacing(gap)
        self._numeric_grid.setVerticalSpacing(em)
        if numeric_columns != self._numeric_columns:
            self._numeric_columns = numeric_columns
            for index, group in enumerate(self._numeric_groups):
                self._numeric_grid.removeWidget(group)
                self._numeric_grid.addWidget(group, index // numeric_columns, index % numeric_columns, Qt.AlignTop)
            self._numeric_grid.setColumnStretch(0, 1)
            self._numeric_grid.setColumnStretch(1, int(numeric_columns == 2))
        if columns == self._alphabet_columns:
            return
        self._alphabet_columns = columns
        self._reference_layout.removeWidget(self._alphabet_heading)
        self._reference_layout.removeWidget(self.lookup)
        self._reference_layout.addWidget(self._alphabet_heading, 0, 0)
        self._reference_layout.addWidget(self.lookup, 0 if columns > 1 else 1, 1 if columns > 1 else 0)
        self._reference_layout.setColumnStretch(0, 1)
        for index, group in enumerate(self._groups):
            self._alphabet_grid.removeWidget(group)
            self._alphabet_grid.addWidget(group, index // columns, index % columns, Qt.AlignmentFlag.AlignTop)
        for column in range(3):
            self._alphabet_grid.setColumnStretch(column, int(column < columns))

    def _fit(self):
        super()._fit()
        label = self.spelling_output
        if not label.isVisible() or label.width() <= 0:
            return
        # The outer layout can budget for fewer lines than the readout's
        # actual width alongside Copy. Clear the previous wrapped floor before
        # measuring, since QLabel's height-for-width includes its minimum.
        line_height = label.fontMetrics().height()
        label.setMinimumHeight(line_height)
        height = label.heightForWidth(label.width())
        if height > line_height:
            label.setMinimumHeight(height)

    def eventFilter(self, watched, event):
        if watched is getattr(self, "spelling_output", None):
            if event.type() == QEvent.Type.Show or (event.type() == QEvent.Type.Resize
                    and event.size().width() != event.oldSize().width()):
                self._request_fit()
        return super().eventFilter(watched, event)

    def _update_spelling(self, text):
        try:
            self._spelling = phonetic_spelling(text)
        except ValueError as error:
            self._spelling = ""
            self.spelling_output.setText(str(error))
            self._set_role(self.spelling_output, "warning", 700)
        else:
            self.spelling_output.setText(self._spelling or "Phonetic words appear as you type.")
            self._set_role(self.spelling_output, "text" if self._spelling else "muted", 700 if self._spelling else 400)
        self.copy_btn.setEnabled(bool(self._spelling))
        self._request_fit()

    def _update_lookup(self, query):
        query = query.strip()
        matches = find_phonetics(query) if query else ()
        numeric_matches = find_numeric_pronunciations(query) if query else ()
        matches = (*matches, *numeric_matches)
        matched = {entry.letter for entry in matches}
        for letter, (_, word, pronunciation) in {**self._entry_labels, **self._numeric_labels}.items():
            self._set_role(word, "info" if letter in matched else "text", 700 if letter in matched else 650)
            self._set_role(pronunciation, "info" if letter in matched else "muted", 400)
        if matches:
            self.lookup_status.setText(" · ".join(f"{entry.letter} {entry.word}" for entry in matches))
        else:
            self.lookup_status.setText("No letter, digit or word matches.")
        self.lookup_status.setVisible(bool(query))

    def _copy_spelling(self):
        if self._spelling:
            QApplication.clipboard().setText(self._spelling)
