"""Bounded identity chips with optional removal and a searchable review view."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, label_style, status_chip_style


class _IdentityChip(QFrame):
    def __init__(self, title, context, parent, *, removable=False):
        super().__init__(parent)
        self.setObjectName('statusChip')
        self._texts = (title, context)
        self._labels = []
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 3, 6, 3)
        labels = QVBoxLayout()
        labels.setSpacing(0)
        layout.addLayout(labels)
        for text in (title, context):
            if text:
                label = QLabel(text)
                label.setTextFormat(Qt.PlainText)
                label.setWordWrap(True)
                label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
                labels.addWidget(label)
                self._labels.append(label)
        self.remove_button = None
        if removable:
            self.remove_button = QToolButton()
            self.remove_button.setText('×')
            self.remove_button.setAccessibleName('Remove ' + title + (' — ' + context if context else ''))
            self.remove_button.setToolTip(self.remove_button.accessibleName())
            layout.addWidget(self.remove_button, 0, Qt.AlignTop)
        self.setAccessibleName(title + (' — ' + context if context else ''))
        self.setToolTip(self.accessibleName())

    def sizeHint(self):
        natural = super().sizeHint()
        margins = self.layout().contentsMargins()
        width = min(max(self.fontMetrics().horizontalAdvance(text) for text in self._texts)
                    + margins.left() + margins.right() + self.fontMetrics().height(),
                    self.fontMetrics().averageCharWidth() * 36)
        if self.remove_button is not None:
            width += self.remove_button.sizeHint().width() + max(0, self.layout().spacing())
        return QSize(width, max(natural.height(), self.layout().totalHeightForWidth(width)))

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())


class IdentityCollection(QWidget):
    """No I/O; removals emit intent and the preview stays bounded by roster size."""

    removed = Signal(str, str)

    def __init__(self, title, parent=None, *, preview_limit=18, empty_text='None', removable=False):
        super().__init__(parent)
        self.title, self.preview_limit, self.empty_text = title, preview_limit, empty_text
        self.removable = removable
        self._entries = ()
        self._chips = []
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        self.heading = QLabel()
        self.heading.setWordWrap(True)
        self.heading.setTextFormat(Qt.PlainText)
        header.addWidget(self.heading, 1)
        self.review_button = QToolButton()
        self.review_button.setText('Review all…')
        self.review_button.setAccessibleName('Review all ' + title.lower())
        self.review_button.clicked.connect(self._review_all)
        header.addWidget(self.review_button)
        layout.addLayout(header)
        self.chip_host = QWidget()
        self.chip_host.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.flow = WrappingControlLayout(self.chip_host, alignment=Qt.AlignLeft, constrain_width=True)
        layout.addWidget(self.chip_host)
        self.empty = QLabel(empty_text)
        self.empty.setWordWrap(True)
        self.empty.setTextFormat(Qt.PlainText)
        layout.addWidget(self.empty)
        self.set_entries(())

    def set_entries(self, entries):
        entries = tuple(dict.fromkeys((str(title), str(context)) for title, context in entries))
        if entries == self._entries and self.heading.text():
            return
        self._entries = entries
        while self.flow.count():
            item = self.flow.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self._chips = []
        for title, context in entries[:self.preview_limit]:
            chip = _IdentityChip(title, context, self.chip_host, removable=self.removable)
            if chip.remove_button is not None:
                chip.remove_button.clicked.connect(lambda _checked=False, t=title, c=context: self.removed.emit(t, c))
            self.flow.addWidget(chip)
            self._chips.append(chip)
        self.heading.setText(f'{self.title} · {len(entries)}')
        self.review_button.setVisible(len(entries) > self.preview_limit)
        self.review_button.setToolTip(f'Show, search and copy all {len(entries)} identities')
        self.empty.setVisible(not entries)
        self.chip_host.setVisible(bool(entries))
        self.apply_theme()

    def set_title(self, title):
        self.title = title
        self.heading.setText(f'{title} · {len(self._entries)}')
        self.review_button.setAccessibleName('Review all ' + title.lower())

    def apply_theme(self):
        theme = active_app_theme()
        self.heading.setStyleSheet(label_style('text', theme, weight=600))
        self.empty.setStyleSheet(label_style('text_muted', theme))
        for chip in self._chips:
            chip.setStyleSheet(status_chip_style(theme, chip.fontMetrics()))
            for index, label in enumerate(chip._labels):
                label.setStyleSheet(label_style('text' if index == 0 else 'text_muted', theme,
                                               weight=600 if index == 0 else 400))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.FontChange) and hasattr(self, '_chips'):
            self.apply_theme()

    def _review_all(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(self.title)
        layout = QVBoxLayout(dialog)
        query = QLineEdit()
        query.setPlaceholderText('Find in this list')
        query.setAccessibleName('Find in ' + self.title.lower())
        layout.addWidget(query)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setAccessibleName('Complete ' + self.title.lower())
        layout.addWidget(text)
        rows = tuple(title + (' — ' + context if context else '') for title, context in self._entries)
        def render(value=''):
            text.setPlainText('\n'.join(row for row in rows if value.casefold() in row.casefold()))
        query.textChanged.connect(render)
        render()
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        metrics = self.fontMetrics()
        available = self.screen().availableGeometry()
        dialog.resize(min(available.width(), metrics.averageCharWidth() * 65),
                      min(available.height(), metrics.lineSpacing() * 25))
        dialog.exec()
        dialog.deleteLater()
