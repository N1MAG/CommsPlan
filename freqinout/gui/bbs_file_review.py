"""Read-only, on-demand BBS file review using shared Qt/theme controls."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal, Slot, QEvent
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView, QVBoxLayout, QPlainTextEdit, QStackedWidget)

from freqinout.core.bbs_file_reconciliation import BbsFileReview, review_bbs_files
from freqinout.core.bbs_file_management import (BbsFileActionPlan, BbsFileActionResult,
    prepare_bbs_file_action, apply_bbs_file_action)

_JOBS = {}


def start_legacy_archive(db_path, values, receiver):
    """Retained worker; a managed catalogue redirects instead of moving a source."""
    thread = QThread()
    thread.setObjectName(f'bbs-legacy-archive:{id(thread)}')
    worker = _LegacyArchiveWorker(db_path, dict(values))
    worker.moveToThread(thread)
    job_id = id(thread)
    _JOBS[job_id] = (thread, worker)
    thread.started.connect(worker.run)
    worker.finished.connect(receiver)
    worker.finished.connect(thread.quit)
    worker.finished.connect(worker.deleteLater)
    thread.finished.connect(lambda: QTimer.singleShot(0, QApplication.instance(), lambda: _retire(job_id)))
    thread.start()


class _LegacyArchiveWorker(QObject):
    finished = Signal(object)

    def __init__(self, db_path, values):
        super().__init__()
        self.db_path, self.values = db_path, values

    @Slot()
    def run(self):
        from freqinout.core.bbs_file_management import archive_legacy_bbs_file
        payload = dict(self.values)
        try:
            if QThread.currentThread().isInterruptionRequested():
                raise ValueError('Archive cancelled before commit.')
            if payload.get('probe'):
                from contextlib import closing
                from freqinout.core.sqlite_utils import connect_sqlite_readonly
                from freqinout.core.bbs_file_management import managed_bbs_catalogue_present
                with closing(connect_sqlite_readonly(self.db_path, timeout=2)) as conn:
                    payload['managed'] = managed_bbs_catalogue_present(conn)
                if not payload['managed']:
                    from freqinout.core.bbs_file_management import _ordinary, _identity, _digest
                    _ordinary(payload['source'])
                    payload['expected_identity'] = _identity(payload['source'])
                    payload['expected_hash'] = _digest(payload['source'])
                self.finished.emit(payload)
                return
            result = archive_legacy_bbs_file(self.db_path, file_path=payload['source'],
                archive_dir=payload['archive_dir'], source_root=payload['source_root'],
                archive_context=payload['archive_context'], expected_identity=payload.get('expected_identity', ''),
                expected_hash=payload.get('expected_hash', ''))
            payload['result'] = result
            if result is not None and result.success:
                info = Path(result.target_path).stat()
                payload['target_size'], payload['target_mtime'] = info.st_size, info.st_mtime
        except Exception as exc:
            payload['error'] = str(exc)
        self.finished.emit(payload)


def live_bbs_review_jobs():
    return tuple(thread for thread, _ in _JOBS.values())


def _retire(job_id):
    job = _JOBS.get(job_id)
    if job is None:
        return
    thread, _ = job
    if not thread.wait(0):
        QTimer.singleShot(50, QApplication.instance(), lambda: _retire(job_id))
        return
    _JOBS.pop(job_id, None)
    thread.deleteLater()


class _ReviewWorker(QObject):
    finished = Signal(object)

    def __init__(self, db_path, cancel, scope, focus_path=''):
        super().__init__()
        self.db_path, self.cancel, self.scope = db_path, cancel, scope
        self.focus_path = focus_path

    @Slot()
    def run(self):
        worker = self
        class Cancellation:
            def is_set(self):
                return worker.cancel.is_set() or QThread.currentThread().isInterruptionRequested()
        try:
            options = dict(cancel_event=Cancellation(), scope=self.scope)
            if self.focus_path:
                options['focus_path'] = self.focus_path
            result = review_bbs_files(self.db_path, **options)
        except Exception as exc:
            result = BbsFileReview(error=f"BBS review failed: {exc}")
        self.finished.emit(result)


class BbsFileReviewDialog(QDialog):
    publication_changed = Signal()

    def __init__(self, db_path, parent=None, *, scope_options=(), initial_source_path=''):
        super().__init__(parent)
        self.setWindowTitle('Review BBS files — CommsPlan')
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(1000, 650)
        self._db_path = Path(db_path)
        self._busy = False
        self._closing = False
        self._cancel = threading.Event()
        self._rows = ()
        self._selection_key = None
        self._plan = None
        self._initial_source_path = str(initial_source_path)
        self._focus_path = str(initial_source_path)
        self._after_action_status = ''
        self._action_kind = ''
        self._loaded_scope = None
        self._retarget_source_path = ''
        layout = QVBoxLayout(self)
        title = QLabel('Review BBS files')
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        explanation = QLabel('Compare saved BBS memberships with location folders and serving copies. '
            'Select a file, then preview an available action before applying it. '
            'Archive preserves linked originals. Physical live files with unverified ownership are left unchanged.')
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        scope_row = QHBoxLayout()
        scope_row.addWidget(QLabel('Review'))
        self.scope_combo = QComboBox()
        self.scope_combo.setAccessibleName('BBS file review scope')
        self.scope_combo.addItem('All saved locations and radios', '')
        for key, label in scope_options:
            self.scope_combo.addItem(label, key)
        self.scope_combo.currentIndexChanged.connect(self._scope_changed)
        scope_row.addWidget(self.scope_combo, 1)
        layout.addLayout(scope_row)
        self.status = QLabel('Choose Refresh review to inspect the saved locations and serving radios.')
        self.status.setWordWrap(True)
        self.status.setAccessibleDescription('BBS file review status')
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Location / radio", "File", "Finding"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(1, 390)
        self.table.itemSelectionChanged.connect(self._show_detail)
        layout.addWidget(self.table, 1)
        self.detail = QLabel('Select a file to see why it is listed and its source path.')
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.detail.setAccessibleDescription('BBS file review details')
        self.detail.setMinimumHeight(self.fontMetrics().lineSpacing() * 4)
        self.inspector = QStackedWidget()
        self.inspector.addWidget(self.detail)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName('BBS file action preview')
        self.preview.setMinimumHeight(self.fontMetrics().lineSpacing() * 5)
        self.preview.setMaximumHeight(self.fontMetrics().lineSpacing() * 9)
        self.inspector.addWidget(self.preview)
        layout.addWidget(self.inspector)
        review_actions = QHBoxLayout()
        self.preview_button = QPushButton('Preview action')
        self.preview_button.setEnabled(False)
        self.preview_button.clicked.connect(self.preview_action)
        review_actions.addWidget(self.preview_button)
        self.apply_button = QPushButton('Apply reviewed action')
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.apply_action)
        review_actions.addWidget(self.apply_button)
        self.cancel_action_button = QPushButton('Cancel action')
        self.cancel_action_button.setVisible(False)
        self.cancel_action_button.clicked.connect(self._clear_plan)
        review_actions.addWidget(self.cancel_action_button)
        review_actions.addStretch(1)
        layout.addLayout(review_actions)
        actions = QHBoxLayout()
        self.refresh_button = QPushButton('Refresh review')
        self.refresh_button.clicked.connect(self.refresh)
        actions.addWidget(self.refresh_button)
        self.cancel_button = QPushButton('Cancel operation')
        self.cancel_button.setToolTip('Cancel preparation or review. An action already committed will finish safely.')
        self.cancel_button.clicked.connect(lambda: self._cancel.set())
        self.cancel_button.setEnabled(False)
        actions.addWidget(self.cancel_button)
        actions.addStretch(1)
        close = QPushButton('Close')
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        layout.addLayout(actions)
        self._size_inspector()
        if self._initial_source_path:
            QTimer.singleShot(0, self, self.refresh)

    def _scope_changed(self):
        if self._busy:
            self._cancel.set()
        self._clear_plan()
        self._focus_path = ''
        self._initial_source_path = ''
        self.preview_button.setEnabled(False)
        self.status.setText('Scope changed. Refresh review to inspect it.')

    def retarget(self, source_path):
        """A new Inbox intent disarms the prior file before any queued work."""
        self._clear_plan()
        self.preview_button.setEnabled(False)
        self._retarget_source_path = str(source_path)
        if self._busy:
            self._cancel.set()
            self.status.setText('Finishing the current operation before reviewing the newly selected file…')
        else:
            self._continue_retarget()

    def _continue_retarget(self):
        if not self._retarget_source_path:
            return False
        target, self._retarget_source_path = self._retarget_source_path, ''
        self.scope_combo.setCurrentIndex(0)
        self._initial_source_path = self._focus_path = target
        self._clear_plan()
        self.refresh()
        return True

    def _clear_plan(self):
        self._plan = None
        self.apply_button.setEnabled(False)
        self.apply_button.setText('Apply reviewed action')
        if self.apply_button.styleSheet():
            self.apply_button.setStyleSheet('')
        self.cancel_action_button.setVisible(False)
        self.inspector.setCurrentWidget(self.detail)

    def _set_busy(self, busy):
        self._busy = busy
        self.refresh_button.setEnabled(not busy)
        self.scope_combo.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self.preview_button.setEnabled(not busy and bool(self._selected_action()))
        self.apply_button.setEnabled(not busy and self._plan is not None and not self._plan.blocked)
        self.cancel_action_button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)

    def _selected_action(self):
        if self._loaded_scope != str(self.scope_combo.currentData() or ''):
            return ''
        index = self.table.currentRow()
        return self._rows[index].action if 0 <= index < len(self._rows) else ''

    @Slot()
    def preview_action(self):
        index = self.table.currentRow()
        if self._busy or self._closing or not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        if not self._selected_action():
            return
        self._clear_plan()
        self._start_action('preview', row)

    @Slot()
    def apply_action(self):
        if self._busy or self._closing or self._plan is None or self._plan.blocked:
            return
        self._start_action('apply', self._plan)

    def _start_action(self, kind, value):
        self._action_kind = kind
        self._action_context = self._context_key()
        index = self.table.currentRow()
        self._action_file_name = self._rows[index].name if 0 <= index < len(self._rows) else 'Selected file'
        self._cancel = threading.Event()
        self._set_busy(True)
        self.status.setText('Preparing action preview…' if kind == 'preview' else 'Applying reviewed action…')
        thread = QThread()
        thread.setObjectName(f'bbs-file-action:{id(thread)}')
        worker = _ActionWorker(self._db_path, self._cancel, kind, value)
        worker.moveToThread(thread)
        job_id = id(thread)
        _JOBS[job_id] = (thread, worker)
        thread.started.connect(worker.run)
        worker.finished.connect(self._receive_action)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(lambda: QTimer.singleShot(0, QApplication.instance(), lambda: _retire(job_id)))
        thread.start()

    @Slot(object)
    def _receive_action(self, result):
        if self._closing:
            return
        self._set_busy(False)
        if self._retarget_source_path:
            if isinstance(result, BbsFileActionResult) and result.changed:
                self.publication_changed.emit()
            if self._action_kind == 'apply' and (
                    not isinstance(result, BbsFileActionResult) or result.errors):
                self._retarget_source_path = ''
                self._clear_plan()
                report = (result.detail + '\n' + '\n'.join(result.errors)
                          if isinstance(result, BbsFileActionResult) else str(result))
                self.status.setText(self._action_file_name + ': ' + report + '\nThe other file was not opened. Review this result, then select it again.')
                self.detail.setText(self.status.text())
                return
            self._continue_retarget()
            return
        if isinstance(result, BbsFileActionPlan):
            if self._action_context != self._context_key():
                self._clear_plan()
                self.status.setText('Selection or scope changed. Preview the current file before applying.')
                return
            self._plan = result
            title = {'archive': 'Archive from BBS', 'link': 'Link to location', 'remove_helper': 'Remove stored helper',
                     'recover': 'Finish interrupted action'}[result.action]
            summary = (f'{len(result.copies)} serving copies will be archived. The linked original stays in place.' if result.action == 'archive' else
                f'{len(result.helper_copies)} redundant serving copies will be removed. Stored originals and current generated helpers stay in place.' if result.action == 'remove_helper' else
                'Only the catalogue link changes. No file is copied or moved.' if result.action == 'link' else
                'Verify and finish the retained action. Linked originals and new live arrivals stay in place.')
            text = title + '\n' + summary + '\n\n' + '\n\n'.join(result.details)
            if result.blocked:
                text += '\n\nCannot apply:\n' + '\n'.join(result.blocked)
            self.preview.setPlainText(text)
            self.inspector.setCurrentWidget(self.preview)
            self.apply_button.setText(title)
            self._style_commit()
            self.apply_button.setEnabled(not result.blocked)
            self.cancel_action_button.setVisible(True)
            self.status.setText('Review the affected locations and files, then apply or cancel.' if not result.blocked else 'Action blocked. Review the explanation; files are unchanged.')
        elif isinstance(result, BbsFileActionResult):
            self._clear_plan()
            self.preview_button.setEnabled(False)
            report = self._action_file_name + ': ' + result.detail + ('\nNeeds attention: ' + '\n'.join(result.errors) if result.errors else '')
            self.status.setText(report)
            self.detail.setText(self.status.text())
            if result.changed:
                self.publication_changed.emit()
                self._after_action_status = report
                self.refresh()
        else:
            self._clear_plan()
            self.status.setText(f'Action could not complete: {result}\nRefresh and preview again before applying.')

    def shutdown(self):
        self._closing = True
        self._cancel.set()

    def reject(self):
        self.shutdown()
        super().reject()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    @Slot()
    def refresh(self):
        if self._busy or self._closing:
            return
        self._clear_plan()
        self._loaded_scope = str(self.scope_combo.currentData() or '')
        index = self.table.currentRow()
        self._selection_key = (self._rows[index].location, self._rows[index].path) if 0 <= index < len(self._rows) else None
        self._set_busy(True)
        self._cancel = threading.Event()
        self.refresh_button.setEnabled(False)
        self.scope_combo.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.status.setText('Reviewing catalogue, location folders and serving copies…')
        thread = QThread()  # Application registry retains wrappers through native exit.
        thread.setObjectName(f"bbs-file-review:{id(thread)}")
        worker = _ReviewWorker(self._db_path, self._cancel, str(self.scope_combo.currentData() or ""), self._focus_path)
        worker.moveToThread(thread)
        job_id = id(thread)
        _JOBS[job_id] = (thread, worker)
        thread.started.connect(worker.run)
        worker.finished.connect(self._receive)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(lambda: QTimer.singleShot(0, QApplication.instance(), lambda: _retire(job_id)))
        thread.start()

    @Slot(object)
    def _receive(self, result):
        if self._closing:
            return
        self._set_busy(False)
        if self._continue_retarget():
            return
        if not isinstance(result, BbsFileReview):
            self.status.setText('The file review could not complete. Refresh to try again.')
            return
        self._rows = result.rows
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(len(result.rows))
        for index, row in enumerate(result.rows):
            for column, value in enumerate((row.location, row.name, row.status)):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(index, column, item)
        self.table.blockSignals(False)
        self.table.setUpdatesEnabled(True)
        if result.error:
            status = result.error
        elif result.cancelled:
            status = f'Review cancelled · {len(result.rows)} findings shown. Files are unchanged.'
        elif result.capped:
            status = f'Partial review · {len(result.rows)} findings shown; the review limit was reached.'
        else:
            status = f'Review complete · {len(result.rows)} findings. Files are unchanged.'
        self.status.setText(status)
        if self._after_action_status:
            self.status.setText(self._after_action_status + '\n' + status.replace(' Files are unchanged.', ''))
            self._after_action_status = ''
        if result.rows:
            selected = next((index for index,row in enumerate(result.rows) if (row.location,row.path) == self._selection_key), 0)
            self.table.selectRow(selected)
            self._show_detail()
            if self._initial_source_path:
                target = self._initial_source_path
                self._initial_source_path = ''
                selected = next((i for i,row in enumerate(result.rows) if row.path == target and row.action), None)
                if selected is not None:
                    self.table.selectRow(selected)
                    self.preview_action()
                else:
                    self.status.setText('This file was not found as a manageable catalogue original. Open BBS → Publishing → Review files to choose a saved location or serving radio.')
        else:
            self.detail.setText('No file findings in this review.' if not result.error else 'Catalogue availability could not be confirmed.')

    @Slot()
    def _show_detail(self):
        if self._busy:
            self._cancel.set()
        self._clear_plan()
        index = self.table.currentRow()
        if 0 <= index < len(self._rows):
            row = self._rows[index]
            self.detail.setText(f'{row.detail}\n{row.path}')
        self.preview_button.setEnabled(not self._busy and bool(self._selected_action()))

    def _context_key(self):
        index = self.table.currentRow()
        row = self._rows[index] if 0 <= index < len(self._rows) else None
        return (str(self.scope_combo.currentData() or ''), (row.path, row.artifact_id, row.location_id) if row else None)

    def _size_inspector(self):
        if not hasattr(self, 'inspector'):
            return
        line = self.fontMetrics().lineSpacing()
        self.inspector.setMinimumHeight(line * 5)
        self.inspector.setMaximumHeight(line * 9)
        self.preview.setMinimumHeight(line * 5)
        self.preview.setMaximumHeight(line * 9)
        self.detail.setMinimumHeight(line * 4)

    def _style_commit(self):
        if self._plan is None:
            return
        from freqinout.gui.theme import button_style, get_theme
        theme = QApplication.instance().property('fio_active_theme') or get_theme('light')
        style = button_style('primary' if self._plan.action == 'link' else 'warning', theme)
        if self.apply_button.styleSheet() != style:
            self.apply_button.setStyleSheet(style)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in {QEvent.Type.FontChange, QEvent.Type.StyleChange}:
            self._size_inspector()
            if hasattr(self, '_plan'):
                self._style_commit()


class _ActionWorker(QObject):
    finished = Signal(object)

    def __init__(self, db_path, cancel, kind, value):
        super().__init__()
        self.db_path, self.cancel, self.kind, self.value = db_path, cancel, kind, value

    @Slot()
    def run(self):
        worker = self
        class Cancellation:
            def is_set(self):
                return worker.cancel.is_set() or QThread.currentThread().isInterruptionRequested()
        try:
            if Cancellation().is_set():
                raise ValueError('Action cancelled before commit.')
            if self.kind == 'preview':
                row = self.value
                result = prepare_bbs_file_action(self.db_path, action=row.action, artifact_id=row.artifact_id,
                    location_id=row.location_id, source_path=row.path)
                if Cancellation().is_set():
                    raise ValueError('Action preview cancelled.')
            else:
                result = apply_bbs_file_action(self.db_path, self.value, cancel_event=Cancellation())
        except Exception as exc:
            result = str(exc)
        self.finished.emit(result)
