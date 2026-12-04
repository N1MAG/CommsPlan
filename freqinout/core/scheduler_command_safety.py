"""Thread-safe command fences and nonblocking shared-resource reservations.

No Qt, settings, database, or endpoint I/O lives here. A reservation protects
only related radios; a busy shared resource never blocks an unrelated lane.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Callable

from freqinout.core.multi_radio_store import normalize_ptt_group, normalize_resource_group


@dataclass(frozen=True)
class ControlPreflight:
    refresh: Callable[[], str | None]
    fence: Callable[[], str | None]
    rig_fence: Callable[[], str | None]
    fldigi_activity: object | None = None
    diagnostics: Callable[[], dict] | None = None
    receive_wait_clock: Callable[[], object | None] | None = None

    observation_fence: Callable[[], str | None] | None = None

    def __call__(self) -> str | None:
        return self.refresh()


def station_command_resources(endpoint_key, radio_id, profile, policies) -> tuple[str, ...]:
    """Return the shared command claims for a captured radio and endpoint."""
    resources = {"endpoint:" + endpoint_key.canonical}
    ptt_group = normalize_ptt_group((profile or {}).get("ptt_group"))
    if ptt_group:
        resources.add("ptt:" + ptt_group)
    for policy in policies:
        ids = {int(policy.get("source_device_id") or 0), int(policy.get("target_device_id") or 0)}
        if radio_id not in ids or not bool(int(policy.get("enabled", 1) or 0)):
            continue
        resources.add("rf:" + ":".join(str(value) for value in sorted(ids)))
        trigger = dict(policy.get("trigger") or {})
        for kind in ("antenna", "amplifier", "frontend", "band_overlap", "advanced_frequency"):
            groups = trigger.get(kind + "_groups") or []
            if isinstance(groups, str):
                groups = groups.split(",")
            for group in groups:
                normalized = normalize_resource_group(group)
                if normalized:
                    resources.add(f"rf:{kind}:{normalized}")
    return tuple(sorted(resources))


class CommandSafetyGate:
    def __init__(self) -> None:
        self._lock = Lock()
        self._revision = 0
        self._radio_revisions: dict[int, int] = {}
        self._owned_ptt_revisions: dict[int, int] = {}
        self._claims: set[str] = set()

    def invalidate(self, radio_id: int | None = None, *, preserve_owned_ptt: bool = False) -> None:
        with self._lock:
            if radio_id is None:
                self._revision += 1
            else:
                self._radio_revisions[radio_id] = self._radio_revisions.get(radio_id, 0) + 1
                if not preserve_owned_ptt:
                    self._owned_ptt_revisions[radio_id] = self._owned_ptt_revisions.get(radio_id, 0) + 1

    def owned_ptt_stamp(self, radio_id: int) -> tuple[int, int]:
        with self._lock:
            return self._revision, self._owned_ptt_revisions.get(radio_id, 0)

    def stamp(self, radio_id: int | None) -> tuple[int, int]:
        with self._lock:
            return self._revision, self._radio_revisions.get(radio_id, 0)

    def current(self, radio_id: int | None, stamp: tuple[int, int]) -> bool:
        return self.stamp(radio_id) == stamp

    def acquire(self, resources: tuple[str, ...]) -> bool:
        with self._lock:
            if self._claims.intersection(resources):
                return False
            self._claims.update(resources)
            return True

    def release(self, resources: tuple[str, ...]) -> None:
        with self._lock:
            self._claims.difference_update(resources)

    def has_claim(self, resources: frozenset[str]) -> bool:
        with self._lock:
            return bool(self._claims.intersection(resources))


def checked_ptt(client: object | None) -> bool:
    """Unknown/failed PTT is a hold, never an implied receive state."""
    reader = getattr(client, "get_ptt_checked", None)
    if not callable(reader):
        reader = getattr(client, "get_ptt", None)
    if not callable(reader):
        raise RuntimeError("PTT evidence unavailable")
    value = reader()
    if value is None:
        raise RuntimeError("PTT evidence unavailable")
    return bool(value)


def apply_fldigi_settings(rig, mode, offset, preflight) -> bool:
    setter = getattr(rig, "set_fldigi_mode_offset_guarded", None)
    fence = getattr(preflight, "fence", None)
    monitor = getattr(preflight, "fldigi_activity", None)
    token = monitor.begin_cp_change(mode, offset) if monitor is not None else None
    succeeded = False
    try:
        succeeded = bool(setter(mode, offset, fence) if callable(setter) and fence is not None
                         else rig.set_fldigi_mode_offset(mode, offset))
        return succeeded
    finally:
        if monitor is not None:
            monitor.end_cp_change(token, succeeded)
