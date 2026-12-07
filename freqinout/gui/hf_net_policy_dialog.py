"""Review and explicitly change the saved HF Net/SOP priorities."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QDialog, QMessageBox, QPushButton, QVBoxLayout, QWidget

from freqinout.gui import hf_net_workspace_io as io
from freqinout.gui.responsive_geometry import (
    NaturalWrapLabel, WindowScreenFitController, WrappingControlLayout, soft_wrap_display_text,
)
from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.summary_rows import SummaryRow, SummaryRows
from freqinout.gui.theme import active_app_theme, button_height_for_font, button_style, label_style


_POLICY_LABELS = {'SOP_PRIORITY': 'SOP Priority', 'NET_PRIORITY': 'Net Priority'}


def _summary(row):
    key = int(row['id'])
    if key <= 0:
        raise ValueError('A saved policy is missing its identity.')
    start = row.get('window_start_utc') or 'Start unknown'
    end = row.get('window_end_utc') or 'End unknown'
    net = row.get('net_summary') or 'Unknown net'
    sop = row.get('sop_summary') or 'Unknown SOP'
    policy = _POLICY_LABELS.get(str(row.get('policy') or '').strip().upper(), 'Policy unknown')
    updated = row.get('updated_utc')
    detail = f'Updated (UTC) · {updated}' if updated else 'Update time unknown'
    state = str(row.get('state') or '').strip().casefold()
    warning = ''
    if state == 'stale':
        warning = 'Stale · Saved priority no longer matches an active conflict.'
    elif state == 'current':
        detail = f'Current · {detail}'
    else:
        warning = 'Policy state unknown'
    return SummaryRow(key, f'Net · {net}', f'UTC · {start} to {end}', f'SOP · {sop}', policy, detail, warning)


def _review_operation(root, action, ids, policy):
    changed, rows, refresh_error = io.policy_operation(root, action, ids, policy)
    if rows is not None and not refresh_error:
        try:
            rows = tuple(_summary(row) for row in rows)
        except (KeyError, TypeError, ValueError) as exc:
            return changed, None, exc
    return changed, rows, refresh_error


class HfNetPolicyDialog(QDialog):
    policiesChanged = Signal()

    def __init__(self, root, parent=None):
        super().__init__(parent)
        self._root = Path(root)
        self._pending_action = None
        self._pending_count = 0
        self._fresh = False
        self._has_snapshot = False
        self._known_ids = set()
        self._closed = False
        self._notice_role = 'muted'
        self._worker = SourceSaveWorker(self, isolated=True)
        self.finished.connect(self._finish_dialog)

        self.setWindowTitle('Manage Net/SOP Policies')
        self.setModal(True)
        metrics = self.fontMetrics()
        self.resize(90 * metrics.horizontalAdvance('M'), 30 * metrics.lineSpacing())
        self._screen_fit = WindowScreenFitController(self)

        layout = QVBoxLayout(self)
        self.hint = NaturalWrapLabel('Review saved priorities for overlaps between HF nets and SOPs. Changes apply immediately.', self)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        self.policy_rows = SummaryRows(body, show_selection_controls=True, empty_text='No saved Net/SOP policies.')
        self.policy_rows.setAccessibleName('Saved Net/SOP priorities')
        self.policy_rows.selectionChanged.connect(self._update_controls)
        self.policy_rows.hide()
        body_layout.addWidget(self.policy_rows, 1)
        layout.addWidget(body, 1)

        self.status_label = NaturalWrapLabel(self)
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status_label)

        footer = QWidget(self)
        controls = WrappingControlLayout(footer, alignment=Qt.AlignLeft, constrain_width=True)
        self.refresh_btn = QPushButton('Refresh', footer)
        self.set_sop_btn = QPushButton('Set SOP Priority', footer)
        self.set_net_btn = QPushButton('Set Net Priority', footer)
        self.clear_selected_btn = QPushButton('Clear Selected Policies', footer)
        self.clear_all_btn = QPushButton('Clear All Policies', footer)
        self.close_btn = QPushButton('Close', footer)
        self._buttons = (
            (self.refresh_btn, 'muted'), (self.set_sop_btn, 'eligible_info'),
            (self.set_net_btn, 'eligible_primary'), (self.clear_selected_btn, 'eligible_danger'),
            (self.clear_all_btn, 'danger'), (self.close_btn, 'muted'),
        )
        for button, _ in self._buttons:
            button.setAutoDefault(False)
            controls.addWidget(button)
        self.set_sop_btn.setAccessibleName('Set SOP Priority for selected policies')
        self.set_net_btn.setAccessibleName('Set Net Priority for selected policies')
        self.refresh_btn.clicked.connect(self.refresh)
        self.set_sop_btn.clicked.connect(self._set_sop)
        self.set_net_btn.clicked.connect(self._set_net)
        self.clear_selected_btn.clicked.connect(self._clear_selected)
        self.clear_all_btn.clicked.connect(self._clear_all)
        self.close_btn.clicked.connect(self.accept)
        layout.addWidget(footer)

        self._apply_theme()
        self.refresh()

    def _apply_theme(self):
        theme = active_app_theme()
        self.hint.setStyleSheet(label_style('muted', theme))
        self.status_label.setStyleSheet(label_style(self._notice_role, theme))
        for button, role in self._buttons:
            button.setStyleSheet(button_style(role, theme))
            button.setMinimumHeight(button_height_for_font(button))

    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, '_buttons') and event.type() in (QEvent.FontChange, QEvent.ApplicationPaletteChange):
            self._apply_theme()

    def _notice(self, text, role='muted'):
        self._notice_role = role
        self.status_label.setStyleSheet(label_style(role, active_app_theme()))
        self.status_label.setText(soft_wrap_display_text(text))
        self.status_label.setAccessibleName(text)
        self.status_label.setVisible(bool(text))

    def _update_controls(self):
        idle = self._pending_action is None
        can_change = idle and self._fresh
        selected = can_change and bool(self.policy_rows.selected_keys())
        self.refresh_btn.setEnabled(idle)
        self.set_sop_btn.setEnabled(selected)
        self.set_net_btn.setEnabled(selected)
        self.clear_selected_btn.setEnabled(selected)
        self.clear_all_btn.setEnabled(can_change and bool(self._known_ids))
        self.close_btn.setEnabled(not self._saving)

    @property
    def _saving(self):
        return self._pending_action not in (None, 'read')

    def refresh(self):
        self._start('read')

    def _set_sop(self):
        self._start('set', self.policy_rows.selected_keys(), 'SOP_PRIORITY')

    def _set_net(self):
        self._start('set', self.policy_rows.selected_keys(), 'NET_PRIORITY')

    def _clear_selected(self):
        ids = self.policy_rows.selected_keys()
        if not self.clear_selected_btn.isEnabled() or not ids:
            return
        answer = QMessageBox.question(
            self, 'Clear Selected Policies', f'Clear {len(ids)} selected Net/SOP policies across all pages?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self._start('clear', ids)

    def _clear_all(self):
        if not self.clear_all_btn.isEnabled():
            return
        answer = QMessageBox.question(
            self, 'Clear All Policies', 'Clear all active Net/SOP policies?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self._start('clear_all')

    def _start(self, action, ids=(), policy=''):
        if self._closed or self._pending_action is not None:
            return
        ids = tuple(sorted(set(ids) & self._known_ids))
        if action != 'read' and (not self._fresh or not self._known_ids):
            return
        if action in ('set', 'clear') and not ids:
            return
        if not self._worker.submit(_review_operation, (self._root, action, ids, policy), self._operation_done):
            return
        self._pending_action = action
        self._pending_count = len(ids)
        if self._saving:
            self._notice('Saving policy changes… Close is available when the operation finishes.')
        else:
            self._notice('Loading saved policies…')
        self._update_controls()

    def _operation_done(self, result, error):
        action, self._pending_action = self._pending_action, None
        requested, self._pending_count = self._pending_count, 0
        self._fresh = False
        if error is not None:
            message = 'Could not refresh saved policies' if action == 'read' else 'Could not confirm policy changes'
            self._stale_notice(f'{message}. {error}')
            self._update_controls()
            return

        changed, rows, refresh_error = result
        operation_text = ''
        incomplete = False
        if action != 'read':
            verb = 'Updated' if action == 'set' else 'Cleared'
            operation_text = f'{verb} {changed} ' + ('policy.' if changed == 1 else 'policies.')
            incomplete = not changed or changed < requested
            if not changed:
                operation_text = 'No policy changes were confirmed.'
            elif incomplete:
                operation_text = f'{verb} {changed} of {requested} selected policies.'
        if rows is not None and not refresh_error:
            try:
                self.policy_rows.set_rows(rows)
            except ValueError as exc:
                refresh_error = exc
            else:
                self._known_ids = {row.key for row in rows}
                self.policy_rows.show()
                self._has_snapshot = True
                self._fresh = True
        if self._fresh:
            self._notice(operation_text, 'warning' if incomplete else 'muted')
        else:
            error_text = f'Could not refresh saved policies. {refresh_error or "No review data was returned."}'
            self._stale_notice(f'{operation_text} {error_text}'.strip())
        self._update_controls()
        if changed:
            self.policiesChanged.emit()

    def _stale_notice(self, message):
        if self._known_ids:
            message += ' Showing the last loaded policies.'
        elif self._has_snapshot:
            message += ' The last review found no saved policies.'
        self._notice(f'{message} Refresh to verify the current priorities.', 'warning')

    def _finish_dialog(self):
        self._closed = True
        self._worker.close()

    def done(self, result):
        if not self._saving:
            super().done(result)

    def closeEvent(self, event):
        if self._saving:
            event.ignore()
        else:
            super().closeEvent(event)
