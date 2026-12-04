"""Bounded reuse of saved condition rules, outside profile transactions/UI.

The result is a match candidate, never source authority. Only detached values
cross the disposable process boundary; no SQLite or transport handle is passed.
"""
import json
import math
import multiprocessing
import threading
import time

from freqinout.core.sop_content_catalog import CatalogError


_SLOT = threading.BoundedSemaphore(1)
_STUCK = threading.Event()


def _error():
    return CatalogError('The condition rule could not be checked safely; keep this update for review.')


def _match_child(pipe, payload):
    try:
        from freqinout.core.condition_alerts import (ConditionAlertMessage, match_condition_alert_rules,
            normalize_condition_alert_rule, _match_text, _level_from_match)
        from freqinout.core.message_intelligence_items import TrafficContext
        rules, values, enumerate_matches = json.loads(payload)
        context = values.pop('effective_context', None)
        if context is not None:
            values['effective_context'] = TrafficContext(**context)
        rules = rules if isinstance(rules, list) else [rules]
        message = ConditionAlertMessage(**values)
        matches = match_condition_alert_rules(rules, message)
        result = []
        by_id = {normalize_condition_alert_rule(r).id: normalize_condition_alert_rule(r) for r in rules}
        for first in matches:
            if not enumerate_matches:
                result.append(dict(rule_id=first.rule_id, level=first.condition_level, matched_text=first.matched_text))
                continue
            rule = by_id[first.rule_id]
            for found in _match_text(rule, message.text, all_matches=True):
                level = rule.fixed_level if rule.fixed_level is not None else _level_from_match(found, rule.level_capture_group)
                if level is not None:
                    result.append(dict(rule_id=first.rule_id, level=level, matched_text=found.group(0),
                                       operating_group=first.operating_group, scope=first.scope))
                if len(result) > 64:
                    raise ValueError('Too many declarations for one bounded review line')
        raw = json.dumps(dict(ok=True, matches=result), allow_nan=False).encode('utf8')
        pipe.send_bytes(raw if len(raw) <= 8192 else b'{"ok":false}')
    except BaseException:
        try:
            pipe.send_bytes(b'{"ok":false}')
        except (OSError, EOFError):
            pass
    finally:
        pipe.close()


def _cleanup(process, started):
    if process is None:
        return True
    try:
        # start() can fail after assigning an owned child handle.
        if not started and process.pid is None and not process.is_alive():
            process.close()
            return True
        process.join(timeout=0.1)
        if process.is_alive():
            process.terminate()
            process.join(timeout=0.3)
        if process.is_alive():
            process.kill()
            process.join(timeout=0.3)
        if process.is_alive():
            return False
        process.close()
        return True
    except Exception:
        # An OS/process cleanup failure must not permit a growing child queue.
        try:
            process.kill()
            process.join(timeout=0.3)
            if process.is_alive():
                return False
            process.close()
            return True
        except Exception:
            return False


def bounded_match(rule, message, *, timeout=5.0, cancelled=None, _all=False):
    """One bounded spawn job; cancellation/deadline never owns a DB transaction."""
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0.05 <= timeout <= 5.0 or type(_all) is not bool
            or not (isinstance(rule, dict) if not _all else isinstance(rule, list) and 0 < len(rule) <= 256)
            or not isinstance(message, dict) or not isinstance(message.get('text'), str)):
        raise _error()
    try:
        if len(message['text'].encode('utf8')) > 2048:
            raise _error()
        payload = json.dumps([rule, message, _all], allow_nan=False)
        if len(payload.encode('utf8')) > 65536:
            raise _error()
    except (TypeError, ValueError, RecursionError):
        raise _error() from None
    if _STUCK.is_set() or not _SLOT.acquire(blocking=False):
        raise _error()
    process = parent = child = None
    started = False
    try:
        if _STUCK.is_set():
            raise _error()
        if cancelled is not None and cancelled():
            raise _error()
        deadline = time.monotonic() + timeout
        context = multiprocessing.get_context('spawn')
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=_match_child, args=(child, payload), daemon=True)
        process.start()
        started = True
        child.close()
        while True:
            if (cancelled is not None and cancelled()) or time.monotonic() >= deadline:
                raise _error()
            if parent.poll(min(0.05, max(0, deadline - time.monotonic()))):
                value = json.loads(parent.recv_bytes(maxlength=8192))
                if not isinstance(value, dict) or value.get('ok') is not True:
                    raise _error()
                matches = value.get('matches')
                fields = {'rule_id', 'level', 'matched_text'} | ({'operating_group', 'scope'} if _all else set())
                if (not isinstance(matches, list) or len(matches) > (64 if _all else 1)
                        or any(not isinstance(m, dict) or set(m) != fields
                            or type(m['level']) is not int or not 1 <= m['level'] <= 5
                            or not isinstance(m['rule_id'], str) or len(m['rule_id']) > 128
                            or not isinstance(m['matched_text'], str) or len(m['matched_text']) > 2048
                            or (_all and any(not isinstance(m[k], str) or len(m[k]) > 512 for k in ('operating_group', 'scope')))
                            for m in matches)):
                    raise _error()
                return matches
            if not process.is_alive():
                raise _error()
    except (OSError, EOFError, TypeError, ValueError, RecursionError, RuntimeError, AssertionError):
        raise _error() from None
    finally:
        clean = False
        try:
            clean = _cleanup(process, started)
        except Exception:
            clean = False
        finally:
            try:
                for handle in (parent, child):
                    if handle is not None:
                        try:
                            handle.close()
                        except Exception:
                            clean = False
            finally:
                if not clean:
                    _STUCK.set()
                _SLOT.release()
        if not clean:
            raise _error()


def bounded_declarations(rules, message, *, timeout=5.0, cancelled=None):
    """Find competing declarations with the same matcher inside the same budget."""
    return bounded_match(rules, message, timeout=timeout, cancelled=cancelled, _all=True)
