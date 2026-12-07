"""HF roster batch workflow. GUI only stages choices and publishes worker values."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView,
                              QLabel, QPushButton, QScrollArea, QTableWidget,
                              QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget)

from freqinout.gui.current_page_stack import CurrentPageStack
from freqinout.gui.operator_bulk_form import BulkOperatorForm
from freqinout.gui.operator_configuration_job import OperatorConfigurationJob
from freqinout.gui.theme import active_app_theme, button_style


class OperatorBulkDialog(QDialog):
    applied = Signal(object)

    def __init__(self, db_path, callsigns, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Edit selected operators')
        self.db_path = str(db_path)
        self.callsigns = tuple(callsigns)
        self.context = None
        self.form = None
        self.preview = None
        self._presentation = ()
        self._page = 0
        self._job = None
        self._action = ''
        self._closed = False
        self._generation = 0
        outer = QVBoxLayout(self)
        self.heading = QLabel(f'{len(callsigns)} selected operators')
        self.heading.setWordWrap(True)
        outer.addWidget(self.heading)
        self.status = QLabel('Loading selected operators…')
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.pages = CurrentPageStack()
        self.form_scroll = QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.form_scroll.setWidget(QWidget())
        self.pages.addWidget(self.form_scroll)
        self.review_page = QWidget()
        review_layout = QVBoxLayout(self.review_page)
        review_layout.setContentsMargins(0, 0, 0, 0)
        self.impact = QLabel()
        self.impact.setWordWrap(True)
        review_layout.addWidget(self.impact)
        self.table = QTableWidget(0, 2)
        self.table.setAccessibleName('Reviewed operator changes')
        self.table.setHorizontalHeaderLabels(('Operator', 'Before → after'))
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setWordWrap(True)
        review_layout.addWidget(self.table, 1)
        paging = QHBoxLayout()
        self.previous_button = QPushButton('Previous')
        self.next_button = QPushButton('Next')
        self.page_label = QLabel()
        self.previous_button.setAutoDefault(False)
        self.next_button.setAutoDefault(False)
        self.previous_button.clicked.connect(lambda: self._show_page(self._page-1))
        self.next_button.clicked.connect(lambda: self._show_page(self._page+1))
        paging.addWidget(self.previous_button)
        paging.addWidget(self.page_label)
        paging.addWidget(self.next_button)
        paging.addStretch()
        review_layout.addLayout(paging)
        self.review_detail = QTextBrowser()
        self.review_detail.setAccessibleName('Complete before and after values for selected operator')
        review_layout.addWidget(self.review_detail, 1)
        self.table.currentCellChanged.connect(self._show_row_detail)
        self.pages.addWidget(self.review_page)
        outer.addWidget(self.pages, 1)
        note = QLabel('Only checked fields change. Callsigns, individual details and received history stay intact.')
        note.setWordWrap(True)
        outer.addWidget(note)
        actions = QHBoxLayout()
        self.reload_button = QPushButton('Reload selection')
        self.back_button = QPushButton('Back to changes')
        self.cancel_button = QPushButton('Cancel')
        self.review_button = QPushButton('Review changes…')
        self.apply_button = QPushButton('Apply changes')
        for button in (self.reload_button, self.back_button, self.cancel_button, self.review_button, self.apply_button):
            button.setAutoDefault(False)
        self.review_button.setStyleSheet(button_style('eligible_primary', active_app_theme()))
        self.apply_button.setStyleSheet(button_style('eligible_primary', active_app_theme()))
        actions.addWidget(self.reload_button)
        actions.addWidget(self.back_button)
        actions.addStretch()
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.review_button)
        actions.addWidget(self.apply_button)
        outer.addLayout(actions)
        self.reload_button.clicked.connect(self._load)
        self.back_button.clicked.connect(self._back)
        self.cancel_button.clicked.connect(self.reject)
        self.review_button.clicked.connect(self._review)
        self.apply_button.clicked.connect(self._apply)
        self.resize(760, 640)
        self._sync()
        self._load()

    def _start(self, action, payload):
        if self._job is not None or self._closed:
            return
        self._generation += 1
        self._action = action
        job = OperatorConfigurationJob(self.db_path, payload, action='operator_bulk_'+action)
        self._job = job
        job.result_ready.connect(self._completed)
        self._sync()
        job.start()

    def _load(self):
        self._reload_draft = self.form.draft() if self.form is not None else None
        self.preview = None
        self.status.setText('Loading selected operators…')
        self._start('load', {'callsigns': self.callsigns})

    def _review(self):
        if not self.form or not self.context:
            return
        try:
            changes = self.form.changes()
            if not changes:
                raise ValueError('Check at least one field to change.')
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        self.status.setText('Preparing before/after review…')
        self._start('preview', {'operators': self.context['operators'], 'changes': changes})

    def _apply(self):
        if self.preview is not None:
            self.status.setText('Applying reviewed changes…')
            # OperatorConfigurationJob owns the one detached worker copy.
            self._start('apply', {'preview': self.preview})

    def _changed(self):
        self.preview = None
        self.status.setText('Changes staged. Review before applying.')
        self._sync()

    def _back(self):
        self.preview = None
        self.pages.setCurrentWidget(self.form_scroll)
        self.status.setText('Changes retained. Review again before applying.')
        self._sync()

    def _completed(self, response):
        if self._closed or self._job is None or response.get('job_token') != self._job.token:
            return
        action = self._action
        self._job = None
        if response.get('error'):
            self.status.setText(str(response['error']))
            self.preview = None
            self.pages.setCurrentWidget(self.form_scroll)
        elif action == 'load':
            self.context = response['context']
            old = self.form_scroll.takeWidget()
            if old is not None:
                old.deleteLater()
            self.form = BulkOperatorForm(self.context)
            self.form.group_add.setAutoDefault(False)
            if self._reload_draft is not None:
                self.form.restore_draft(self._reload_draft)
            self.form.changed.connect(self._changed)
            self.form_scroll.setWidget(self.form)
            self.pages.setCurrentWidget(self.form_scroll)
            self.status.setText('Check only the fields you want to change. Mixed values are left unchanged unless checked.')
        elif action == 'preview':
            self.preview = response['preview']
            self._presentation = response['presentation']
            self._show_review()
        else:
            self.status.setText(f"Updated {response['result']['changed_count']} operators.")
            self.applied.emit(response['result'])
            self._closed = True
            self.accept()
            return
        self._sync()

    def _show_review(self):
        preview = self.preview
        self._show_page(0)
        self.impact.setText(f"{preview['changed_count']} of {preview['selected_count']} operators will change. "
                           f"Trust changes: {preview['trust_changed']}. Roster association changes: {preview['associations_changed']}.\n"
                           'Trust, role and groups can affect SOP authority, trusted-report classification and future access lookups. '
                           'Saved BBS access snapshots change only after an explicit refresh, review and save.')
        self.status.setText('Review changes before applying. Select a row for complete values. Nothing has been saved.')
        self.pages.setCurrentWidget(self.review_page)

    def _show_page(self, page):
        if not self._presentation:
            return
        self._page = max(0, min(page, (len(self._presentation)-1)//100))
        start = self._page*100
        rows = self._presentation[start:start+100]
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(rows))
            for index, (call, summary, _detail) in enumerate(rows):
                self.table.setItem(index, 0, QTableWidgetItem(call))
                self.table.setItem(index, 1, QTableWidgetItem(summary))
            self.table.resizeRowsToContents()
        finally:
            self.table.setUpdatesEnabled(True)
            self.table.blockSignals(False)
        self.page_label.setText(f'{start+1}–{start+len(rows)} of {len(self._presentation)}')
        self.previous_button.setEnabled(self._page>0)
        self.next_button.setEnabled(start+len(rows)<len(self._presentation))
        self.table.setCurrentCell(0, 0)
        self._show_row_detail()

    def _show_row_detail(self, *_):
        index = self._page*100 + self.table.currentRow()
        if self.table.currentRow()>=0 and 0<=index<len(self._presentation):
            call, _summary, detail = self._presentation[index]
            self.review_detail.setPlainText(call+'\n\n'+detail)

    def _sync(self):
        busy = self._job is not None
        reviewing = self.preview is not None
        self.pages.setEnabled(not busy)
        self.reload_button.setEnabled(not busy)
        self.back_button.setVisible(reviewing)
        self.back_button.setEnabled(not busy)
        self.review_button.setVisible(not reviewing)
        self.review_button.setEnabled(not busy and self.form is not None)
        self.apply_button.setVisible(reviewing)
        self.apply_button.setEnabled(not busy and bool(self.preview and self.preview['changed_count']))
        self.cancel_button.setEnabled(not busy or self._action != 'apply')

    def reject(self):
        if self._job is not None and self._action == 'apply':
            return
        self._closed = True
        super().reject()

    def closeEvent(self, event):
        if self._job is not None and self._action == 'apply':
            event.ignore()
            return
        self._closed = True
        super().closeEvent(event)
