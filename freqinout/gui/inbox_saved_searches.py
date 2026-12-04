"""In-memory Inbox saved-search controls; the host owns storage and queries."""
from __future__ import annotations

from collections.abc import Mapping
import unicodedata

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import QLabel, QLineEdit, QMenu, QPushButton, QVBoxLayout, QWidget

from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font, label_style


def _field(record, name):
    return record.get(name, '') if isinstance(record, Mapping) else getattr(record, name, '')


def _name_key(name):
    return unicodedata.normalize('NFKC', ' '.join(name.split())).casefold()


class InboxSavedSearches(QWidget):
    """Two compact buttons plus a separately mountable inline editor host."""

    applyRequested = Signal(str)
    saveRequested = Signal(str, str)
    renameRequested = Signal(str, str)
    deleteRequested = Signal(str)
    reloadRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records = ()
        self._current_id = ''
        self._modified = False
        self._busy = False
        self._operation = ''
        self._editor_id = ''
        self._error = ''
        row = WrappingControlLayout(self, alignment=Qt.AlignLeft)
        self.saved_button = QPushButton('Saved searches')
        self.saved_button.setAccessibleName('Saved searches')
        self.menu = QMenu(self.saved_button)
        self.menu.aboutToShow.connect(self._build_menu)
        self.saved_button.setMenu(self.menu)
        row.addWidget(self.saved_button)
        self.save_button = QPushButton('Save search')
        self.save_button.clicked.connect(self._open_save)
        row.addWidget(self.save_button)

        # The host may reparent this widget into the row below broad Search.
        self.editor_host = QWidget(self)
        editor_layout = QVBoxLayout(self.editor_host)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        self.editor_label = QLabel()
        self.editor_label.setTextFormat(Qt.PlainText)
        self.editor_label.setWordWrap(True)
        editor_row = QWidget()
        self.editor_flow = WrappingControlLayout(editor_row, alignment=Qt.AlignLeft, constrain_width=True)
        self.editor_flow.addWidget(self.editor_label)
        self.name_input = QLineEdit()
        self.name_input.setAccessibleName('Saved search name')
        self.name_input.setPlaceholderText('Name this search')
        self.name_input.setMaxLength(80)
        self.name_input.setMinimumWidth(self.name_input.fontMetrics().averageCharWidth() * 18)
        self.name_input.returnPressed.connect(self._confirm)
        self.editor_flow.addWidget(self.name_input)
        self.confirm_button = QPushButton('Save')
        self.confirm_button.clicked.connect(self._confirm)
        self.editor_flow.addWidget(self.confirm_button)
        self.cancel_button = QPushButton('Cancel')
        self.cancel_button.clicked.connect(self._cancel)
        self.editor_flow.addWidget(self.cancel_button)
        self.retry_button = QPushButton('Retry')
        self.retry_button.clicked.connect(self.reloadRequested.emit)
        self.editor_flow.addWidget(self.retry_button)
        editor_layout.addWidget(editor_row)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.PlainText)
        editor_layout.addWidget(self.error_label)
        self.editor_host.hide()
        self._sync()
        # Native menu buttons may refuse to open an empty QMenu, so seed it
        # before its first aboutToShow callback.
        self._build_menu()
        self.apply_theme()

    def sizeHint(self):
        if not hasattr(self, 'save_button'):
            return super().sizeHint()
        controls = (self.saved_button, self.save_button)
        return QSize(sum(button.sizeHint().width() for button in controls) + self.layout().spacing(),
                     max(button.sizeHint().height() for button in controls))

    def set_records(self, records):
        result = []
        for record in records or ():
            identity, name = _field(record, 'id'), _field(record, 'name')
            if isinstance(identity, str) and identity and isinstance(name, str) and name:
                result.append((identity, name))
        self._records = tuple(result)
        self._sync()

    def set_current(self, identity, modified=False):
        self._current_id = identity if isinstance(identity, str) else ''
        self._modified = bool(modified)
        self._sync()

    def selected_id(self):
        return self._current_id

    def set_busy(self, busy):
        self._busy = bool(busy)
        self._sync()

    def set_error(self, message):
        self._error = message if isinstance(message, str) else ''
        if self._error:
            self.editor_host.show()
        elif not self._operation:
            self.editor_host.hide()
        self._sync()

    def _current_name(self):
        return next((name for identity, name in self._records if identity == self._current_id), '')

    def _build_menu(self):
        self.menu.clear()
        for identity, name in self._records:
            action = self.menu.addAction(name.replace('&', '&&'))
            action.setCheckable(True)
            action.setChecked(identity == self._current_id)
            action.setData(identity)
            action.triggered.connect(lambda _checked=False, key=identity: self.applyRequested.emit(key))
        if not self._records:
            empty = self.menu.addAction('No saved searches')
            empty.setEnabled(False)
        self.menu.addSeparator()
        current = bool(self._current_name())
        update = self.menu.addAction('Update current search')
        update.setEnabled(current and not self._busy)
        update.triggered.connect(lambda: self._edit('update'))
        new = self.menu.addAction('Save as new…')
        new.setEnabled(not self._busy)
        new.triggered.connect(lambda: self._edit('new'))
        rename = self.menu.addAction('Rename…')
        rename.setEnabled(current and not self._busy)
        rename.triggered.connect(lambda: self._edit('rename'))
        delete = self.menu.addAction('Delete…')
        delete.setEnabled(current and not self._busy)
        delete.triggered.connect(lambda: self._edit('delete'))
        self.menu.addSeparator()
        reload_action = self.menu.addAction('Reload saved searches')
        reload_action.setEnabled(not self._busy)
        reload_action.triggered.connect(self.reloadRequested.emit)

    def _open_save(self):
        self._edit('update' if self._current_name() else 'new')

    def _edit(self, operation):
        self._operation = operation
        self._editor_id = '' if operation == 'new' else self._current_id
        self._error = ''
        self.name_input.setText('' if operation == 'new' else self._current_name())
        self.editor_host.show()
        self._sync()
        if operation != 'delete':
            self.name_input.setFocus()
            self.name_input.selectAll()

    def finish_edit(self):
        """Close only after the host confirms a successful write."""
        self._cancel()

    def _cancel(self):
        self._operation = ''
        self._editor_id = ''
        self._error = ''
        self.editor_host.hide()
        self._sync()
        if not self._busy:
            self.save_button.setFocus(Qt.OtherFocusReason)

    def _confirm(self):
        if self._busy or not self._operation:
            return
        operation, identity = self._operation, self._editor_id
        if operation == 'delete':
            self.deleteRequested.emit(identity)
            return
        name = ' '.join(self.name_input.text().split())
        if not name:
            self._error = 'Enter a name for this saved search.'
            self._sync()
            return
        if any(_name_key(name) == _name_key(existing) and other != identity for other, existing in self._records):
            self._error = 'A saved search already uses that name. Choose another name.'
            self._sync()
            return
        if operation == 'rename':
            self.renameRequested.emit(identity, name)
        else:
            self.saveRequested.emit(identity, name)

    def _sync(self):
        current_name = self._current_name()
        editor_name = next((name for key, name in self._records if key == self._editor_id), '')
        suffix = ' (modified)' if self._modified else ''
        visible_name = self.saved_button.fontMetrics().elidedText(current_name, Qt.ElideRight, self.saved_button.fontMetrics().averageCharWidth() * 20)
        self.saved_button.setText('Saved searches' + ((' · ' + visible_name + suffix) if current_name else ''))
        self.saved_button.setToolTip((current_name + suffix) if current_name else 'Choose a saved search')
        self.saved_button.setEnabled(not self._busy and not self._operation)
        self.save_button.setEnabled(not self._busy and not self._operation)
        deleting = self._operation == 'delete'
        self.editor_label.setText(('Delete saved search “' + editor_name + '”?') if deleting else
                                  ('Rename' if self._operation == 'rename' else 'Search name'))
        self.editor_label.setVisible(bool(self._operation))
        self.name_input.setVisible(bool(self._operation) and not deleting)
        self.name_input.setEnabled(not self._busy)
        self.confirm_button.setText('Delete' if deleting else 'Update' if self._operation == 'update' else 'Save')
        self.confirm_button.setVisible(bool(self._operation))
        self.confirm_button.setEnabled(not self._busy)
        self.cancel_button.setVisible(bool(self._operation))
        self.cancel_button.setEnabled(not self._busy)
        self.retry_button.setVisible(bool(self._error) and not self._operation)
        self.retry_button.setEnabled(not self._busy)
        self.error_label.setText(self._error)
        self.error_label.setVisible(bool(self._error))
        self.updateGeometry()

    def apply_theme(self):
        theme = active_app_theme()
        for button in (self.saved_button, self.save_button, self.confirm_button, self.cancel_button, self.retry_button):
            button.setStyleSheet(button_style('primary' if button is self.confirm_button else 'secondary', theme))
            button.setMinimumHeight(control_height_for_font(button))
        self.name_input.setMinimumHeight(control_height_for_font(self.name_input))
        self.editor_label.setStyleSheet(label_style('text', theme))
        self.error_label.setStyleSheet(label_style('text', theme))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.FontChange, QEvent.StyleChange) and hasattr(self, 'error_label'):
            self.apply_theme()
