"""GUI publication owner: one serial Today reader and one latest intent.

Display/inspection never calls a radio, scheduler command or configuration writer.
Worker results are collected by the owner's Qt timer, not worker-owned QObjects.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import time

from PySide6.QtCore import QObject, QTimer, Signal

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.core.today_agenda import TodayReader, instant
from freqinout.core.schedule_configuration_cache import ConfigurationChanged


class TodayAgendaController(QObject):
    changed = Signal(dict)
    inspectionReady = Signal(dict)

    def __init__(self, config_dir, parent=None, *, reader=None, clock=None, monotonic=None):
        super().__init__(parent)
        self.reader = reader or TodayReader(config_dir)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.monotonic = monotonic or time.monotonic
        self.executor = DaemonSerialExecutor(thread_name_prefix='fio-today')
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.horizon = 'today'
        self.generation = 0
        self.publication = None
        self.state = 'pending'
        self.message = 'Loading commitments…'
        self.closed = False
        self.started = False
        self._future = None
        self._running = None
        self._latest = None
        self._inspection = None
        self._used = False
        self._retry = 0.
        self._failures = 0

    def snapshot(self):
        value = deepcopy(self.publication or dict(items=(), horizon=self.horizon, timezone='UTC'))
        value.update(state=self.state, message=self.message, generation=self.generation, horizon=self.horizon)
        return value

    def _status(self, state, message=''):
        if (self.state, self.message) != (state, message):
            self.state, self.message = state, message
            self.changed.emit(self.snapshot())

    def start(self):
        if self.closed:
            return
        self.started = True
        self.timer.start()
        self.request()

    def request(self, horizon=None, *, force=False):
        if self.closed:
            return
        if horizon is not None and horizon not in {'today', '24h'}:
            raise ValueError('Choose Today or Next 24 hours.')
        if horizon is not None and horizon != self.horizon:
            self.horizon = horizon
            self.generation += 1
            self._inspection = None
            self._status('stale' if self.publication else 'pending', 'Updating the selected horizon…')
        self.started = True
        self.timer.start(100)
        intent = (self.generation, self.horizon, bool(force or self._inspection))
        if self._future is not None:
            self._latest = intent
            return
        self._submit(intent)

    def _submit(self, intent):
        self._running = intent
        self._used = True
        self._future = self.executor.submit(self.reader.load, self.clock(), intent[1], force=intent[2])

    def invalidate(self):
        if self.closed:
            return
        self.generation += 1
        self._inspection = None
        self._retry = 0.
        self._status('stale' if self.publication else 'pending', 'Sources changed; refreshing commitments…')
        self.request(force=True)

    def current(self, row=None):
        pub = self.publication
        if (self.closed or self.state != 'ready' or not pub
                or pub.get('generation') != self.generation
                or pub.get('horizon') != self.horizon
                or instant(pub['valid_until']) <= self.clock()):
            return False
        return row is None or any(item['id'] == row.get('id') and item['revision'] == row.get('revision')
                                  for item in pub['items'])

    def inspect(self, row):
        """Explicit intent; refresh/prove the source before returning a cached route."""
        if not self.current(row):
            self._status('stale', 'This commitment changed or expired; refresh before opening it.')
            self.request(force=True)
            return
        self.generation += 1
        self._inspection = (row['id'], row['revision'], deepcopy(self.publication.get('profile_identity')))
        self._status('pending', 'Checking the selected source…')
        self.request(force=True)

    def tick(self):
        if self.closed or not self.started:
            return
        if self.publication and instant(self.publication['valid_until']) <= self.clock() and self.state == 'ready':
            self._status('stale', 'Refreshing commitments…')
        if self._future is not None and self._future.done():
            future, intent = self._future, self._running
            self._future = self._running = None
            try:
                value = future.result()
            except Exception as exc:
                if intent[0] == self.generation:
                    self._failures += 1
                    self._retry = self.monotonic() + min(60, 5 * 2 ** min(4, self._failures - 1))
                    self._inspection = None
                    reason = str(exc) if isinstance(exc, (ValueError, ConfigurationChanged)) else 'Commitments could not be refreshed.'
                    self._status('stale' if isinstance(exc, ConfigurationChanged) else 'error', reason + ' Saved work is unchanged; use Refresh to retry.')
            else:
                if intent[:2] == (self.generation, self.horizon):
                    self._failures = 0
                    self._retry = 0.
                    value = deepcopy(value)
                    value['generation'] = self.generation
                    self.publication = value
                    self.state, self.message = 'ready', ''
                    self.changed.emit(self.snapshot())
                    if self._inspection:
                        ident, revision, profile = self._inspection
                        self._inspection = None
                        selected = next((row for row in value['items'] if (row['id'], row['revision']) == (ident, revision)), None)
                        if selected is not None and value.get('profile_identity') == profile and self.current(selected):
                            self.inspectionReady.emit(deepcopy(selected))
                        else:
                            self.message = 'The selected source changed. Review the updated commitment before opening it.'
                            self.changed.emit(self.snapshot())
            if self._latest:
                latest, self._latest = self._latest, None
                if latest[0] == self.generation:
                    self._submit(latest)
        if self._future is None:
            self.timer.setInterval(1000)
            if self.monotonic() >= self._retry and not self.current():
                self.request()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.generation += 1
        self.timer.stop()
        self._latest = self._inspection = None
        # Reader connections are created/closed on the same worker. Never wait
        # on the GUI thread or cancel the queued cleanup behind an in-flight read.
        if self._used:
            self.executor.submit(self.reader.close)
        self.executor.shutdown(wait=False, cancel_futures=False)
        self.publication = None

    def is_stopped(self):
        return self.closed and not self.executor.thread_alive
