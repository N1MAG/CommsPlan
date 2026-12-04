"""One selected Local NCS source detail, loaded off the GUI thread."""
from PySide6.QtCore import QObject, QThread, Slot, QEvent, QTimer
from freqinout.gui.local_report_history_tab import _ReportDetailWorker

_ACTIVE_READERS = set()


def live_local_ncs_jobs():
    """Parentless workers must participate in the application's graceful close."""
    from freqinout.gui.local_ncs_tab import _ACTIVE_REPORT_THREADS
    from freqinout.gui.local_report_history_tab import _ACTIVE_DETAIL_THREADS
    return tuple({pair[0] for pair in tuple(_ACTIVE_READERS) + tuple(_ACTIVE_REPORT_THREADS) + tuple(_ACTIVE_DETAIL_THREADS)})


class LocalNcsReader(QObject):
    def __init__(self, tab):
        super().__init__(tab)
        self.tab = tab
        self.generation = 0
        self.pending = None
        self.cache = None
        self.threads = set()
        tab.installEventFilter(self)
        tab.reader_page.installEventFilter(self)

    def text(self, msg):
        metadata = msg.entities.get('local_ncs', {})
        key = (msg.message_id, msg.intelligence.get('items_v1', {}).get('parent_revision', ''), str(self.tab._db_path()))
        if self.cache and self.cache[0] == key:
            return self.cache[1]
        try:
            report_id = int(metadata.get('report_id') or 0)
        except (ValueError, TypeError, OverflowError, AttributeError):
            report_id = 0
        if report_id <= 0:
            return 'Local NCS report identity is unavailable. Refresh Inbox.'
        if self.pending and self.pending[1] == key:
            return None
        self.generation += 1
        self.pending = (self.generation, key, msg)
        self.start_pending()
        return None

    def start_pending(self):
        if self.threads or not self.pending or getattr(self.tab, '_is_shutting_down', False):
            return
        generation, key, msg = self.pending
        metadata = msg.entities['local_ncs']
        thread = QThread()
        worker = _ReportDetailWorker(int(metadata['report_id']), generation, key[2])
        pair = (thread, worker)
        self.threads.add(pair)
        _ACTIVE_READERS.add(pair)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self.received)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(lambda: _ACTIVE_READERS.discard(pair))
        thread.finished.connect(self.thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    @Slot()
    def thread_finished(self):
        sender = self.sender()
        pair = next((p for p in self.threads if p[0] is sender), None)
        if pair:
            self.threads.discard(pair)
            self.tab._retain_finished_worker_refs(*pair)
        if self.pending:
            QTimer.singleShot(0, self.start_pending)

    @Slot(int, object, str)
    def received(self, generation, row, error):
        if not self.pending or generation != self.pending[0]:
            return
        _, key, msg = self.pending
        self.pending = None
        if (error or not isinstance(row, dict) or row.get('source_app') != 'Local NCS'
                or str(row.get('source_kind') or '').strip().lower() == 'intelligence_entry'):
            text = 'Local NCS source is unavailable. Return to Inbox and refresh.'
        else:
            text = '\n\n'.join(str(row.get(k) or '').strip() for k in ('subject', 'body') if row.get(k))
            if row.get('_body_truncated'):
                text += '\n\nDisplay limit reached; the saved source has additional text.'
        self.cache = (key, text)
        self.render_cached()

    def eventFilter(self, watched, event):
        if watched in (self.tab, self.tab.reader_page) and event.type() == QEvent.Show:
            QTimer.singleShot(0, self.render_cached)
        return super().eventFilter(watched, event)

    def render_cached(self):
        if not self.cache:
            return
        key, _ = self.cache
        current = self.tab._reader_current_row()
        payload = getattr(current, 'payload', None)
        if (getattr(self.tab, '_reader_open', False) and getattr(payload, 'message_id', '') == key[0]
                and str(self.tab._db_path()) == key[2]
                and self.tab.reader_page.isVisible() and not getattr(self.tab, '_is_shutting_down', False)):
            position = self.tab.viewer.verticalScrollBar().value()
            self.tab._load_projected_content(payload)
            self.tab.viewer.verticalScrollBar().setValue(position)
