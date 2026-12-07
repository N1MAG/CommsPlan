"""UI-owned search state with bounded background reads and latest-only work.

This module has no Qt dependency. All public methods run on one owning thread;
only immutable values and cancellation Events cross into the read lanes.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import threading
import time

from .latest_read_cache import LatestReadCache
from .ops_search import OpsSearchRequest, read_ops_search, read_ops_suggestions


@dataclass(frozen=True)
class OpsSearchEvent:
    kind: str
    generation: int
    value: object = None
    error: str = ""


class OpsSearchSession:
    CACHE_SECONDS = 15.0

    def __init__(self, path, *, suggestions_reader=read_ops_suggestions, search_reader=read_ops_search):
        self.path = path
        self.draft = ""
        self.applied: OpsSearchRequest | None = None
        self.active = True
        self.closed = False
        self.generation = 0
        self.draft_generation = 0
        self._suggestions_reader = suggestions_reader
        self._search_reader = search_reader
        self._lookup = LatestReadCache("fio-ops-search-lookup")
        self._results = LatestReadCache("fio-ops-search-results")
        self._lookup_job = self._result_job = None
        self._lookup_cancel = threading.Event()
        self._result_cancel = threading.Event()
        self._lookups = OrderedDict()
        self._publications = OrderedDict()
        self._events = []

    @property
    def dirty(self):
        return OpsSearchRequest(self.draft).text != (self.applied.text if self.applied else "")

    @property
    def pending(self):
        return self._lookup_job is not None or self._result_job is not None or bool(self._events)

    @property
    def searching(self):
        return self._result_job is not None

    def edit(self, text):
        self.draft = str(text or "")[:120]
        self.draft_generation += 1
        self._lookup_cancel.set()
        self._lookup.invalidate()
        self._lookup_job = None
        self._events = [event for event in self._events if event.kind != "suggestions"]

    def suggest(self, extras=()):
        if not self.active or self.closed or not self.draft.strip():
            return
        text = self.draft.strip()
        extras = tuple(extras)
        key = (text.casefold(), extras)
        token = self.draft_generation
        signature = (token, key)
        if self._lookup_job is not None and self._lookup_job[0] == signature:
            return
        self._events = [event for event in self._events if event.kind != "suggestions"]
        cached = self._cached(self._lookups, key)
        if cached is not None:
            self._lookup_cancel.set()
            self._lookup.invalidate()
            self._lookup_job = None
            self._events.append(OpsSearchEvent("suggestions", token, cached))
            return
        self._lookup_cancel.set()
        cancel = self._lookup_cancel = threading.Event()
        signature = (token, key)
        reader = lambda: self._suggestions_reader(self.path, text, extras, cancel)
        self._lookup_job = (signature, key, reader)
        self._lookup.read(signature, lambda: reader)

    def submit(self, request, extras=(), sop=None, *, revision=0, force=False):
        if not self.active or self.closed:
            return False
        extras = tuple(extras)
        key = (request.signature, extras, revision)
        if not force and self._result_job is not None and self._result_job[1] == key:
            return False
        self.generation += 1
        self.applied = request
        self._result_cancel.set()
        self._results.invalidate()
        self._result_job = None
        self._events = [event for event in self._events if event.kind != "results"]
        self._lookup_cancel.set()
        self._lookup.invalidate()
        self._lookup_job = None
        self._events = [event for event in self._events if event.kind != "suggestions"]
        cached = None if force else self._cached(self._publications, key)
        if cached is not None:
            self._events.append(OpsSearchEvent("results", self.generation, cached))
            return True
        cancel = self._result_cancel = threading.Event()
        signature = (self.generation, key)
        reader = lambda: self._search_reader(self.path, request, extras, cancel, sop)
        self._result_job = (signature, key, reader)
        self._results.read(signature, lambda: reader)
        return True

    def poll(self):
        if self.closed or not self.active:
            return ()
        for kind, cache, name, values, bound in (
            ("suggestions", self._lookup, "_lookup_job", self._lookups, 64),
            ("results", self._results, "_result_job", self._publications, 16),
        ):
            job = getattr(self, name)
            if job is None:
                continue
            signature, key, reader = job
            value = cache.read(signature, lambda: reader)
            if value is None and not cache.failed:
                continue
            setattr(self, name, None)
            if cache.failed:
                self._events.append(OpsSearchEvent(kind, signature[0], error="Search unavailable or exceeded its time budget. Refine the filters and retry."))
            else:
                values[key] = (time.monotonic(), value)
                values.move_to_end(key)
                while len(values) > bound:
                    values.popitem(last=False)
                self._events.append(OpsSearchEvent(kind, signature[0], value))
        events, self._events = tuple(self._events), []
        return events

    def clear(self):
        self.generation += 1
        self.applied = None
        self.edit("")
        self._result_cancel.set()
        self._results.invalidate()
        self._result_job = None
        self._events.clear()

    def invalidate(self):
        # Source/index updates must fence running reads as well as warm values.
        self.generation += 1
        self.draft_generation += 1
        self._lookup_cancel.set()
        self._result_cancel.set()
        self._lookup.invalidate()
        self._results.invalidate()
        self._lookup_job = self._result_job = None
        self._events.clear()
        self._lookups.clear()
        self._publications.clear()

    def set_active(self, active):
        self.active = bool(active)
        if not self.active:
            self.generation += 1
            self.draft_generation += 1
            self._lookup_cancel.set()
            self._result_cancel.set()
            self._lookup.invalidate()
            self._results.invalidate()
            self._lookup_job = self._result_job = None
            self._events.clear()

    def close(self):
        self.set_active(False)
        self.closed = True
        self._lookup.close()
        self._results.close()
        self.invalidate()

    def _cached(self, cache, key):
        entry = cache.get(key)
        if entry is None:
            return None
        checked, value = entry
        if time.monotonic() - checked >= self.CACHE_SECONDS:
            del cache[key]
            return None
        cache.move_to_end(key)
        return value
