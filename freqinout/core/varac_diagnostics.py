"""Finite explanatory codes only; never permission or a request to read a source."""
from __future__ import annotations

from types import MappingProxyType

VARAC_REASONS = MappingProxyType({
    'connection_unverified': 'No matching connection closure has been verified.',
    'history_pending': 'Connection history is still being checked; CP will retry automatically.',
    'history_ambiguous': 'Connection history is incomplete or ambiguous.',
    'database_unavailable': 'The connection database could not be read within this check.',
    'database_changed': 'The connection database changed during verification.',
    'instance_unverified': 'The configured VarAC instance could not be verified.',
    'process_unverified': 'A fresh observation of the configured VarAC process is unavailable.',
    'route_unverified': 'The configured VarAC route could not be verified.',
    'schedule_unverified': 'The radio schedule state is not yet verified.',
    'proxy_stopping': 'The VarAC control route is stopping.',
    'ptt_recovery': 'The VarAC control route is waiting for PTT recovery confirmation.',
    'status_unavailable': 'VarAC status is unavailable for this check.',
})


def reason_text(code: object) -> str:
    return VARAC_REASONS.get(code, '') if isinstance(code, str) else ''


def cached_proxy_reason(proxy, *, default: str = 'status_unavailable') -> str:
    """Read only the diagnostic property; never call a status/endpoint reader."""
    try:
        code = getattr(proxy, 'verification_diagnostic', '')
        return code if reason_text(code) else default
    except Exception:
        return default


def check_proxy(proxy, method: str, **kwargs):
    """Pair one existing check with its calling-thread explanation."""
    result = getattr(proxy, method)(**kwargs)
    return result, cached_proxy_reason(proxy, default='status_unavailable' if result is None else '')


_CONNECTION_DETAILS = {
    'Awaiting connection evidence': 'connection_unverified',
    'Waiting for events after reader startup': 'connection_unverified',
    'Reconciling VarAC connection history': 'history_pending',
    'VarAC history retry pending': 'history_pending',
    'VarAC connection history is incomplete or ambiguous': 'history_ambiguous',
    'Unattributed or incomplete VarAC connection event': 'history_ambiguous',
    'VarAC connection peer is unavailable': 'history_ambiguous',
    'Overlapping VarAC connections are ambiguous': 'history_ambiguous',
    'Previously closed VarAC connection identity was reused': 'history_ambiguous',
    'VarAC disconnect does not match the observed connection': 'history_ambiguous',
    'VarAC database read temporarily unavailable': 'database_unavailable',
    'VarAC database identity changed': 'database_changed',
    'VarAC database changed during observation': 'database_changed',
    'VarAC event history moved backwards': 'database_changed',
    'VarAC instance identity is unavailable or changed': 'instance_unverified',
}


def connection_reason(evidence, *, archive_complete: bool) -> str:
    # Exact internal messages only. Never forward arbitrary exception text.
    typed = getattr(evidence, 'diagnostic_code', '')
    if reason_text(typed):
        return typed
    code = _CONNECTION_DETAILS.get(getattr(evidence, 'detail', ''), '')
    if code:
        return code
    return 'connection_unverified' if archive_complete and not getattr(evidence, 'detail', '') else 'status_unavailable'


def scoped_reasons(values):
    """Bound and sanitize explanatory radio/code pairs, never safety blockers."""
    from itertools import islice
    result = set()
    try:
        for item in islice(values, 128):
            if (isinstance(item, tuple) and len(item) == 2 and type(item[0]) is int
                    and item[0] > 0 and reason_text(item[1])):
                result.add(item)
    except (TypeError, ValueError):
        pass
    return tuple(sorted(result))
