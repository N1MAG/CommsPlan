"""In-memory controls for Inbox reported-condition and content filters."""
from __future__ import annotations

import unicodedata

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QLabel, QLineEdit, QPushButton, QSizePolicy,
    QVBoxLayout, QWidget, QTextEdit, QFrame,
)

from freqinout.gui.identity_collection import _IdentityChip
from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font, label_style, status_chip_style


_CONDITIONS = (('red', 'Red'), ('yellow', 'Yellow'), ('green', 'Green'), ('unknown', 'Not reported'))


def _display_keyword(value):
    return ' '.join(str(value).split())


def _keyword_key(value):
    return unicodedata.normalize('NFKC', _display_keyword(value)).casefold()


class _LongKeywordText(QTextEdit):
    """Native selectable text with character wrapping for long tokens."""

    def __init__(self, text, parent):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.setPlainText(text)
        self.setAccessibleName(text)
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)

    def minimumSizeHint(self):
        return QSize(0, self.fontMetrics().height())

    def sizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance(self.toPlainText()) + 2, self.fontMetrics().height())

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        doc = self.document().clone()
        doc.setTextWidth(max(1, width))
        return int(doc.size().height() + 0.999)


class _KeywordChip(_IdentityChip):
    """Identity chip with exact bold text and styled frame measurements."""

    def __init__(self, title, parent):
        super().__init__(title, '', parent, removable=True)
        self.layout().setSpacing(6)
        self._labels[0].setAttribute(Qt.WA_LayoutUsesWidgetRect)
        original = self._labels[0]
        # Native labels keep ordinary chips compact and selectable. Only an
        # unusually long unbroken word needs a character-wrapping document.
        if any(len(word) > 30 for word in title.split()):
            label = _LongKeywordText(title, self)
            self.layout().itemAt(0).layout().replaceWidget(original, label)
            original.deleteLater()
            self._labels = [label]
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect, True)

    def _chrome_width(self):
        frame = self.contentsMargins()
        margins = self.layout().contentsMargins()
        return (frame.left() + frame.right() + margins.left() + margins.right()
                + max(0, self.layout().spacing()) + self.remove_button.sizeHint().width())

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        frame = self.contentsMargins()
        margins = self.layout().contentsMargins()
        text_width = max(1, width - self._chrome_width())
        content = max(self._labels[0].heightForWidth(text_width), self.remove_button.sizeHint().height())
        return content + frame.top() + frame.bottom() + margins.top() + margins.bottom()

    def sizeHint(self):
        self.ensurePolished()
        label = self._labels[0]
        label.ensurePolished()
        self.remove_button.ensurePolished()
        text = label.toPlainText() if isinstance(label, QTextEdit) else label.text()
        natural = label.fontMetrics().horizontalAdvance(text) + 2 + self._chrome_width()
        limit = label.fontMetrics().averageCharWidth() * 36 + self._chrome_width()
        width = min(natural, limit)
        return QSize(width, self.heightForWidth(width))


class _ChipHost(QWidget):
    """Natural inline width with height-for-width wrapping when constrained."""

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self.layout().heightForWidth(width)

    def sizeHint(self):
        flow = self.layout()
        sizes = [flow.itemAt(i).sizeHint() for i in range(flow.count())]
        if not sizes:
            return QSize(0, 0)
        width = sum(size.width() for size in sizes) + max(0, len(sizes) - 1) * max(0, flow.spacing())
        return QSize(width, flow.heightForWidth(width))

    def minimumSizeHint(self):
        return QSize(0, 0)


class _ConditionHost(_ChipHost):
    def minimumSizeHint(self):
        return self.layout().minimumSize() if self.layout() is not None else QSize(0, 0)


class InboxContentFilters(QWidget):
    """Pure presentation state; consumers decide when and how to query."""

    filterChanged = Signal()
    draftChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        policy = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self._keywords = []
        self._chips = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.condition_host = _ConditionHost(self)
        self.condition_flow = WrappingControlLayout(self.condition_host, alignment=Qt.AlignLeft)
        self.condition_label = QLabel('Condition')
        self.condition_host.setToolTip('One status per report: Red overrides Yellow, then Green. Declared Priority/Emergency FLMSG, FLAMP and VarAC reports also match Red. Read status is separate.')
        self.condition_flow.addWidget(self.condition_label)
        self.all_conditions = QCheckBox('All')
        # Our flow places full control rectangles. Cocoa's default layout-item
        # margins otherwise extend checkboxes over neighbours and below the row.
        self.all_conditions.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.all_conditions.setAccessibleName('All reported conditions')
        self.condition_flow.addWidget(self.all_conditions)
        self.condition_boxes = {}
        for value, label in _CONDITIONS:
            box = QCheckBox(label)
            box.setAttribute(Qt.WA_LayoutUsesWidgetRect)
            box.setAccessibleName('Reported condition: ' + label)
            box.toggled.connect(lambda checked, v=value: self._condition_toggled(v, checked))
            self.condition_boxes[value] = box
            self.condition_flow.addWidget(box)
        self.all_conditions.toggled.connect(self._all_toggled)
        self.all_conditions.setChecked(True)
        layout.addWidget(self.condition_host)

        self.keyword_label = QLabel('Keywords')
        self.entry_host = QWidget()
        self.entry_flow = WrappingControlLayout(self.entry_host, alignment=Qt.AlignLeft, constrain_width=True)
        self.entry_flow.addWidget(self.keyword_label)
        self.keyword_input = QLineEdit()
        self.keyword_input.setPlaceholderText('Word or phrase')
        self.keyword_input.setAccessibleName('Keyword or phrase')
        self.keyword_input.setMinimumWidth(self.fontMetrics().averageCharWidth() * 18)
        self.keyword_input.returnPressed.connect(self._add_keyword)
        self.keyword_input.textChanged.connect(self._draft_changed)
        self.entry_flow.addWidget(self.keyword_input)
        self.add_button = QPushButton('Add')
        self.add_button.setAccessibleName('Add keyword')
        self.add_button.clicked.connect(self._add_keyword)
        self.entry_flow.addWidget(self.add_button)
        self.mode_combo = QComboBox()
        self.mode_combo.setAccessibleName('Keyword matching mode')
        self.mode_combo.addItem('Any keyword', 'any')
        self.mode_combo.addItem('All keywords', 'all')
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)
        self.entry_flow.addWidget(self.mode_combo)
        self.chip_host = _ChipHost()
        chip_policy = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        chip_policy.setHeightForWidth(True)
        self.chip_host.setSizePolicy(chip_policy)
        self.chip_flow = WrappingControlLayout(self.chip_host, alignment=Qt.AlignLeft, constrain_width=True)
        self.entry_flow.addWidget(self.chip_host)
        self.clear_button = QPushButton('Clear keywords')
        self.clear_button.clicked.connect(self.clear_keywords)
        self.entry_flow.addWidget(self.clear_button)
        layout.addWidget(self.entry_host)
        self.help_label = QLabel()
        self.help_label.setWordWrap(True)
        self.help_label.hide()
        layout.addWidget(self.help_label)
        self.pending_label = QLabel()
        self.pending_label.setWordWrap(True)
        layout.addWidget(self.pending_label)
        self._sync()
        self.apply_theme()

    def conditions(self):
        return tuple(value for value, _ in _CONDITIONS if self.condition_boxes[value].isChecked())

    def keywords(self):
        return tuple(self._keywords)

    def keyword_mode(self):
        return self.mode_combo.currentData()

    def pending_text(self):
        return self.keyword_input.text()

    def set_filters(self, conditions=(), keywords=(), mode='any', pending=''):
        # Cached preferences can be corrupt or from an older version. Treat
        # scalars and mappings as absent instead of iterating their contents.
        selected = {item for item in conditions if isinstance(item, str)} if isinstance(conditions, (list, tuple, set, frozenset)) else set()
        restored_keywords = keywords if isinstance(keywords, (list, tuple)) else ()
        blockers = [QSignalBlocker(self.all_conditions), QSignalBlocker(self.keyword_input), QSignalBlocker(self.mode_combo)]
        blockers.extend(QSignalBlocker(box) for box in self.condition_boxes.values())
        for value, box in self.condition_boxes.items():
            box.setChecked(value in selected)
        self.all_conditions.setChecked(not self.conditions())
        self._keywords = []
        seen = set()
        for value in restored_keywords:
            if not isinstance(value, str):
                continue
            display = _display_keyword(value)
            key = _keyword_key(display)
            if key and key not in seen:
                seen.add(key)
                self._keywords.append(display)
        index = self.mode_combo.findData(mode if isinstance(mode, str) else 'any')
        self.mode_combo.setCurrentIndex(index if index >= 0 else 0)
        self.keyword_input.setText(pending if isinstance(pending, str) else '')
        self._render_chips()
        self._sync()
        del blockers

    def _all_toggled(self, checked):
        if not checked:
            if not self.conditions():
                with QSignalBlocker(self.all_conditions):
                    self.all_conditions.setChecked(True)
            return
        if self.conditions():
            for box in self.condition_boxes.values():
                with QSignalBlocker(box):
                    box.setChecked(False)
            self.filterChanged.emit()

    def _condition_toggled(self, _value, _checked):
        with QSignalBlocker(self.all_conditions):
            self.all_conditions.setChecked(not self.conditions())
        self.filterChanged.emit()

    def _add_keyword(self):
        display = _display_keyword(self.pending_text())
        key = _keyword_key(display)
        if not key or key in {_keyword_key(item) for item in self._keywords}:
            return
        self._keywords.append(display)
        self.keyword_input.clear()
        self._render_chips()
        self._sync()
        self.filterChanged.emit()

    def _remove_keyword(self, keyword):
        if keyword in self._keywords:
            self._keywords.remove(keyword)
            self._render_chips()
            self._sync()
            self.filterChanged.emit()

    def clear_keywords(self):
        if self._keywords:
            self._keywords.clear()
            self._render_chips()
            self._sync()
            self.filterChanged.emit()

    def _mode_changed(self):
        self._sync()
        self.filterChanged.emit()

    def _draft_changed(self):
        self._sync()
        self.draftChanged.emit()

    def _sync(self):
        self.help_label.setText('Match any keyword or phrase in a message.' if self.keyword_mode() == 'any'
                                else 'Match every keyword or phrase in the same message.')
        self.mode_combo.setToolTip(self.help_label.text())
        self.keyword_input.setToolTip('Enter a word or phrase and press Enter or Add to apply it.')
        pending = bool(self.pending_text().strip())
        self.pending_label.setText('Pending entry — press Enter or Add keyword to apply.' if pending else '')
        self.pending_label.setVisible(pending)
        self.add_button.setEnabled(bool(_keyword_key(self.pending_text()))
                                   and _keyword_key(self.pending_text()) not in {_keyword_key(k) for k in self._keywords})
        self.clear_button.setEnabled(bool(self._keywords))
        self.chip_host.setVisible(bool(self._keywords))

    def _render_chips(self):
        while self.chip_flow.count():
            widget = self.chip_flow.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self._chips = []
        for keyword in self._keywords:
            chip = _KeywordChip(keyword, self.chip_host)
            chip.remove_button.clicked.connect(lambda _checked=False, k=keyword: self._remove_keyword(k))
            self.chip_flow.addWidget(chip)
            self._chips.append(chip)
        self.chip_host.updateGeometry()
        self.entry_flow.invalidate()
        self.apply_theme()

    def apply_theme(self):
        theme = active_app_theme()
        for label in (self.condition_label, self.keyword_label):
            label.setStyleSheet(label_style('text', theme, weight=600))
        for label in (self.help_label, self.pending_label):
            label.setStyleSheet(label_style('text_muted', theme))
        self.add_button.setStyleSheet(button_style('primary', theme))
        self.clear_button.setStyleSheet(button_style('secondary', theme))
        for widget in (self.keyword_input, self.add_button, self.mode_combo, self.clear_button, self.all_conditions, *self.condition_boxes.values()):
            widget.setMinimumHeight(control_height_for_font(widget))
        for chip in self._chips:
            chip.setStyleSheet(status_chip_style(theme, chip.fontMetrics()))
            for label in chip._labels:
                if isinstance(label, QTextEdit):
                    label.setStyleSheet('QTextEdit { background: transparent; border: 0; padding: 0; color: ' + theme['text'] + '; font-weight: 600; }')
                else:
                    label.setStyleSheet(label_style('text', theme, weight=600))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.FontChange, QEvent.StyleChange) and hasattr(self, 'pending_label'):
            self.apply_theme()
