"""GUI-owned retirement for one-shot QObject workers on real Qt threads.

Deleting Python-backed workers on their background thread can invert Qt's
connection mutex and Python's GIL against normal GUI updates. Keep execution
off the GUI, return affinity after run() returns, then delete only after native
thread exit. Window destruction cannot discard an outstanding operation.
"""
from __future__ import annotations

import logging
from itertools import count

from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, Qt, Slot
from shiboken6 import isValid

_jobs = {}
_sequence = count(1)
log = logging.getLogger(__name__)


class _WorkerRetirement(QObject):
    def __init__(self, thread, worker, app):
        super().__init__(app)
        self.worker, self.job_thread = worker, thread
        self.key = next(_sequence)
        thread.setParent(self)
        thread.setObjectName(f"{type(worker).__name__}-{self.key}")
        thread.started.connect(self.execute, Qt.DirectConnection)
        thread.finished.connect(self.reap, Qt.QueuedConnection)
        _jobs[self.key] = self

    @Slot()
    def execute(self):
        try:
            self.worker.run()
        except Exception:
            # Existing workers own their error/result contract. Still retire a
            # broken worker rather than leave a native thread running forever.
            log.exception("Unexpected one-shot worker failure: %s", type(self.worker).__name__)
        finally:
            self.worker.moveToThread(self.thread())
            self.job_thread.quit()

    @Slot()
    def reap(self):
        # finished is emitted before native thread-local cleanup completes.
        # A nonblocking wait is essential: the GUI must not hold the GIL while
        # waiting on Python-backed QObject destruction on another thread.
        if not self.job_thread.wait(0):
            QTimer.singleShot(10, self, self.reap)
            return
        worker, thread = self.worker, self.job_thread
        worker.deleteLater()
        thread.deleteLater()
        _jobs.pop(self.key, None)
        self.deleteLater()


def manage_worker_lifetime(thread: QThread, worker: QObject):
    """Wire a parentless one-shot worker after moveToThread, before start.

    The caller wires only result delivery (queued to a QObject receiver). It
    must not also start run(), delete the worker or delete the thread itself.
    Cancellation and operation authority remain the caller/worker's contract.
    """
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError("Manage worker lifetimes on the GUI thread")
    if thread.isRunning() or worker.thread() != thread or worker.parent() is not None:
        raise RuntimeError("Worker must be parentless, moved and not started")
    return _WorkerRetirement(thread, worker, app)


def live_retiring_threads():
    """GUI-thread shutdown snapshot, including owners that have been closed."""
    return tuple(job.job_thread for job in tuple(_jobs.values())
                 if isValid(job) and isValid(job.job_thread))
