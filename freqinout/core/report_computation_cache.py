"""Bounded, detached pure-computation reuse for one report worker operation.

No database reads or authorization results belong here. Context-local ownership
keeps concurrent requests separate and releases source material on every exit.
"""
from __future__ import annotations
from collections import OrderedDict
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
import hashlib
import json
import inspect

_CURRENT = ContextVar('report_computation_cache', default=None)
_MAX_BYTES = 8 * 1024 * 1024
_MAX_ENTRIES = 8192


def _key_value(value):
    if type(value) in (str, int, float, bool, type(None)):
        return (type(value).__name__, value)
    if type(value) is dict and all(type(key) is str for key in value):
        return ('dict', tuple((key, _key_value(value[key])) for key in sorted(value)))
    if type(value) in (tuple, list):
        return (type(value).__name__, tuple(_key_value(item) for item in value))
    raise TypeError('Unsupported pure report cache input')


class _Cache:
    def __init__(self):
        self.values = OrderedDict()
        self.bytes = 0

    def compute(self, function, signature, args, kwargs):
        try:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            encoded = json.dumps(_key_value(bound.arguments), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        except (TypeError, ValueError):
            return function(*args, **kwargs)
        if len(encoded) > _MAX_BYTES:
            return function(*args, **kwargs)
        key = (function, hashlib.sha256(encoded).digest())
        if key in self.values:
            value, size = self.values[key]
            self.values.move_to_end(key)
            return deepcopy(value)
        value = function(*args, **kwargs)
        try:
            size = len(encoded) + len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())
        except (TypeError, ValueError):
            return value
        if size <= _MAX_BYTES:
            while self.values and (len(self.values) >= _MAX_ENTRIES or self.bytes + size > _MAX_BYTES):
                _, (_, removed) = self.values.popitem(last=False)
                self.bytes -= removed
            self.values[key] = (deepcopy(value), size)
            self.bytes += size
        return value


def cached_report_computation(function):
    signature = inspect.signature(function)
    @wraps(function)
    def cached(*args, **kwargs):
        cache = _CURRENT.get()
        return function(*args, **kwargs) if cache is None else cache.compute(function, signature, args, kwargs)
    return cached


def report_computation_scope(function):
    @wraps(function)
    def scoped(*args, **kwargs):
        if _CURRENT.get() is not None:
            return function(*args, **kwargs)
        token = _CURRENT.set(_Cache())
        try:
            return function(*args, **kwargs)
        finally:
            _CURRENT.reset(token)
    return scoped
