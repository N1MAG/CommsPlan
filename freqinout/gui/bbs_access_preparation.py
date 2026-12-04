"""Lifecycle-safe worker handoff. Receivers coalesce and fence their own revisions."""
import weakref
from PySide6.QtCore import QThread, Signal, Slot
from shiboken6 import isValid
from freqinout.core.bbs_access_policy import load_access_lookup
from freqinout.core.bbs_access_presentation import prepare_access_view

_PREPARATION_JOBS = set()


def live_bbs_access_jobs():
    """GUI-thread shutdown snapshot, including detached explicit policy saves."""
    from freqinout.gui.bbs_access_editor import _ROSTER_JOBS
    from freqinout.gui.bbs_named_policy_manager import _POLICY_JOBS
    from freqinout.gui.bbs_file_review import live_bbs_review_jobs
    from freqinout.gui.bbs_rule_preparation import live_rule_jobs
    return tuple(_PREPARATION_JOBS) + tuple(_ROSTER_JOBS) + tuple(_POLICY_JOBS) + live_bbs_review_jobs() + live_rule_jobs()


class AccessPreparationJob(QThread):
    ready = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, receiver, revision, snapshot, policy, *, db_path=None, pairs=None, roles=None, resolve=False, members=None):
        super().__init__()
        self._receiver = weakref.ref(receiver)
        self.revision, self.snapshot, self.policy = revision, snapshot, policy
        self.db_path, self.pairs, self.roles, self.resolve, self.members = db_path, pairs, roles, resolve, members
        self.ready.connect(self._dispatch)
        self.failed.connect(self._failure)
        self.finished.connect(self._release)

    def run(self):
        try:
            snapshot = self.snapshot if self.snapshot is not None else load_access_lookup(self.db_path)
            result = prepare_access_view(snapshot, self.policy, pairs=self.pairs, roles=self.roles, resolve=self.resolve, members=self.members)
            self.ready.emit(self.revision, dict(snapshot=snapshot, view=result))
        except Exception as exc:
            self.failed.emit(self.revision, str(exc))

    @Slot(int, object)
    def _dispatch(self, revision, result):
        receiver = self._receiver()
        if receiver is not None and isValid(receiver):
            receiver._preparation_ready(revision, result)

    @Slot(int, str)
    def _failure(self, revision, error):
        receiver = self._receiver()
        if receiver is not None and isValid(receiver):
            receiver._preparation_failed(revision, error)

    @Slot()
    def _release(self):
        _PREPARATION_JOBS.discard(self)
        receiver = self._receiver()
        if receiver is not None and isValid(receiver):
            receiver._preparation_finished(self)
        self.deleteLater()

    def launch(self):
        _PREPARATION_JOBS.add(self)
        self.start()
