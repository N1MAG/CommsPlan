"""In-process admission state for shared transmit resources.

Runtime integration must serialize external dispatch on its endpoint worker
and use the token returned here. This module performs no radio or app I/O.
"""

from __future__ import annotations

import math
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable
from uuid import uuid4

from freqinout.core.scheduler_command_safety import CommandSafetyGate


class Admission(str, Enum):
    OFF = "off"
    DRAINING = "draining"
    UNKNOWN = "state_unknown"
    BUSY = "busy"
    EXPIRED = "expired"
    RESERVED = "reserved"


class TxMode(str, Enum):
    FLDIGI = "fldigi"
    JS8 = "js8"
    VARAC = "varac"


@dataclass(frozen=True)
class TxParticipant:
    """One configured app endpoint on a station transmit chain."""

    mode: TxMode
    endpoint_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.mode, TxMode) or not self.endpoint_id.strip():
            raise ValueError("A TX participant requires a mode and endpoint identity")


@dataclass(frozen=True)
class ProtectionReason:
    """An occurrence, NCS session or exchange scoped to a physical resource."""

    kind: str
    occurrence_id: str
    participants: frozenset[TxParticipant] = frozenset()
    response_owner: TxParticipant | None = None

    @classmethod
    def for_net(
        cls, kind: str, occurrence_id: str, *, fldigi: TxParticipant,
        js8: TxParticipant | None = None,
    ) -> ProtectionReason:
        if kind not in {"schedule", "ncs"} or not occurrence_id.strip():
            raise ValueError("A net protection reason requires a scoped occurrence")
        if fldigi.mode is not TxMode.FLDIGI or (js8 is not None and js8.mode is not TxMode.JS8):
            raise ValueError("A FLDigi net requires correctly bound participating modes")
        participants = frozenset((fldigi,)) if js8 is None else frozenset((fldigi, js8))
        return cls(kind, occurrence_id, participants)

    @classmethod
    def for_exchange(cls, occurrence_id: str, *, owner: TxParticipant) -> ProtectionReason:
        if not occurrence_id.strip():
            raise ValueError("An exchange protection reason requires a scoped occurrence")
        return cls("exchange", occurrence_id, response_owner=owner)


@dataclass(frozen=True)
class ResourceObservation:
    observed_at: float
    clear: bool
    coverage_ready: bool
    reasons: frozenset[ProtectionReason] = frozenset()
    reasons_known: bool = True
    autoreply_reasons_known: bool | None = None
    native_js8_clear: bool | None = None
    blockers: frozenset[str] = frozenset()
    varac_diagnostics: frozenset[tuple[int, str]] = frozenset()


@dataclass(eq=False)
class _ReceiveWaitClock:
    """Budget accounting only; never a grant of radio/write authority."""

    owner: object
    resources: frozenset[str]
    generation: int
    at: float
    total: float = 0.0
    armed: bool = False
    until: float | None = None
    closed: bool = False

    def start(self) -> tuple[float, float] | None:
        coordinator = self.owner()
        return coordinator._set_receive_wait(self, True) if coordinator else None

    def stop(self) -> tuple[float, float] | None:
        coordinator = self.owner()
        return coordinator._set_receive_wait(self, False) if coordinator else None

    def close(self) -> None:
        coordinator = self.owner()
        if coordinator:
            coordinator._set_receive_wait(self, False, close=True)


@dataclass(frozen=True)
class Reservation:
    token: str
    resources: frozenset[str]
    deadline: float
    participant: TxParticipant | None = None
    exchange_id: str | None = None
    native_handoff: bool = False


@dataclass(frozen=True)
class AdmissionResult:
    state: Admission
    reservation: Reservation | None = None


@dataclass(frozen=True)
class TxRoute:
    """An explicitly bound managed transmit route."""

    coordinator: TxCoordinator
    resources: tuple[str, ...]
    participant: TxParticipant | None = None
    native_handoff: Callable[[], bool] | None = None


@dataclass(frozen=True)
class DispatchReceipt:
    """In-memory identity of a command written on one endpoint connection."""

    session: object
    request_id: int
    command: str


@dataclass(frozen=True)
class CommandRefresh:
    resources: frozenset[str]
    generation: int
    revision: int
    deadline: float
    current: Callable[[], bool]


@dataclass(frozen=True)
class QueuedCommandRefresh:
    """Internal worker contract: call begin exactly once before safety I/O.

    The supplied begin callback captures publication revision after queue wait;
    it must never be deferred until after a read or reused by another request.
    Legacy two-argument callbacks retain the stricter entry-time revision.
    """

    read: Callable[[frozenset[str], float, Callable[[], bool]], Callable[[], bool] | None]


@dataclass
class _Ownership:
    reservation: Reservation
    dispatched_at: float | None = None
    receipt: DispatchReceipt | None = None


class TxCoordinator:
    """Atomically reserve resources and retain ambiguous dispatch ownership.

    Observations are complete snapshots per resource, including the union
    of schedule, live session, and receive reasons. The caller owns the
    source bindings, freshness of those reasons, and adapter qualification.
    Inject the station's shared command gate and use its canonical resource
    keys. Neither this class nor the gate makes an external send atomic.
    """

    def __init__(
        self,
        resources: Iterable[str],
        *,
        observation_max_age: float,
        command_gate: CommandSafetyGate,
        clock: Callable[[], float] = time.monotonic,
        command_refresh: Callable[[frozenset[str], float], Callable[[], bool] | None] | QueuedCommandRefresh | None = None,
        native_js8_refresh: Callable[[frozenset[str], float], Callable[[], bool] | None] | QueuedCommandRefresh | None = None,
    ) -> None:
        if not math.isfinite(observation_max_age) or observation_max_age <= 0:
            raise ValueError("observation_max_age must be finite and positive")
        self._resources = frozenset(resources)
        self._clock = clock
        self._observation_max_age = observation_max_age
        self._lock = threading.Lock()
        self._command_gate = command_gate
        self._command_refresh = command_refresh
        self._native_js8_refresh = native_js8_refresh
        self._handoff_at: dict[str, float] = {}
        self._enabled = False
        self._adapter_drain = False
        self._adapters_ready = True
        self._generation = 0
        self._observation_revision = 0
        self._observations: dict[str, ResourceObservation] = {}
        self._ownership: dict[str, _Ownership] = {}
        self._receive_wait_clocks: weakref.WeakSet = weakref.WeakSet()

    def new_receive_wait_clock(self, resources: Iterable[str]):
        """Track one live operation without a timer, I/O or retained history."""
        requested = frozenset(resources)
        with self._lock:
            now = self._clock()
            if (not self._enabled or not requested or not requested <= self._resources
                    or len(self._receive_wait_clocks) >= 64 or not math.isfinite(now)):
                return None
            clock = _ReceiveWaitClock(weakref.ref(self), requested, self._generation, now)
            self._receive_wait_clocks.add(clock)
            return clock

    def _receive_wait_until(self, clock, now):
        if (not self._enabled or self._adapter_drain or not self._adapters_ready
                or any(clock.resources & owner.reservation.resources for owner in self._ownership.values())):
            return None
        observed = [self._fresh(resource, now) for resource in clock.resources]
        if any(item is None or item.clear is not True or item.coverage_ready is not True
               or item.reasons_known is not True or item.blockers
               or any(reason.kind != "exchange" or reason.response_owner is None for reason in item.reasons)
               for item in observed):
            return None
        if not any(item.reasons for item in observed):
            return None
        return min(item.observed_at + self._observation_max_age for item in observed)

    def _settle_receive_wait(self, clock, now):
        if (clock.closed or clock.generation != self._generation or not math.isfinite(now)
                or now < clock.at):
            clock.closed = True
            clock.until = None
            return
        if clock.armed and clock.until is not None:
            clock.total += max(0.0, min(now, clock.until) - clock.at)
        clock.at = now
        clock.until = None

    def _refresh_receive_wait(self, clock, now):
        if not clock.closed and clock.armed:
            try:
                clock.until = self._receive_wait_until(clock, now)
            except Exception:
                clock.closed = True
                clock.until = None

    def _set_receive_wait(self, clock, armed, *, close=False):
        with self._lock:
            if clock not in self._receive_wait_clocks:
                return None
            try:
                now = self._clock()
            except Exception:
                clock.closed = True
                self._receive_wait_clocks.discard(clock)
                return None
            self._settle_receive_wait(clock, now)
            if clock.closed or close:
                clock.closed = True
                self._receive_wait_clocks.discard(clock)
                return None
            clock.armed = armed
            self._refresh_receive_wait(clock, now)
            return now, clock.total

    @contextmanager
    def _receive_wait_transition(self):
        """Called only under the coordinator lock around evidence changes."""
        if not self._receive_wait_clocks:
            yield
            return
        def update(*, refresh=False):
            try:
                now = self._clock()
                for clock in tuple(self._receive_wait_clocks):
                    self._settle_receive_wait(clock, now)
                    if refresh:
                        self._refresh_receive_wait(clock, now)
                    if clock.closed:
                        self._receive_wait_clocks.discard(clock)
            except Exception:
                # Budget bookkeeping must not prevent a safety-state update.
                for clock in tuple(self._receive_wait_clocks):
                    clock.closed = True
                    clock.until = None
                self._receive_wait_clocks.clear()
        update()
        try:
            yield
        finally:
            update(refresh=True)

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def uses_gate(self, gate: CommandSafetyGate) -> bool:
        return self._command_gate is gate

    def set_enabled(self, enabled: bool) -> int:
        """Apply intent and return the generation required by fresh observations."""
        with self._lock:
            if self._enabled != enabled:
                with self._receive_wait_transition():
                    self._enabled = enabled
                    self._generation += 1
                    self._observation_revision = 0
                    self._observations.clear()
                    for owner in tuple(self._ownership.values()):
                        if owner.dispatched_at is None:
                            self._release(owner.reservation)
            return self._generation

    def set_adapter_drain(self, pending: bool) -> None:
        """Gate this topology while station-owned adapter effects reconcile."""
        with self._lock:
            with self._receive_wait_transition():
                self._adapter_drain = pending

    def set_adapters_ready(self, ready: bool) -> None:
        """Fence grants until the station's required adapters reconcile."""
        with self._lock:
            with self._receive_wait_transition():
                self._adapters_ready = ready

    def invalidate_observations(self) -> None:
        with self._lock:
            with self._receive_wait_transition():
                self._observations.clear()

    @property
    def requires_command_refresh(self) -> bool:
        return self._command_refresh is not None

    def refresh_command(self, resources: Iterable[str], *, deadline: float | None = None,
                        native_handoff: bool = False) -> CommandRefresh | None:
        """Run endpoint I/O outside the coordinator and socket locks."""
        requested = frozenset(resources)
        refresh = self._native_js8_refresh if native_handoff else self._command_refresh
        with self._lock:
            if refresh is None or not self._enabled or not requested or not requested <= self._resources:
                return None
            generation, revision = self._generation, self._observation_revision
        started = self._clock()
        stop_at = min(started + 1.0, deadline) if deadline is not None else started + 1.0
        if started >= stop_at:
            return None
        if isinstance(refresh, QueuedCommandRefresh):
            read_revision = None
            start_attempted = False
            invalid_start = False
            read_window_open = True

            def begin_read() -> bool:
                nonlocal read_revision, start_attempted, invalid_start
                with self._lock:
                    if (not read_window_open or start_attempted or not self._enabled or self._generation != generation
                            or not requested <= self._resources or self._clock() >= stop_at):
                        invalid_start = True
                        return False
                    start_attempted = True
                    read_revision = self._observation_revision
                    return True

            try:
                current = refresh.read(requested, stop_at, begin_read)
            finally:
                with self._lock:
                    read_window_open = False
                    completed_revision = read_revision if not invalid_start else None
            if current is None or completed_revision is None:
                return None
            revision = completed_revision
        else:
            current = refresh(requested, stop_at)
            if current is None:
                return None
        # A completed read is useful only at an imminent write boundary.
        ticket = CommandRefresh(requested, generation, revision, min(stop_at, self._clock() + .25), current)
        return ticket if self.command_refresh_current(requested, ticket) else None

    def _refresh_current(self, resources: frozenset[str], refresh: CommandRefresh | None, now: float) -> bool:
        return self._command_refresh is None or (
            refresh is not None and refresh.resources == resources and self._enabled
            and refresh.generation == self._generation and refresh.revision == self._observation_revision
            and now < refresh.deadline and all(self._fresh(resource, now) for resource in resources)
            and refresh.current()
        )

    def command_refresh_current(self, resources: Iterable[str], refresh: CommandRefresh | None) -> bool:
        with self._lock:
            return self._refresh_current(frozenset(resources), refresh, self._clock())

    def observe(
        self,
        resource: str,
        observation: ResourceObservation,
        *,
        generation: int,
    ) -> bool:
        """Replace one resource's evidence. Reject out-of-order producer data."""
        with self._lock:
            now = self._clock()
            if (generation != self._generation or resource not in self._resources
                    or self._observation_revision):
                return False
            if not math.isfinite(observation.observed_at) or observation.observed_at > now:
                return False
            previous = self._observations.get(resource)
            if previous is not None and observation.observed_at <= previous.observed_at:
                return False
            with self._receive_wait_transition():
                self._observations[resource] = observation
            return True

    def publish_observations(
        self, observations: dict[str, ResourceObservation], *, generation: int, revision: int,
    ) -> bool:
        """Atomically publish a complete station snapshot from its sole producer."""
        with self._lock:
            now = self._clock()
            if generation != self._generation or revision <= self._observation_revision:
                return False
            if observations.keys() != self._resources or any(
                    not math.isfinite(item.observed_at) or item.observed_at > now
                    for item in observations.values()):
                return False
            with self._receive_wait_transition():
                self._observations = dict(observations)
                self._observation_revision = revision
            return True

    def committed_reservations(self) -> tuple[Reservation, ...]:
        """Read committed operations for a terminal-evidence worker."""
        with self._lock:
            return tuple(owner.reservation for owner in self._ownership.values()
                         if owner.dispatched_at is not None)

    def receipt_for_reservation(self, reservation: Reservation) -> DispatchReceipt | None:
        with self._lock:
            owner = self._ownership.get(reservation.token)
            if owner is None or owner.reservation != reservation:
                return None
            return owner.receipt

    def reservation_for_receipt(self, receipt: DispatchReceipt) -> Reservation | None:
        with self._lock:
            return next((owner.reservation for owner in self._ownership.values()
                         if owner.receipt == receipt and owner.dispatched_at is not None), None)

    def _fresh(self, resource: str, now: float) -> ResourceObservation | None:
        observation = self._observations.get(resource)
        if (observation is None or not 0 <= now - observation.observed_at < self._observation_max_age
                or observation.observed_at <= self._handoff_at.get(resource, -math.inf)):
            return None
        return observation

    def adapter_hold_reasons(
        self, resources: Iterable[str], participant: TxParticipant, *, autoreply: bool = False,
    ) -> frozenset[ProtectionReason] | None:
        """Read current reasons for one adapter, independently of its own readiness.

        None means the reason source is unknown. An empty set means no reason
        applies. The caller still owns endpoint and rig checks for acquire,
        renewal and release.
        """
        requested = frozenset(resources)
        with self._lock:
            if not self._enabled:
                return frozenset()
            if not requested or not requested <= self._resources:
                return None
            now = self._clock()
            reasons: set[ProtectionReason] = set()
            complete = True
            for resource in requested:
                observation = self._fresh(resource, now)
                if observation is None:
                    complete = False
                    continue
                known = observation.autoreply_reasons_known if autoreply else None
                complete = complete and (observation.reasons_known if known is None else known)
                reasons.update(
                    reason for reason in observation.reasons
                    if participant not in reason.participants and participant != reason.response_owner
                )
            # An independently verified reason can sustain a hold across a
            # schedule publication gap. Absence requires complete evidence.
            return frozenset(reasons) if reasons or complete else None

    def _readiness(
        self, resources: frozenset[str], now: float,
        participant: TxParticipant | None = None, exchange_id: str | None = None,
        net_setup_id: str | None = None,
        native_handoff: bool = False,
    ) -> Admission:
        if not self._adapters_ready and not native_handoff:
            return Admission.UNKNOWN
        blocked = False
        matched_exchange = exchange_id is None
        for resource in resources:
            observation = self._fresh(resource, now)
            if observation is None:
                return Admission.UNKNOWN
            if native_handoff:
                if observation.native_js8_clear is None:
                    return Admission.UNKNOWN
                blocked = blocked or not observation.native_js8_clear
            else:
                if not observation.reasons_known or not observation.coverage_ready:
                    return Admission.UNKNOWN
                blocked = blocked or not observation.clear
            matched_setup = net_setup_id is None
            for reason in observation.reasons:
                if (net_setup_id is not None and reason.kind == "schedule"
                        and reason.occurrence_id == net_setup_id
                        and {app.mode for app in reason.participants} == {TxMode.FLDIGI, TxMode.JS8}):
                    matched_setup = True
                    continue
                owns_response = (participant is not None and participant == reason.response_owner
                                 and exchange_id == reason.occurrence_id)
                matched_exchange = matched_exchange or owns_response
                blocked = blocked or (participant not in reason.participants and not owns_response)
            blocked = blocked or not matched_setup
        return Admission.BUSY if blocked or not matched_exchange else Admission.RESERVED

    def _release(self, reservation: Reservation) -> None:
        with self._receive_wait_transition():
            self._ownership.pop(reservation.token)
            self._command_gate.release(tuple(reservation.resources))

    def reserve(
        self, resources: Iterable[str], *, deadline: float | None = None,
        participant: TxParticipant | None = None, exchange_id: str | None = None,
        native_handoff: bool = False,
    ) -> AdmissionResult:
        requested = frozenset(resources)
        with self._lock:
            now = self._clock()
            for owner in tuple(self._ownership.values()):
                if owner.dispatched_at is None and now >= owner.reservation.deadline:
                    self._release(owner.reservation)
            if not self._enabled:
                active = any(requested & owner.reservation.resources for owner in self._ownership.values())
                draining = active or (self._adapter_drain and bool(requested & self._resources))
                return AdmissionResult(Admission.DRAINING if draining else Admission.OFF)
            if not requested or not requested <= self._resources:
                return AdmissionResult(Admission.UNKNOWN)
            if native_handoff and (participant is None or participant.mode is not TxMode.JS8):
                return AdmissionResult(Admission.UNKNOWN)
            # Operator sends get a bounded preflight window. Automatic callers
            # must supply the deadline of their original triggering event.
            if deadline is None:
                deadline = now + 5.0
            if not math.isfinite(deadline) or deadline <= now:
                return AdmissionResult(Admission.EXPIRED)
            if any(requested & owner.reservation.resources for owner in self._ownership.values()):
                return AdmissionResult(Admission.BUSY)
            state = self._readiness(requested, now, participant, exchange_id, native_handoff=native_handoff)
            if state is not Admission.RESERVED:
                return AdmissionResult(state)
            reservation = Reservation(uuid4().hex, requested, deadline, participant, exchange_id, native_handoff)
            if not self._command_gate.acquire(tuple(requested)):
                return AdmissionResult(Admission.BUSY)
            with self._receive_wait_transition():
                self._ownership[reservation.token] = _Ownership(reservation)
            return AdmissionResult(Admission.RESERVED, reservation)

    def mutation_admission(self, resources: Iterable[str], *, net_setup_id: str | None = None) -> Admission:
        """Check a scheduler mutation whose caller already holds the command gate."""
        requested = frozenset(resources)
        with self._lock:
            return self._mutation_admission_locked(requested, self._clock(), net_setup_id)

    def _mutation_admission_locked(self, requested, now, net_setup_id):
        if not self._enabled:
            draining = any(requested & owner.reservation.resources for owner in self._ownership.values())
            return (Admission.DRAINING if draining or (self._adapter_drain and requested & self._resources)
                    else Admission.OFF)
        if not requested or not requested <= self._resources:
            return Admission.UNKNOWN
        return self._readiness(requested, now, net_setup_id=net_setup_id)

    def has_active_receive(self, resources: Iterable[str], *, exclude_owner: TxParticipant | None = None) -> bool:
        """Positive cached receive protection; not a TX/readiness grant.

        Scheduled frequency authority uses independent worker PTT/app checks.
        Passive adapter readiness must not veto that authority, but confirmed
        receive exchanges on any shared resource remain protected.
        """
        with self._lock:
            now = self._clock()
            return any(observation is not None and any(reason.kind == "exchange"
                       and (exclude_owner is None or reason.response_owner != exclude_owner)
                       for reason in observation.reasons)
                       for observation in (self._fresh(resource, now) for resource in resources))

    def admission_snapshot(self, resources: Iterable[str], *, net_setup_id: str | None = None) -> dict:
        """Cached denial evidence only; no I/O, message contents or permission changes."""
        requested = frozenset(resources)
        with self._lock:
            now = self._clock()
            state = self._mutation_admission_locked(requested, now, net_setup_id)
            summaries = set()
            rows = []
            if not self._adapters_ready:
                summaries.add("Application holds are not reconciled")
            if not requested or not requested <= self._resources:
                summaries.add("Radio coordination binding is unavailable")
            names = {TxMode.FLDIGI: "FLDigi", TxMode.JS8: "JS8", TxMode.VARAC: "VarAC"}
            for resource in sorted(requested):
                observation = self._fresh(resource, now)
                row = {"resource": resource, "fresh": observation is not None}
                if observation is None:
                    summaries.add("Radio/app evidence is stale or unavailable")
                else:
                    row.update(clear=observation.clear, coverage_ready=observation.coverage_ready,
                               reasons_known=observation.reasons_known)
                    labels = {
                        "js8_activity": "JS8 reports transmit, queue or ARQ activity",
                        "fldigi_tx": "FLDigi reports TX",
                        "radio_ptt": "Radio PTT is active",
                        "varac_active": "VarAC connection or PTT claim is active",
                        "varac_unknown": "VarAC connection state is unverified",
                        "receive_unknown": "Receive state is unverified",
                    }
                    # Unknown codes are omitted rather than exposing app text.
                    row["blockers"] = sorted(observation.blockers & labels.keys())
                    row["unrecognized_blockers"] = bool(observation.blockers - labels.keys())
                    summaries.update(labels[code] for code in row["blockers"])
                    if 'varac_unknown' in row['blockers'] or 'varac_active' in row['blockers']:
                        from freqinout.core.varac_diagnostics import reason_text, scoped_reasons
                        details = [dict(radio_id=radio, code=code, detail=reason_text(code))
                                   for radio, code in scoped_reasons(observation.varac_diagnostics)]
                        if details:
                            row['varac_diagnostics'] = details
                    if not observation.clear and not row["blockers"]:
                        summaries.add("Radio or companion application reports activity")
                    if not observation.coverage_ready:
                        summaries.add("Receive coverage is unavailable")
                    if not observation.reasons_known:
                        summaries.add("Net/receive state is unverified")
                    protections = []
                    for reason in observation.reasons:
                        kind = reason.kind if reason.kind in {"schedule", "ncs", "exchange"} else "other"
                        modes = sorted({p.mode.value for p in reason.participants})
                        if reason.response_owner is not None:
                            modes = sorted(set(modes) | {reason.response_owner.mode.value})
                        protections.append({"kind": kind, "modes": modes})
                        if kind == "exchange":
                            owner = names.get(reason.response_owner.mode, "Radio") if reason.response_owner else "Radio"
                            summaries.add(f"{owner} receive protection")
                        elif kind == "schedule":
                            summaries.add("Scheduled net protection")
                        elif kind == "ncs":
                            summaries.add("Live NCS protection")
                    row["protections"] = sorted(protections, key=lambda p: (p["kind"], p["modes"]))
                rows.append(row)
            return {"admission": state.value, "adapters_ready": self._adapters_ready,
                    "summary": "; ".join(sorted(summaries)) if state in {Admission.BUSY, Admission.UNKNOWN} else "",
                    "observations": rows}

    def _pending_ready(self, reservation: Reservation, now: float) -> _Ownership | None:
        owner = self._ownership.get(reservation.token)
        if not self._enabled or owner is None or owner.reservation != reservation:
            return None
        if owner.dispatched_at is not None:
            return None
        if now >= reservation.deadline:
            self._release(reservation)
            return None
        if self._readiness(
                reservation.resources, now, reservation.participant, reservation.exchange_id,
                native_handoff=reservation.native_handoff,
        ) is not Admission.RESERVED:
            return None
        return owner

    def can_mutate(self, reservation: Reservation) -> bool:
        """Check authority before changing reversible app state."""
        with self._lock:
            return self._pending_ready(reservation, self._clock()) is not None

    def begin_dispatch(self, reservation: Reservation, *, receipt: DispatchReceipt | None = None,
                       refresh: CommandRefresh | None = None) -> bool:
        """Commit ownership immediately before invoking the external send."""
        with self._lock:
            now = self._clock()
            owner = self._pending_ready(reservation, now)
            if owner is None or not self._refresh_current(reservation.resources, refresh, now):
                return False
            owner.dispatched_at = now
            owner.receipt = receipt
            return True

    def finish_native_js8_handoff(self, reservation: Reservation) -> None:
        """End CP's write ownership. Later commands require post-handoff evidence."""
        with self._lock:
            owner = self._ownership.get(reservation.token)
            if (owner is None or owner.reservation != reservation or owner.dispatched_at is None
                    or not reservation.native_handoff):
                return
            now = self._clock()
            with self._receive_wait_transition():
                for resource in reservation.resources:
                    self._handoff_at[resource] = now
                self._release(reservation)

    def is_dispatched(self, reservation: Reservation) -> bool:
        with self._lock:
            owner = self._ownership.get(reservation.token)
            return (owner is not None and owner.reservation == reservation
                    and owner.dispatched_at is not None)

    def cancel(self, reservation: Reservation) -> bool:
        """Cancel a reservation only if it has never reached dispatch."""
        with self._lock:
            owner = self._ownership.get(reservation.token)
            if owner is None or owner.reservation != reservation or owner.dispatched_at is not None:
                return False
            self._release(reservation)
            return True

    def confirm_terminal(
        self,
        reservation: Reservation,
        *,
        generation: int,
        observed_at: float,
    ) -> bool:
        """Release after terminal evidence for the original app exchange.

        The runtime must verify endpoint, session and operation identity.
        This method additionally requires fresh post-dispatch rig RX.
        """
        with self._lock:
            owner = self._ownership.get(reservation.token)
            if generation != self._generation or owner is None or owner.reservation != reservation:
                return False
            now = self._clock()
            if owner.dispatched_at is None or not owner.dispatched_at < observed_at <= now:
                return False
            if now - observed_at >= self._observation_max_age:
                return False
            for resource in reservation.resources:
                observation = self._fresh(resource, now)
                if observation is None or not observation.clear or observation.observed_at < observed_at:
                    return False
            self._release(reservation)
            return True
