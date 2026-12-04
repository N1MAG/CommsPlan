"""Reusable, cache-only views of prepared callsigns and group membership."""

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, label_style, quiet_control_style, status_chip_style


class CallsignList(QWidget):
    """Display preformatted callsigns as selectable, wrapping plain text."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._title = title
        self._callsigns = ()
        self._text = ''
        self._preview_text = None
        self._showing_all = False
        self._prepared = None
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title_label = QLabel(self)
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        self.text_label = QLabel(self)
        self.text_label.setTextFormat(Qt.PlainText)
        self.text_label.setWordWrap(True)
        self.text_label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.text_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.text_label)
        self.disclosure_button = QToolButton(self)
        self.disclosure_button.clicked.connect(self._toggle)
        layout.addWidget(self.disclosure_button, alignment=Qt.AlignLeft)
        self._refresh()
        self.apply_theme()

    def set_title(self, title):
        if title != self._title:
            self._title = title
            self._refresh_heading()

    def set_prepared(self, callsigns, text=None, preview_text=None):
        prepared = (callsigns, text, preview_text)
        if prepared == self._prepared:
            return
        self._prepared = prepared
        self._callsigns = callsigns
        self._text = text if text is not None else ''
        self._preview_text = preview_text
        self._refresh()
        self.apply_theme()

    def _toggle(self):
        self._showing_all = not self._showing_all
        self._refresh()

    def _refresh_heading(self):
        self.title_label.setText(f'{self._title} · {len(self._callsigns)}' if self._title else str(len(self._callsigns)))

    def _refresh(self):
        self._refresh_heading()
        can_expand = len(self._callsigns) > 80 and self._preview_text is not None
        self.text_label.setText((self._text if self._showing_all or not can_expand else self._preview_text)
                                if self._callsigns else 'None')
        self.disclosure_button.setVisible(can_expand)
        self.disclosure_button.setText('Show less' if self._showing_all else f'Show all {len(self._callsigns)} (first 80 shown)')
        self.updateGeometry()

    def apply_theme(self):
        theme = active_app_theme()
        self.title_label.setStyleSheet(label_style('text', theme, weight=600))
        self.text_label.setStyleSheet(label_style('text' if self._callsigns else 'muted', theme))
        self.disclosure_button.setStyleSheet(quiet_control_style(theme, 'text'))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.FontChange, QEvent.ApplicationFontChange) and hasattr(self, 'disclosure_button'):
            self.apply_theme()


class _GroupChip(QFrame):
    clicked = Signal()

    def mouseReleaseEvent(self, event):
        if (not self.button.isHidden() and event.button() == Qt.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName('statusChip')
        policy = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        layout = QHBoxLayout(self)
        self.button = QToolButton(self)
        layout.addWidget(self.button, 0, Qt.AlignTop)
        self.label = QLabel(self)
        self.label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.label.setTextFormat(Qt.PlainText)
        self.label.setWordWrap(True)
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.label, 1)
        self.remove = QToolButton(self)
        self.remove.setText('×')
        layout.addWidget(self.remove, 0, Qt.AlignTop)

    def _measure_parts(self):
        margins = self.layout().contentsMargins()
        frame = self.contentsMargins()
        controls = [control for control in (self.button, self.remove) if not control.isHidden()]
        horizontal = (margins.left() + margins.right() + frame.left() + frame.right()
                      + sum(control.sizeHint().width() for control in controls)
                      + len(controls) * max(0, self.layout().spacing()))
        vertical = margins.top() + margins.bottom() + frame.top() + frame.bottom()
        control_height = max((control.sizeHint().height() for control in controls), default=0)
        return horizontal, vertical, control_height

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        horizontal, vertical, control_height = self._measure_parts()
        # Prime the native QLabel text layout after a theme/font transition.
        # Cocoa can otherwise answer heightForWidth using its previous layout.
        self.label.ensurePolished()
        self.label.sizeHint()
        label_height = self.label.heightForWidth(max(1, width - horizontal))
        return vertical + max(control_height, label_height)

    def sizeHint(self):
        horizontal, _, _ = self._measure_parts()
        width = min(self.fontMetrics().horizontalAdvance(self.label.text()),
                    self.fontMetrics().averageCharWidth() * 36) + horizontal
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self):
        _, vertical, control_height = self._measure_parts()
        return QSize(0, vertical + max(control_height, self.label.fontMetrics().lineSpacing()))



class GroupMembershipView(QWidget):
    """Show selected groups as chips and disclose prepared members inline."""

    removed = Signal(str, str)

    def __init__(self, parent=None, *, removable=True):
        super().__init__(parent)
        self.removable = removable
        self._rows = {}
        self._expanded = set()
        self._prepared = None
        self._roster_available = True
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title_label = QLabel(self)
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.hide()
        layout.addWidget(self.title_label)
        self.status_label = QLabel(self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.status_label)
        self.chips_widget = QWidget(self)
        self.chips_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.chips_layout = WrappingControlLayout(self.chips_widget, alignment=Qt.AlignLeft, constrain_width=True)
        layout.addWidget(self.chips_widget)
        self.details_layout = QVBoxLayout()
        self.details_layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self.details_layout)
        self.apply_theme()

    def set_prepared(self, groups, title=None, *, status='', roster_available=True):
        """Display prepared rows. An unavailable row may carry saved members."""
        if title is not None and self.title_label.text() != title:
            self.title_label.setText(title)
            self.title_label.setVisible(bool(title))
        if self.status_label.text() != status:
            self.status_label.setText(status)
            self.status_label.setVisible(bool(status))
        roster_changed = roster_available != self._roster_available
        if groups == self._prepared and not roster_changed:
            return
        self._roster_available = roster_available
        self._prepared = tuple(dict(group) for group in groups)
        keys = {(group['family'], group['group']) for group in groups}
        for key in list(self._rows):
            if key not in keys:
                row = self._rows.pop(key)
                self.chips_layout.removeWidget(row['chip'])
                self.details_layout.removeWidget(row['detail'])
                row['chip'].hide()
                row['chip'].deleteLater()
                row['detail'].hide()
                row['detail'].deleteLater()
                self._expanded.discard(key)
        while self.chips_layout.count():
            self.chips_layout.takeAt(0)
        while self.details_layout.count():
            self.details_layout.takeAt(0)
        for group in groups:
            key = (group['family'], group['group'])
            if key not in self._rows:
                self._rows[key] = self._make_row(key)
            row = self._rows[key]
            callsigns = group.get('callsigns', ())
            if roster_changed or row['prepared'] != group:
                row['prepared'] = dict(group)
                count = len(callsigns)
                current = group.get('available', True)
                member_label = 'member' if count == 1 else 'members'
                if not current and count:
                    row_status = f'{count} saved {member_label}'
                elif current and roster_available:
                    row_status = f'{count} {member_label}'
                else:
                    row_status = 'Unavailable in HF Operators'
                row['label'].setText(f'{key[0]} / {key[1]} · {row_status}')
                row['list'].set_title(f'{key[0]} / {key[1]}')
                row['list'].set_prepared(callsigns, group.get('text'), group.get('preview_text'))
                detail_text = group.get('detail_text') or ''
                row['chip'].setToolTip(detail_text if roster_available else '')
                row['warning'].setText(detail_text)
                row['warning'].setVisible(bool(detail_text))
            self._update_disclosure(key)
            self.chips_layout.addWidget(row['chip'])
            self.details_layout.addWidget(row['detail'])
        self.apply_theme()
        self.updateGeometry()

    def _make_row(self, key):
        chip = _GroupChip(self.chips_widget)
        chip.button.clicked.connect(lambda: self._toggle_group(key))
        chip.clicked.connect(chip.button.click)
        chip.remove.setVisible(self.removable)
        chip.remove.setAccessibleName(f'Remove {key[0]} {key[1]}')
        chip.remove.clicked.connect(lambda: self.removed.emit(*key))
        detail = QWidget(self)
        detail.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        warning = QLabel(detail)
        warning.setTextFormat(Qt.PlainText)
        warning.setWordWrap(True)
        detail_layout.addWidget(warning)
        callsign_list = CallsignList('', detail)
        detail_layout.addWidget(callsign_list)
        return dict(chip=chip, button=chip.button, label=chip.label, remove=chip.remove, detail=detail,
                    warning=warning, list=callsign_list, prepared=None)

    def _update_disclosure(self, key):
        row = self._rows[key]
        prepared = row['prepared']
        can_expand = bool(prepared.get('callsigns')) and (
            self._roster_available or not prepared.get('available', True)
        )
        expanded = can_expand and key in self._expanded
        row['detail'].setVisible(expanded)
        row['button'].setVisible(can_expand)
        row['button'].setEnabled(can_expand)
        row['button'].setText('▾' if expanded else '▸')
        row['button'].setAccessibleName(f"{'Collapse' if expanded else 'Expand'} {key[0]} {key[1]}")
        row['button'].setToolTip(row['button'].accessibleName())

    def _toggle_group(self, key):
        if not self._rows[key]['button'].isEnabled():
            return
        if key in self._expanded:
            self._expanded.remove(key)
        else:
            self._expanded.add(key)
        self._update_disclosure(key)
        self.updateGeometry()

    def apply_theme(self):
        theme = active_app_theme()
        self.title_label.setStyleSheet(label_style('text', theme, weight=600))
        self.status_label.setStyleSheet(label_style('text', theme))
        for row in self._rows.values():
            row['chip'].setStyleSheet(status_chip_style(theme, row['chip'].fontMetrics()))
            row['warning'].setStyleSheet(label_style('muted', theme))
            row['list'].apply_theme()
            row['label'].setStyleSheet(label_style('text', theme))
            row['label'].ensurePolished()
            row['label'].sizeHint()
            row['label'].updateGeometry()
            row['chip'].layout().invalidate()
            row['chip'].updateGeometry()
        self.chips_layout.invalidate()
        self.updateGeometry()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.FontChange, QEvent.ApplicationFontChange) and hasattr(self, '_rows'):
            self.apply_theme()
