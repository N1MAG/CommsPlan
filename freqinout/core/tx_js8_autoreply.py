"""Subspace Autoreply coordination for a qualified, explicitly bound endpoint."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, replace
from enum import Enum
from typing import Callable
from uuid import uuid4

from freqinout.core.tx_coordination import ProtectionReason
from freqinout.radio_interface.js8_api_client import JS8ApiClient, JS8ApiCommandHeld, JS8ApiError, JS8ApiMessage, JS8ApiTimeout


class AutoreplyState(str, Enum):
    IDLE = "idle"
    HELD = "held"
    EXTERNALLY_OFF = "externally_off"
    WAITING = "waiting"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AutoreplyStatus:
    state: AutoreplyState
    detail: str = ""
    lease_until: float | None = None


class _AutoreplyModeUnavailable(JS8ApiError):
    pass


@dataclass(frozen=True)
class _Switch:
    enabled: bool
    remote: bool
    reason: str


@dataclass(frozen=True)
class _Hold:
    marker: str
    connection: object
    lease_until: float
    verified_at: float


class SubspaceAutoreplyHold:
    """Worker-owned adapter. Its command allowlist consists of GET and SET AUTO.

    A runtime binds one qualified endpoint and serializes calls and unsolicited
    events on its endpoint worker. Authorization to acquire and release comes
    from current station evidence, never from the presence of this adapter.
    """

    _LEASE_SECONDS = 300
    _QUALIFIED_BUILDS = frozenset({"4.1.0.521", "4.1.0.524"})

    def __init__(
        self,
        client: JS8ApiClient,
        *,
        qualified: bool,
        qualified_build: str | None = None,
        timeout: float = 0.7,
        renewal_margin: float = 30,
        readback_max_age: float = 5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (not math.isfinite(timeout) or not math.isfinite(renewal_margin)
                or not math.isfinite(readback_max_age)
                or not 0 < timeout < renewal_margin < self._LEASE_SECONDS
                or not timeout < readback_max_age < self._LEASE_SECONDS - renewal_margin):
            raise ValueError("Autoreply timeout and renewal margin are invalid")
        self._client = client
        self._qualified = qualified
        # Exact native-qualified builds only; an explicit override isolates a
        # qualification bench without admitting other released/future builds.
        self._qualified_builds = (frozenset({qualified_build}) if qualified_build is not None
                                  else self._QUALIFIED_BUILDS)
        self._timeout = timeout
        self._margin = renewal_margin
        self._readback_max_age = readback_max_age
        self._clock = clock
        self._connection: object | None = None
        self._hold: _Hold | None = None
        self._uncertain_until: float | None = None
        self._uncertain_marker: str | None = None
        self._blocked = False

    @property
    def release_pending(self) -> bool:
        return self._hold is not None or self._uncertain_marker is not None

    def _session(self) -> object:
        if not self._client.is_connected or not self._client.last_connected_ts:
            raise JS8ApiError("Subspace endpoint is disconnected")
        return getattr(self._client, "connection_session", self._client.last_connected_ts)

    def _read(self, connection: object) -> _Switch:
        response = self._client.request(
            "TX.GET_AUTOREPLY", expect_types=("TX.AUTOREPLY",),
            timeout_s=self._timeout, require_id=True,
        )
        if self._session() != connection:
            raise JS8ApiError("Subspace connection changed during readback")
        return self._switch(response)

    @staticmethod
    def _switch(message: JS8ApiMessage) -> _Switch:
        params = message.params
        mode = params.get("MODE")
        if mode == "JTTY":
            raise _AutoreplyModeUnavailable("Subspace Autoreply is unavailable in JTTY mode")
        if mode != "JS8":
            raise JS8ApiError("Subspace did not verify the current Autoreply mode")
        enabled, remote, reason = params.get("ENABLED"), params.get("REMOTE"), params.get("REASON", "")
        if (message.type != "TX.AUTOREPLY" or type(enabled) is not bool
                or type(remote) is not bool or not isinstance(reason, str) or (enabled and remote)):
            raise JS8ApiError("Subspace returned invalid Autoreply state")
        return _Switch(enabled, remote, reason)

    def _write(
        self, *, enabled: bool, connection: object, marker: str, changed: bool,
        current_authority: Callable[[], bool],
    ) -> _Switch:
        response = self._client.request(
            "TX.SET_AUTOREPLY", params={"ENABLED": enabled, "REASON": marker},
            expect_types=("TX.AUTOREPLY",), timeout_s=self._timeout, require_id=True,
            before_write=lambda: self._session() == connection and current_authority() and not self._blocked,
        )
        state = self._switch(response)
        if (self._session() != connection or response.params.get("OK") is not True
                or response.params.get("CHANGED") is not changed
                or state.enabled is not enabled or state.remote != (not enabled)):
            raise JS8ApiError("Subspace did not confirm the Autoreply change")
        if not enabled and (state.reason != marker or response.params.get("HOLD_S") != self._LEASE_SECONDS):
            raise JS8ApiError("Subspace returned an unexpected hold owner or lease")
        return state

    def _version(self, connection: object) -> str:
        try:
            response = self._client.request(
                "STATION.VERSION", expect_types=("STATION.VERSION",),
                timeout_s=self._timeout, require_id=True,
            )
        except JS8ApiTimeout:
            # Legacy released JS8 variants do not echo request IDs. This
            # read-only identity fallback never relaxes Autoreply GET/SET fencing.
            if self._session() != connection:
                raise
            response = self._client.request(
                "STATION.VERSION", expect_types=("STATION.VERSION",),
                timeout_s=self._timeout,
            )
        version = response.params.get("VERSION") or response.value
        if self._session() != connection or not isinstance(version, str) or not version.strip():
            raise JS8ApiError("Subspace returned unverified version evidence")
        return version.strip()

    def probe(self) -> AutoreplyStatus:
        """Correlated read-only capability check against this connection."""
        version = ""
        try:
            connection = self._session()
            version = self._version(connection)
            self._read(connection)
        except JS8ApiTimeout as exc:
            if (self._client.is_connected
                    and getattr(self._client, "connection_session", self._client.last_connected_ts) == connection):
                return AutoreplyStatus(AutoreplyState.UNSUPPORTED,
                                       f"Autoreply API is unavailable or did not respond on this endpoint{': ' + version if version else ''}")
            return AutoreplyStatus(AutoreplyState.UNKNOWN, str(exc))
        except _AutoreplyModeUnavailable as exc:
            return AutoreplyStatus(AutoreplyState.WAITING, str(exc))
        except JS8ApiError as exc:
            return AutoreplyStatus(AutoreplyState.UNKNOWN, str(exc))
        match = re.search(r"(?<![\w.+-])[vV]?(\d+\.\d+\.\d+\.\d+)(?![\w.+-])", version)
        build = match.group(1) if match else version
        if build not in self._qualified_builds:
            try:
                baseline = min(tuple(map(int, item.split("."))) for item in self._qualified_builds)
                older = tuple(map(int, build.split("."))) < baseline
            except ValueError:
                older = False
            state = AutoreplyState.UNSUPPORTED if older else AutoreplyState.WAITING
            return AutoreplyStatus(state, f"Autoreply writes are not qualified for endpoint version {version}")
        self._connection = connection
        if not self._qualified:
            return AutoreplyStatus(AutoreplyState.WAITING, "Autoreply writes require bench qualification")
        return AutoreplyStatus(AutoreplyState.IDLE)

    def on_event(self, message: JS8ApiMessage, *, connection: object) -> None:
        if (self._hold is None or connection != self._hold.connection
                or message.type != "TX.AUTOREPLY" or message.params.get("_ID") not in (-1, "-1")):
            return
        # Own acquire and renew events can arrive after their correlated
        # acknowledgement. Invalidate only an observed different state.
        if (message.params.get("OVERRIDE") is True or message.params.get("EXPIRED") is True
                or message.params.get("ENABLED") is True
                or message.params.get("REMOTE") is not True
                or message.params.get("REASON") != self._hold.marker):
            self._unknown("Autoreply switch changed")

    def _unknown(self, detail: str) -> AutoreplyStatus:
        if self._hold is not None:
            self._uncertain_marker = self._hold.marker
            self._uncertain_until = max(self._uncertain_until or 0, self._hold.lease_until)
        self._hold = None
        self._blocked = True
        return AutoreplyStatus(AutoreplyState.UNKNOWN, detail, self._uncertain_until)

    def reconcile(
        self,
        reasons: frozenset[ProtectionReason] | None,
        *,
        may_hold: Callable[[], bool],
        may_release: Callable[[], bool],
    ) -> AutoreplyStatus:
        """Refresh or release only with current station authority at the write."""
        if not self._qualified:
            return AutoreplyStatus(AutoreplyState.WAITING, "Autoreply writes require bench qualification")
        if reasons is None:
            return self._wait_for_authority("Autoreply protection evidence is unavailable")
        if self._blocked:
            if not reasons and (self._uncertain_until is None or self._clock() >= self._uncertain_until):
                # Expiry bounds our writes; verify live switch state before
                # reporting cleanup or accepting a new episode.
                try:
                    connection = self._session()
                    state = self._read(connection)
                except JS8ApiError as exc:
                    return self._unknown(str(exc))
                if state.remote and state.reason == self._uncertain_marker:
                    return self._unknown("An unresolved CommsPlan Autoreply hold is still present")
                self._connection = None
                self._blocked = False
                self._uncertain_until = None
                self._uncertain_marker = None
                return AutoreplyStatus(AutoreplyState.IDLE)
            return self._unknown("Autoreply ownership requires reconciliation")
        if self._hold is None and not reasons:
            return AutoreplyStatus(AutoreplyState.IDLE)
        try:
            return self._apply(bool(reasons), may_hold=may_hold, may_release=may_release)
        except JS8ApiError as exc:
            return self._unknown(str(exc))

    def _wait_for_authority(self, detail: str) -> AutoreplyStatus:
        hold = self._hold
        if hold is None:
            return AutoreplyStatus(AutoreplyState.UNKNOWN, detail, self._uncertain_until)
        if (not self._client.is_connected or self._session() != hold.connection
                or self._clock() >= hold.lease_until):
            return self._unknown("Autoreply hold connection or lease changed")
        # No mutation was attempted. Keep ownership for reconciliation if
        # station evidence returns within this same native lease.
        return AutoreplyStatus(AutoreplyState.UNKNOWN, detail, hold.lease_until)

    def _apply(
        self, protected: bool, *, may_hold: Callable[[], bool], may_release: Callable[[], bool],
    ) -> AutoreplyStatus:
        now = self._clock()
        connection = self._session()
        hold = self._hold
        if protected and not may_hold():
            return self._wait_for_authority("Autoreply hold authority is unavailable") if hold else AutoreplyStatus(
                AutoreplyState.WAITING, "Waiting for Autoreply hold authority",
            )
        if hold is not None:
            if connection != hold.connection or now >= hold.lease_until:
                return self._unknown("Autoreply hold connection or lease changed")
            if protected and now < hold.lease_until - self._margin:
                if now - hold.verified_at >= self._readback_max_age:
                    if self._read(connection) != _Switch(False, True, hold.marker):
                        return self._unknown("The Subspace Autoreply hold no longer matches")
                    self._hold = replace(hold, verified_at=self._clock())
                return AutoreplyStatus(AutoreplyState.HELD, lease_until=hold.lease_until)
            if not protected and not may_release():
                return AutoreplyStatus(AutoreplyState.WAITING, "Waiting to release Autoreply", hold.lease_until)
        if self._connection != connection:
            status = self.probe()
            if status.state is not AutoreplyState.IDLE:
                return status
        state = self._read(connection)
        if hold is None:
            if not state.enabled:
                return AutoreplyStatus(AutoreplyState.EXTERNALLY_OFF)
            marker = "CP-" + uuid4().hex
        else:
            marker = hold.marker
            if state.enabled and not protected:
                self._hold = None
                return AutoreplyStatus(AutoreplyState.IDLE)
            if state != _Switch(False, True, marker):
                return self._unknown("The Subspace Autoreply hold no longer matches")
            if self._clock() + self._timeout >= hold.lease_until:
                return self._unknown("The Autoreply lease is too close to expiry")

        started = self._clock()
        if protected:
            self._uncertain_marker = marker
            self._uncertain_until = started + self._LEASE_SECONDS + self._timeout
        authority = may_hold if protected else may_release
        try:
            self._write(
                enabled=not protected, connection=connection, marker=marker,
                changed=hold is None or not protected, current_authority=authority,
            )
        except JS8ApiCommandHeld:
            # The socket guard denied the write before any bytes were sent.
            self._uncertain_marker = None
            self._uncertain_until = None
            return self._wait_for_authority("Autoreply authority changed before write")
        confirmed = self._read(connection)
        expected = _Switch(False, True, marker) if protected else _Switch(True, False, "")
        if confirmed != expected:
            return self._unknown("Subspace Autoreply readback did not match the request")
        self._uncertain_until = None
        self._uncertain_marker = None
        self._hold = (_Hold(marker, connection, started + self._LEASE_SECONDS, self._clock())
                      if protected else None)
        if self._hold is None:
            return AutoreplyStatus(AutoreplyState.IDLE)
        return AutoreplyStatus(AutoreplyState.HELD, lease_until=self._hold.lease_until)
