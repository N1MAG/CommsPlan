"""Bounded GUI delivery for Python workers without touching Qt from a worker.

A close flag plus weak QObject reference cannot protect an emit against concurrent
C++ deletion on the GUI thread. Workers enqueue Python values only. The GUI owns
receiver lookup, signal delivery, cancellation and all QObject lifetimes.
"""
from __future__ import annotations

from queue import Queue, Empty
import threading
import weakref

from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer
from shiboken6 import isValid

_dispatcher = None
_widget_lifetimes = {}


def retain_widget_until_destroyed(widget):
    """Keep Python GC from finalizing an open/deferred-delete GUI on a worker.

    Qt owns deletion through parent ownership or WA_DeleteOnClose. The destroyed
    notification removes this last Python root on the GUI thread. A worker's
    allocations can otherwise trigger cyclic GC of a closed dialog's signals.
    """
    app=QCoreApplication.instance()
    if app is None or QThread.currentThread()!=app.thread():
        raise RuntimeError('Register dialog lifetime on the GUI thread')
    key=id(widget)
    _widget_lifetimes[key]=widget
    widget.destroyed.connect(lambda _object=None, key=key: _widget_lifetimes.pop(key,None))


class _GuiCompletions(QObject):
    def __init__(self, app):
        super().__init__(app)
        self.results = Queue()
        self.pending = {}
        self.sequence = 0
        self.timer = QTimer(self)
        self.timer.setInterval(20)
        self.timer.timeout.connect(self.drain)

    def register(self, owner, callback):
        self.drain()
        if len(self.pending)>=256:
            raise RuntimeError('Too many outstanding review tasks; wait for completion')
        self.sequence += 1
        token = self.sequence
        cancelled = threading.Event()
        self.pending[token] = (weakref.ref(owner), callback, cancelled)
        self.timer.start()
        return token, cancelled

    def cancel_owner(self, owner):
        for token, (reference, callback, cancelled) in tuple(self.pending.items()):
            if reference() is owner:
                cancelled.set()
                self.pending.pop(token,None)
        self.drain()

    def drain(self):
        for _ in range(100):
            try:
                token, values = self.results.get_nowait()
            except Empty:
                break
            registration = self.pending.pop(token,None)
            if registration is None:
                continue
            reference, callback, cancelled = registration
            owner = reference()
            if not cancelled.is_set() and owner is not None and isValid(owner) and not getattr(owner,'_closed',False):
                getattr(owner,callback)(*values)
        if not self.pending:
            self.timer.stop()


def _gui_dispatcher():
    global _dispatcher
    app=QCoreApplication.instance()
    if app is None or QThread.currentThread()!=app.thread():
        raise RuntimeError('Register review work on the GUI thread')
    if _dispatcher is None or not isValid(_dispatcher):
        _dispatcher=_GuiCompletions(app)
    return _dispatcher


def deliver_future(owner, future, kind, generation, *, callback='_publish_completion'):
    dispatcher=_gui_dispatcher()
    token,cancelled=dispatcher.register(owner,callback)
    _attach_future(dispatcher.results,token,cancelled,future,kind,generation)


def _attach_future(queue,token,cancelled,future,kind,generation):
    # Deliberately capture no QObject, bound Qt method, or owner in this closure.
    def done(result):
        if cancelled.is_set(): return
        try:
            value,error=result.result(),None
        except Exception as exc:
            value,error=None,exc
        if not cancelled.is_set():
            queue.put((token,(kind,generation,value,error)))
    future.add_done_callback(done)


def submit_gui_work(owner, executor, function, args, kwargs, kind, generation):
    """Reserve delivery capacity before starting any authorized write/read."""
    dispatcher=_gui_dispatcher()
    try:
        token,cancelled=dispatcher.register(owner,'_publish_completion')
    except RuntimeError as exc:
        owner._publish_completion(kind,generation,None,exc)
        return
    try:
        future=executor.submit(function,*args,**kwargs)
    except RuntimeError as exc:
        cancelled.set()
        dispatcher.pending.pop(token,None)
        owner._publish_completion(kind,generation,None,exc)
        return
    _attach_future(dispatcher.results,token,cancelled,future,kind,generation)


def cancel_gui_completions(owner):
    if _dispatcher is not None and isValid(_dispatcher):
        _dispatcher.cancel_owner(owner)
