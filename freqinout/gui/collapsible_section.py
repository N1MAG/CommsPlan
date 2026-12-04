"""Arrow-headed, keyboard-operable disclosure using the application widget theme."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QGroupBox, QToolButton, QVBoxLayout, QSizePolicy


def compact_disclosure_spacing(widget):
    """A compact gap that scales with the active application font."""
    return max(4, widget.fontMetrics().height() // 4)


class CollapsibleSection(QGroupBox):
    toggled = Signal(bool)

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._base_title = title
        self._header = QToolButton(self)
        self._header.setCheckable(True)
        self._header.setAutoRaise(True)
        self._header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._header.setArrowType(Qt.RightArrow)
        self._header.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._header.setAccessibleName(title)
        self._header.setText(title)
        self._header.toggled.connect(self._changed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._header)

    def _changed(self, expanded):
        self._header.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.toggled.emit(expanded)

    def setChecked(self, value):
        self._header.setChecked(value)

    def isChecked(self):
        return self._header.isChecked()

    def setSummary(self, count, edited):
        text = f'{self._base_title} · {count} active' + (' · edited' if edited else '')
        self._header.setText(text)
        self._header.setAccessibleName(text)
