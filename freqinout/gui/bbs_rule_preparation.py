"""Serial rule/draft writes with app-owned lifetime and cached UI results."""
from collections import deque
from copy import deepcopy
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication
from freqinout.core import bbs_rule_workspace as store

_QUEUES = {}


def live_rule_jobs():
    return tuple(id(queue) for queue in _QUEUES.values() if queue.busy)


class _Worker(QObject):
    finished = Signal(object)

    def __init__(self, db_path, operation, args):
        super().__init__()
        self.db_path, self.operation, self.args = db_path, operation, args
        self.return_thread = QApplication.instance().thread()

    @Slot()
    def run(self):
        try:
            getattr(store, self.operation)(self.db_path, **self.args)
            result = dict(ok=True, workspace=store.load_rule_workspace(self.db_path))
        except Exception as error:
            result = dict(ok=False, error=str(error), conflict=isinstance(error, store.RuleConflict))
            if result['conflict']:
                try:
                    result['workspace'] = store.load_rule_workspace(self.db_path)
                except Exception:
                    pass
        # Retire Python-owned QObjects on the application thread. Destroying
        # them in QThread's deferred-delete pass can invert Qt's connection
        # mutex with the GIL while the GUI reapplies its shared stylesheet.
        self.moveToThread(self.return_thread)
        self.finished.emit(result)


class RuleWorkspaceQueue(QObject):
    result = Signal(str, object, object)

    def __init__(self, db_path):
        super().__init__(QApplication.instance())
        self.db_path = db_path
        self.pending = deque()
        self.thread = self.worker = None
        self.current = None
        self.closing = False
        _QUEUES[id(self)] = self

    @property
    def busy(self):
        return self.thread is not None or bool(self.pending)

    def submit(self, operation, **args):
        args = deepcopy(args)
        if operation == 'save_rule_draft' and self.pending:
            previous_op, previous = self.pending[-1]
            if previous_op == operation and previous['rule_id'] == args['rule_id']:
                self.pending[-1] = (operation, args)
                return
        self.pending.append((operation, args))
        self._start()

    def close(self):
        self.closing = True
        if not self.busy:
            _QUEUES.pop(id(self), None)
            self.deleteLater()

    def _start(self):
        if self.thread is not None or not self.pending:
            return
        self.current = self.pending.popleft()
        operation, args = self.current
        self.thread = QThread()
        self.thread.setObjectName('bbs-rule:' + str(id(self.thread)))
        self.worker = _Worker(self.db_path, operation, args)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.finished.connect(self._ready)
        self.worker.finished.connect(self.thread.quit)
        self.worker.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self._finished)
        self.thread.start()

    @Slot(object)
    def _ready(self, payload):
        self.result.emit(self.current[0], self.current[1], payload)

    @Slot()
    def _finished(self):
        if not self.thread.wait(0):
            QTimer.singleShot(5, self._finished)
            return
        self.thread.deleteLater()
        self.thread = self.worker = None
        self.current = None
        self._start()
        if self.closing and not self.busy:
            self.close()
