"""Cached worker preparation for the read-only BBS location access inspector."""
from copy import deepcopy
from PySide6.QtCore import QObject, QEvent
from shiboken6 import isValid
from freqinout.gui.bbs_access_preparation import AccessPreparationJob
from freqinout.gui.bbs_access_lookup import _EMPTY_SNAPSHOT


class AccessSummaryController(QObject):
    def __init__(self, host, groups, callsigns, db_path):
        super().__init__(host)
        self.host, self.groups, self.callsigns, self.db_path = host, groups, callsigns, db_path
        self._snapshot = None
        self._job = None
        self._pending = False
        self._revision = self._cache_epoch = 0
        self._key = None
        self._policy, self._members = {}, ()
        self._read_error = ''
        host.installEventFilter(self)

    def set_policy(self, policy, members):
        key = (policy, tuple(members))
        if key == self._key:
            return
        self._key = deepcopy(key)
        self._policy, self._members = self._key
        self._revision += 1
        self._pending = True
        # Remove old identity text immediately; never leave another location's
        # people visible while the next worker result is being prepared.
        self.groups.setToolTip('')
        self.groups.set_prepared((), title='Groups and roles', status='Preparing membership…')
        self.callsigns.set_prepared((), '', '')
        self._start()

    def invalidate(self):
        self._cache_epoch += 1
        self._snapshot = None
        self._read_error = ''
        self._revision += 1
        self._pending = self._key is not None
        self._start()

    def clear(self):
        self._revision += 1
        self._pending = False
        self._key = None
        self.groups.setToolTip('')
        self.groups.set_prepared((), title='')
        self.callsigns.set_prepared((), '', '')

    def eventFilter(self, watched, event):
        if watched is self.host:
            if event.type() == QEvent.Hide:
                self._revision += 1
                self._pending = self._key is not None
            elif event.type() == QEvent.Show:
                self._start()
        return False

    def _start(self):
        if self._job is not None or not self._pending or not self.host.isVisible():
            return
        self._pending = False
        self._job = AccessPreparationJob(self, self._revision, self._snapshot, deepcopy(self._policy),
                                         db_path=self.db_path, members=self._members)
        self._job.cache_epoch = self._cache_epoch
        self._job.launch()

    def _preparation_ready(self, revision, result):
        if not self.host.isVisible() or self._job.cache_epoch != self._cache_epoch:
            return
        self._snapshot = result['snapshot']
        if self._job.snapshot is None:
            self._read_error = ''
        if revision != self._revision:
            return
        view = result['view']
        group_rows, role_rows = tuple(view['groups']), tuple(view.get('roles', ()))
        rows = group_rows + role_rows
        title = 'No groups or roles assigned'
        if role_rows:
            group_count = f"{len(group_rows)} {'group' if len(group_rows) == 1 else 'groups'}"
            role_count = f"{len(role_rows)} {'role' if len(role_rows) == 1 else 'roles'}"
            title = f'Groups and roles · {group_count} · {role_count}'
        elif group_rows:
            title = 'Groups'
        status = ''
        if rows and self._read_error:
            status = 'HF Operator roster unavailable. Saved reviewed access is retained.'
        elif any(not row.get('available', True) for row in rows):
            status = 'Saved reviewed access is retained for unavailable selections.'
        self.groups.set_prepared(rows, title=title, status=status)
        self.callsigns.set_prepared(**view['resolved'])
        self.groups.setToolTip(self._read_error)

    def _preparation_failed(self, revision, error):
        if (self._job.cache_epoch != self._cache_epoch or revision != self._revision
                or not self.host.isVisible()):
            return
        was_read = self._job.snapshot is None
        if was_read:
            self._snapshot = _EMPTY_SNAPSHOT
            self._read_error = error or 'HF Operator roster unavailable'
            self._pending = True
        else:
            self.groups.set_prepared((), title='Groups and roles', status='Could not prepare membership.')
            self.groups.setToolTip(error)

    def _preparation_finished(self, job):
        if job is self._job:
            self._job = None
            if isValid(self.host):
                self._start()
