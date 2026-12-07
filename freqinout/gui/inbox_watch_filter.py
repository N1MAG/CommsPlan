"""Compact shared-watch selector; all values are supplied by the Inbox worker."""
from PySide6.QtCore import Signal, Qt, QEvent
from PySide6.QtWidgets import QPushButton, QMenu, QCheckBox, QWidgetAction
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font


class InboxWatchFilter(QPushButton):
    selectionChanged = Signal()
    manageRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._selected = None  # None=all messages, ()=any active, IDs=named OR
        self._options = ()
        self._error = ''
        self._pending_options = None
        self._mode_actions = []
        self._checkboxes = {}
        self._menu = QMenu(self)
        self.setMenu(self._menu)
        self._menu.installEventFilter(self)
        self.setObjectName('messageWatchFilter')
        self._menu.aboutToHide.connect(self._apply_pending_options)
        self.setAccessibleName('Filter Inbox by shared Spotter watches')
        self._rebuild()
        self.apply_theme()

    def apply_theme(self):
        style = button_style("secondary", active_app_theme())
        if self.styleSheet() != style:
            self.setStyleSheet(style)
        height = control_height_for_font(self)
        if self.minimumHeight() != height:
            self.setMinimumHeight(height)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress and self._menu.isVisible():
            actions = [a for a in self._menu.actions() if a.isEnabled() and not a.isSeparator()]
            current = self._menu.activeAction()
            for action in actions:
                if isinstance(action, QWidgetAction) and action.defaultWidget() is obj:
                    current = action
                    break
            if event.key() in (Qt.Key_Up, Qt.Key_Down) and actions:
                index = actions.index(current) if current in actions else -1
                action = actions[(index + (-1 if event.key() == Qt.Key_Up else 1)) % len(actions)]
                self._menu.setActiveAction(action)
                widget = action.defaultWidget() if isinstance(action, QWidgetAction) else self._menu
                widget.setFocus()
                return True
            if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter) and isinstance(current, QWidgetAction):
                current.defaultWidget().toggle()
                return True
        return super().eventFilter(obj, event)

    def selection(self):
        return self._selected

    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, '_options') and event.type() in (QEvent.FontChange, QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self.apply_theme()
            self._update_text()

    def set_selection(self, value):
        selected = None if value is None else tuple(sorted({int(v) for v in value if int(v)>0}))
        if selected != self._selected:
            self._selected = selected
            for action, mode in self._mode_actions:
                action.setChecked(selected == mode)
            for watch_id, checkbox in self._checkboxes.items():
                checkbox.blockSignals(True)
                checkbox.setChecked(watch_id in (selected or ()))
                checkbox.blockSignals(False)
            self._update_text()
            self.selectionChanged.emit()

    def set_error(self, error):
        self._error = str(error or '')
        self._update_text()

    def set_options(self, options, error=''):
        value = (tuple((int(i), str(name)) for i, name in options), str(error or ''))
        if self._menu.isVisible():
            self._pending_options = value
            return
        if value != (self._options, self._error):
            self._options, self._error = value
            self._rebuild()

    def _apply_pending_options(self):
        # Defer deleting menu widgets until the current native action returns.
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self._apply_options_after_hide)

    def _apply_options_after_hide(self):
        if self._pending_options is not None:
            value, self._pending_options = self._pending_options, None
            self.set_options(*value)
        elif not self._menu.isVisible():
            self._rebuild()

    def _toggle_named(self, watch_id, checked):
        selected = set(self._selected or ())
        selected.add(watch_id) if checked else selected.discard(watch_id)
        # Clearing the last named watch returns to the explicit All messages
        # mode; it never silently broadens to Any active watch.
        self.set_selection(selected if selected else None)

    def _update_text(self):
        labels = dict(self._options)
        if self._selected is None:
            value = 'All messages'
        elif not self._selected:
            value = 'Any active'
        elif len(self._selected)==1:
            value = labels.get(self._selected[0], 'Unavailable watch')
        else:
            value = f'{len(self._selected)} selected'
        self.setText('Watches: ' + self.fontMetrics().elidedText(value, Qt.ElideRight, 160) + (' ⚠' if self._error else ''))
        detail = 'Matches any selected watch, combined with the other Inbox filters. Manage rules in Spotter.'
        if self._selected:
            detail += '\n' + '\n'.join(labels.get(i, f'Unavailable watch #{i}') for i in self._selected)
        if self._error:
            detail += '\nWatches unavailable; previous results retained. Refresh to retry.'
        self.setToolTip(detail)
        self.setAccessibleDescription(value + '. ' + detail)

    def _rebuild(self):
        self._menu.clear()
        self._mode_actions = []
        self._checkboxes = {}
        for text, value in [('All messages', None), ('Any active watch', ())]:
            action = self._menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(self._selected == value)
            self._mode_actions.append((action, value))
            action.triggered.connect(lambda _checked=False, v=value: self.set_selection(v))
        self._menu.addSection('Choose watches — match any')
        labels = dict(self._options)
        for watch_id in self._selected or ():
            labels.setdefault(watch_id, f'Unavailable watch #{watch_id}')
        if not labels:
            self._menu.addAction('No active watches').setEnabled(False)
        for watch_id, name in sorted(labels.items(), key=lambda item: (item[1].casefold(), item[0])):
            checkbox = QCheckBox(name, self._menu)
            checkbox.installEventFilter(self)
            checkbox.setChecked(watch_id in (self._selected or ()))
            checkbox.setToolTip('Use this watch; additional selections match any selected watch.')
            checkbox.toggled.connect(lambda checked, i=watch_id: self._toggle_named(i, checked))
            self._checkboxes[watch_id] = checkbox
            action = QWidgetAction(self._menu)
            action.setDefaultWidget(checkbox)
            self._menu.addAction(action)
        self._menu.addSeparator()
        self._menu.addAction('Manage watches…', self.manageRequested.emit)
        self._update_text()
