"""One accepted refresh, queued completion, no GUI-owned database connection."""
from concurrent.futures import ThreadPoolExecutor
import weakref

from PySide6.QtCore import QObject, Signal, Qt
from freqinout.core.map_link_refresh import MapLinkRefreshResult, refresh_map_links


class MapLinkRefreshLane(QObject):
    ready = Signal(object)
    _completed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._executor = None
        self._future = None
        self._closed = False
        # Even an already-finished controller future must publish after the
        # caller installs its busy presentation and request context.
        self._completed.connect(self._finish, Qt.QueuedConnection)

    @property
    def busy(self):
        return self._future is not None

    def request(self, request, controller=None):
        if self._closed or self.busy:
            return False
        if controller is not None:
            # No parallel fallback writer when the application owns ingestion.
            try:
                future = controller.submit_map_link_refresh(request)
            except Exception:
                return False
            if future is None:
                return False
        else:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fio-map-ingest")
            future = self._executor.submit(refresh_map_links, request)
        self._future = future
        ref = weakref.ref(self)

        def complete(done):
            lane = ref()
            if lane is None or lane._closed:
                return
            try:
                result = done.result()
                if not isinstance(result, MapLinkRefreshResult):
                    result = MapLinkRefreshResult(error="Link refresh interrupted. Try again.")
            except Exception:
                result = MapLinkRefreshResult(error="Links could not be refreshed. Try again.")
            try:
                lane._completed.emit(result)
            except RuntimeError:
                pass

        future.add_done_callback(complete)
        return True

    def _finish(self, result):
        self._future = None
        if not self._closed:
            self.ready.emit(result)

    def shutdown(self):
        self._closed = True
        if self._future is not None:
            self._future.cancel()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
