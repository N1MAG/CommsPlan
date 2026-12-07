"""Keep the GUI's Qt thread wrapper alive for the application lifetime."""
from PySide6.QtCore import QCoreApplication, QEvent, QThread
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid


def retain_application_thread(app=None):
    """Anchor the adopted GUI thread before starting asynchronous Qt work.

    Retaining QApplication alone is insufficient on the supported PySide build:
    a short-lived GUI-thread wrapper can leave Qt's later plugin initialization
    with an invalid thread. Keep the wrapper on its application owner, without
    changing C++ ownership, moving threads, or disabling garbage collection.
    """
    app = app if app is not None else QCoreApplication.instance()
    if app is None:
        raise RuntimeError('Create the Qt application before retaining its GUI thread.')
    thread = getattr(app, '_commsplan_gui_thread', None)
    if thread is None or not isValid(thread):
        thread = app.thread()
        if QThread.currentThread() != thread:
            raise RuntimeError('Retain the application thread from the GUI thread.')
        app._commsplan_gui_thread = thread
    return thread


class ShutdownAwareApplication(QApplication):
    """Route application Quit without a Python filter on every widget event."""

    def set_shutdown_owner(self, window):
        import weakref
        self._commsplan_shutdown_owner = weakref.ref(window)

    def event(self, event):
        if event.type() == QEvent.Quit:
            reference = getattr(self, '_commsplan_shutdown_owner', None)
            window = reference() if reference is not None else None
            if window is not None and isValid(window) and not getattr(window, '_allow_final_close', False):
                window.close()
                return True
        return super().event(event)
