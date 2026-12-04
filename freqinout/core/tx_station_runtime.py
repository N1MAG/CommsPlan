"""Binding and evidence aggregation for station TX Coordination workers."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable

from PySide6.QtCore import QLockFile

from freqinout.core.scheduler_command_safety import CommandSafetyGate
from freqinout.core.startup_lock import try_acquire_single_instance_lock
from freqinout.core.tx_coordination import (
    DispatchReceipt, ProtectionReason, Reservation, ResourceObservation, QueuedCommandRefresh, TxCoordinator, TxMode, TxParticipant, TxRoute,
)
from freqinout.core.tx_js8_evidence import SubspaceDrainEvidence, read_subspace_drain_state
from freqinout.radio_interface.js8_api_client import JS8ApiClient, JS8ApiMessage


@dataclass(frozen=True)
class RadioTxBinding:
    radio_id: int
    resources: frozenset[str]
    participants: frozenset[TxParticipant]


@dataclass(frozen=True)
class RadioTxEvidence:
    """One fresh detached sample from this radio's current binding.

    Schedule and live session reasons are independent. Supply None when the
    source cannot determine the complete applicable set.
    """

    observed_at: float
    clear: bool
    coverage_ready: bool
    reasons: frozenset[ProtectionReason] | None
    reasons_complete: bool = True
    autoreply_reasons_complete: bool | None = None
    native_js8_clear: bool | None = None
    blockers: frozenset[str] = frozenset()
    varac_diagnostic: str = ''


@dataclass(frozen=True)
class AdapterAuthority:
    reasons: frozenset[ProtectionReason] | None
    may_hold: Callable[[], bool]
    may_release: Callable[[], bool]
    current_reasons: Callable[[], frozenset[ProtectionReason] | None]


class LocalTxAuthority:
    """Process authority in a station-wide lock directory, shared across profiles."""

    def __init__(self, station_lock_directory: Path) -> None:
        self._directory = Path(station_lock_directory)
        self._file_lock: QLockFile | None = None
        self._legacy_lock: QLockFile | None = None
        self._mutex = threading.Lock()
        self._users = 0

    @property
    def directory(self) -> Path:
        return self._directory

    def acquire(self) -> bool:
        with self._mutex:
            if not self._users:
                from freqinout.core.config_paths import (
                    get_legacy_station_state_dir, get_station_state_dir, prepare_station_state_dir,
                )
                from freqinout.core.station_state_migration import acquire_legacy_owner, verify_legacy_state

                if self._directory == get_station_state_dir():
                    target = prepare_station_state_dir()
                    legacy = get_legacy_station_state_dir()
                    try:
                        self._legacy_lock = acquire_legacy_owner(legacy, "tx-coordination.lock")
                    except RuntimeError:
                        return False
                    try:
                        verify_legacy_state(legacy, target, section="varac")
                    except Exception:
                        if self._legacy_lock is not None:
                            self._legacy_lock.unlock()
                            self._legacy_lock = None
                        raise
                directory = self._directory.resolve()
                directory.mkdir(parents=True, exist_ok=True)
                file_lock = QLockFile(str(directory / "tx-coordination.lock"))
                # Qt still detects a dead owner after a long unattended net.
                file_lock.setStaleLockTime(0)
                if not try_acquire_single_instance_lock(file_lock):
                    if self._legacy_lock is not None:
                        self._legacy_lock.unlock()
                        self._legacy_lock = None
                    return False
                self._file_lock = file_lock
            self._users += 1
            return True

    def release(self) -> None:
        with self._mutex:
            if self._users:
                self._users -= 1
                if not self._users:
                    self._file_lock.unlock()
                    self._file_lock = None
                    if self._legacy_lock is not None:
                        self._legacy_lock.unlock()
                        self._legacy_lock = None


class TxStationRuntime:
    """One station-owned coordinator with an immutable canonical topology.

    Endpoint workers provide qualified evidence; missing peers are unknown.
    This class has no timers, socket I/O or settings access.
    """

    def __init__(
        self, bindings: Iterable[RadioTxBinding], *, gate: CommandSafetyGate,
        max_age: float, clock: Callable[[], float] = time.monotonic,
        local_authority: LocalTxAuthority | None = None,
        command_refresh: Callable[[frozenset[str], float], Callable[[], bool] | None] | QueuedCommandRefresh | None = None,
        js8_native_handoff: Callable[[], bool] | None = None,
        native_js8_refresh: Callable[[frozenset[str], float], Callable[[], bool] | None] | QueuedCommandRefresh | None = None,
    ) -> None:
        self._clock = clock
        self._local_authority = local_authority
        self._authority_held = False
        self._lock = threading.Lock()
        self._bindings: dict[int, RadioTxBinding] = {}
        self._routes: dict[TxParticipant, TxRoute] = {}
        resources: dict[str, set[int]] = {}
        for binding in bindings:
            if binding.radio_id <= 0 or binding.radio_id in self._bindings or not binding.resources:
                raise ValueError("Invalid or duplicate TX Coordination radio binding")
            self._bindings[binding.radio_id] = binding
            for resource in binding.resources:
                resources.setdefault(resource, set()).add(binding.radio_id)
        self.coordinator = TxCoordinator(
            resources, command_gate=gate, observation_max_age=max_age, clock=clock,
            command_refresh=command_refresh,
            native_js8_refresh=native_js8_refresh,
        )
        for binding in self._bindings.values():
            for participant in binding.participants:
                if participant in self._routes:
                    raise ValueError("A TX endpoint cannot bind to multiple radios")
                self._routes[participant] = TxRoute(
                    self.coordinator, tuple(sorted(binding.resources)), participant,
                    js8_native_handoff if participant.mode is TxMode.JS8 else None,
                )
        self._resources = resources
        self._evidence: dict[int, RadioTxEvidence] = {}
        self._js8_listeners: dict[JS8ApiClient, Callable[[JS8ApiMessage], None]] = {}
        self._js8_refusals: dict[TxParticipant, tuple[JS8ApiClient, JS8ApiMessage]] = {}
        self._generation = 0
        self._revision = 0

    @property
    def radio_ids(self) -> tuple[int, ...]:
        return tuple(self._bindings)

    @property
    def resources(self) -> frozenset[str]:
        return frozenset(self._resources)

    def bind_js8(self, client: JS8ApiClient, participant: TxParticipant) -> None:
        route = self._routes.get(participant)
        if route is None or not client.accepts_tx_route(route):
            raise ValueError("JS8 endpoint does not match the station binding")
        with self._lock:
            if client.tx_coordination_route is not None and client.tx_coordination_route is not route:
                raise ValueError("JS8 endpoint already has a different coordination binding")
            if any(peer is not client and peer.tx_coordination_route is route for peer in self._js8_listeners):
                raise ValueError("JS8 endpoint already has a different station client")
            client.tx_coordination_route = route
            if client not in self._js8_listeners:
                def listen(message: JS8ApiMessage) -> None:
                    self._queue_js8_refusal(client, message)

                client.add_listener(listen)
                self._js8_listeners[client] = listen

    def detach_js8(self) -> bool:
        """Detach only after the station has stopped and drained managed work."""
        with self._lock:
            if self.coordinator.enabled or self.coordinator.committed_reservations():
                return False
            for client, listener in self._js8_listeners.items():
                client.remove_listener(listener)
                route = client.tx_coordination_route
                if route is not None and route.coordinator is self.coordinator:
                    client.tx_coordination_route = None
            self._js8_listeners.clear()
            self._js8_refusals.clear()
            return True

    def set_enabled(self, enabled: bool) -> int:
        with self._lock:
            if enabled and self._local_authority is not None and not self._authority_held:
                if not self._local_authority.acquire():
                    raise RuntimeError("Another CommsPlan process owns TX Coordination")
                self._authority_held = True
            generation = self.coordinator.set_enabled(enabled)
            if generation != self._generation:
                self._generation = generation
                self._evidence.clear()
            return generation

    def finish_off(self, *, adapters_reconciled: bool) -> bool:
        """Release local authority only after the scoped drain is confirmed."""
        with self._lock:
            if self.coordinator.enabled or not adapters_reconciled or self.coordinator.committed_reservations():
                return False
            if self._authority_held:
                self._local_authority.release()
                self._authority_held = False
            return True

    def observe_radio(self, radio_id: int, sample: RadioTxEvidence, *, generation: int) -> bool:
        """Recompute all shared resources atomically when any peer changes."""
        with self._lock:
            now = self._clock()
            if (generation != self._generation or radio_id not in self._bindings
                    or not math.isfinite(sample.observed_at) or sample.observed_at > now):
                return False
            previous = self._evidence.get(radio_id)
            if previous is not None and sample.observed_at <= previous.observed_at:
                return False
            participants = self._bindings[radio_id].participants
            if any(not reason.participants <= participants
                   or (reason.response_owner is not None and reason.response_owner not in participants)
                   for reason in (sample.reasons or ())):
                sample = replace(sample, coverage_ready=False, reasons=None, native_js8_clear=None)
            self._evidence[radio_id] = sample
            observations = {
                resource: self._aggregate(radio_ids, now)
                for resource, radio_ids in self._resources.items()
            }
            self._revision += 1
            published = self.coordinator.publish_observations(
                observations, generation=generation, revision=self._revision,
            )
            if published:
                self._reconcile_js8_refusals(generation)
            return published

    def _aggregate(self, radio_ids: set[int], now: float) -> ResourceObservation:
        samples = [self._evidence[radio_id] for radio_id in radio_ids if radio_id in self._evidence]
        if len(samples) != len(radio_ids):
            return ResourceObservation(now, False, False, reasons_known=False)
        return ResourceObservation(
            min(sample.observed_at for sample in samples),
            all(sample.clear for sample in samples),
            all(sample.coverage_ready for sample in samples),
            frozenset(reason for sample in samples for reason in (sample.reasons or ())),
            reasons_known=all(sample.reasons is not None and sample.reasons_complete for sample in samples),
            autoreply_reasons_known=all(
                sample.reasons is not None and (
                    sample.reasons_complete if sample.autoreply_reasons_complete is None
                    else sample.autoreply_reasons_complete
                ) for sample in samples
            ),
            native_js8_clear=(all(sample.native_js8_clear for sample in samples)
                              if all(sample.native_js8_clear is not None for sample in samples) else None),
            blockers=frozenset(code for sample in samples for code in sample.blockers),
            varac_diagnostics=frozenset((radio, self._evidence[radio].varac_diagnostic) for radio in radio_ids
                                        if radio in self._evidence and self._evidence[radio].varac_diagnostic),
        )

    def adapter_authority(
        self, participant: TxParticipant, *, generation: int,
        hold_ready: Callable[[], bool], release_ready: Callable[[], bool], autoreply: bool = False,
    ) -> AdapterAuthority:
        """Return a reason snapshot and live guards for one endpoint worker."""
        route = self._routes.get(participant)

        def current() -> frozenset[ProtectionReason] | None:
            with self._lock:
                if generation != self._generation or route is None:
                    return None
                return self.coordinator.adapter_hold_reasons(route.resources, participant, autoreply=autoreply)

        def may_release() -> bool:
            return release_ready() and current() == frozenset()

        return AdapterAuthority(current(), lambda: hold_ready() and bool(current()), may_release, current)

    def _matching_js8_refusal(
        self, client: JS8ApiClient, message: JS8ApiMessage,
    ) -> Reservation | None:
        route = client.tx_coordination_route
        session = message.connection_session
        request_id = message.params.get("_ID")
        if (route is None or route.participant is None or self._routes.get(route.participant) is not route
                or session is None or client.connection_session is not session or message.malformed
                or message.type != "TX.SEND_MESSAGE" or type(request_id) is not int or request_id <= 0
                or message.params.get("REFUSED") is not True
                or message.params.get("REASON") not in ("auto_route_active", "too_long", "mode_mismatch")):
            return None
        receipt = DispatchReceipt(session, request_id, message.type)
        return self.coordinator.reservation_for_receipt(receipt)

    def _queue_js8_refusal(self, client: JS8ApiClient, message: JS8ApiMessage) -> None:
        if message.type != "TX.SEND_MESSAGE" or message.params.get("REFUSED") is not True:
            return
        # The API reader never performs rig I/O or waits for more API replies.
        with self._lock:
            reservation = self._matching_js8_refusal(client, message)
            if client in self._js8_listeners and reservation is not None and reservation.participant is not None:
                self._js8_refusals[reservation.participant] = (client, message)

    def _reconcile_js8_refusals(self, generation: int) -> None:
        for participant, (client, message) in tuple(self._js8_refusals.items()):
            reservation = self._matching_js8_refusal(client, message)
            if reservation is None or self.confirm_terminal(
                    reservation, participant=participant, generation=generation,
                    observed_at=message.received_monotonic):
                self._js8_refusals.pop(participant)

    def confirm_js8_refusal(
        self, client: JS8ApiClient, message: JS8ApiMessage, *, generation: int,
    ) -> bool:
        """Reconcile a matching refusal after publishing post-reply rig RX."""
        reservation = self._matching_js8_refusal(client, message)
        return bool(reservation is not None and reservation.participant is not None and self.confirm_terminal(
            reservation, participant=reservation.participant, generation=generation,
            observed_at=message.received_monotonic,
        ))

    def reconcile_js8_drain(
        self, client: JS8ApiClient, *, generation: int,
        publish_fresh_rx: Callable[[], bool], timeout: float = 0.5,
    ) -> bool:
        """Run one bounded drain check on the endpoint worker.

        The callback reads independent rig PTT and publishes the fresh
        station evidence only on verified RX. No I/O runs under station
        or admission locks.
        """
        with self._lock:
            route = client.tx_coordination_route
            if (generation != self._generation or client not in self._js8_listeners
                    or route is None or route.participant is None
                    or self._routes.get(route.participant) is not route):
                return False
        session = client.connection_session
        if session is None:
            return False
        for reservation in self.coordinator.committed_reservations():
            if reservation.participant != route.participant:
                continue
            receipt = self.coordinator.receipt_for_reservation(reservation)
            if receipt is None or receipt.session is not session or receipt.command != "TX.SEND_MESSAGE":
                continue
            evidence = read_subspace_drain_state(client, reservation.token, timeout=timeout, clock=self._clock)
            if evidence.drained is not True or evidence.session is not session or not publish_fresh_rx():
                return False
            return self.confirm_js8_drain(client, reservation, evidence, generation=generation)
        return False

    def confirm_js8_drain(
        self, client: JS8ApiClient, reservation: Reservation, evidence: SubspaceDrainEvidence,
        *, generation: int,
    ) -> bool:
        """Release a locally drained direct send, with no claim of delivery.

        The endpoint worker must obtain the native barrier and publish an
        independent post-barrier rig RX sample before calling this method.
        """
        route = client.tx_coordination_route
        receipt = self.coordinator.receipt_for_reservation(reservation)
        if (route is None or route.participant is None or self._routes.get(route.participant) is not route
                or receipt is None or receipt.command != "TX.SEND_MESSAGE"
                or not evidence.supported or evidence.drained is not True or evidence.token != reservation.token
                or evidence.session is not receipt.session or client.connection_session is not receipt.session):
            return False
        return self.confirm_terminal(
            reservation, participant=route.participant, generation=generation, observed_at=evidence.observed_at,
        )

    def confirm_terminal(
        self, reservation: Reservation, *, participant: TxParticipant, generation: int,
        observed_at: float,
    ) -> bool:
        """Accept explicit terminal evidence only for the bound dispatch owner."""
        route = self._routes.get(participant)
        if (route is None or participant != reservation.participant
                or frozenset(route.resources) != reservation.resources):
            return False
        return self.coordinator.confirm_terminal(
            reservation, generation=generation, observed_at=observed_at,
        )
