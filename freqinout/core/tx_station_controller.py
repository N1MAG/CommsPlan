"""Desktop lifecycle for the station's shared-radio TX Coordination."""

from __future__ import annotations

from collections import deque
from concurrent.futures import CancelledError, TimeoutError
from dataclasses import dataclass, replace
from functools import partial
import logging
from pathlib import Path
from threading import Event, Lock
import time
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QThread, QTimer

from freqinout.core.coordination_diagnostics import diagnostics, Stage, Result, Mode
from freqinout.core.js8_send_service import js8_endpoint_from_radio_profile
from freqinout.core.scheduler_command_safety import station_command_resources
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.core.tx_coordination import Admission, ProtectionReason, QueuedCommandRefresh, TxMode, TxParticipant
from freqinout.core.tx_fldigi_evidence import radio_fldigi_receive_reader
from freqinout.core.tx_js8_autoreply import AutoreplyState, AutoreplyStatus, SubspaceAutoreplyHold
from freqinout.core.tx_js8_evidence import (
    StockJS8ReceiveTracker, read_subspace_tx_evidence,
)
from freqinout.core.tx_receive_evidence import (
    ReceiveBatch, ReceiveBatchLifecycle, ReceiveLifecycle, ReceiveSnapshot,
)
from freqinout.core.tx_station_runtime import LocalTxAuthority, RadioTxBinding, RadioTxEvidence, TxStationRuntime
from freqinout.core.tx_varac_cluster import (
    SharedVaracClusterHold, VaracClusterHold, VaracClusterLever, VaracHoldState,
    VaracRecoveryJournal, _VaracClusterContribution,
)
from freqinout.core.tx_varac_native import VaracNativeBinding, VaracNativeMember
from freqinout.core.tx_varac_setup import cluster_membership_identity
from freqinout.radio_interface.js8_api_client import JS8ApiClient, JS8ApiClientRegistry, JS8ApiMessage
from freqinout.radio_interface.js8_status import VarACStatusClient, varac_connection_in_progress
from freqinout.radio_interface.rigctl_client import flrig_client_from_settings

log = logging.getLogger(__name__)

_MAX_AGE = 5.0


@dataclass(frozen=True)
class VaracStationEndpoint:
    participant: TxParticipant
    hold: VaracClusterHold | _VaracClusterContribution
    is_idle: Callable[[], bool | None]
    domain: str = ""
    scope: str = ""
    topology: tuple = ()


@dataclass(frozen=True)
class StationEndpoint:
    radio_id: int
    resources: frozenset[str]
    client: JS8ApiClient
    fldigi: TxParticipant
    rig_ptt: Callable[[], bool]
    fldigi_state: Callable[[], str]
    setup_issue: str = ""
    varac: VaracStationEndpoint | None = None
    fldigi_receive: Callable[[], ReceiveSnapshot | ReceiveBatch | None] | None = None
    js8_receive: Callable[[], ReceiveSnapshot | ReceiveBatch | None] | None = None
    prepare_varac: Callable[[Path], VaracStationEndpoint] | None = None
    varac_issue: str = ""
    varac_proxy_target: tuple[str, int] | None = None
    varac_proxy: object | None = None
    varac_connection_active: Callable[[], bool] | None = None

    @property
    def js8(self) -> TxParticipant:
        endpoint = self.client.endpoint
        return TxParticipant(TxMode.JS8, f"{endpoint.host}:{endpoint.port}")

    @property
    def varac_participant(self) -> TxParticipant | None:
        if self.varac is not None:
            return self.varac.participant
        return TxParticipant(TxMode.VARAC, f"radio:{self.radio_id}") if self.varac_proxy is not None else None


def _endpoint_address(host: str, port: int) -> tuple[str, int]:
    host = host.strip().casefold().rstrip(".")
    return ("loopback" if host in {"localhost", "127.0.0.1", "::1"} else host, int(port))


def _varac_preparation(manager, radio_id: int, scopes=None) -> Callable[[Path], VaracStationEndpoint]:
    memberships = getattr(manager, "_varac_cluster_members_by_device", {})
    selected = memberships.get(radio_id)
    if not selected:
        raise ValueError("Assign this radio to a VarAC cluster")
    selected_cluster = selected.get("cluster_db_id")
    scope = (scopes or {}).get(str(selected_cluster), {})
    peers = [row for row in memberships.values() if row.get("cluster_db_id") == selected_cluster]
    if scope:
        if (scope.get("members") != cluster_membership_identity(peers)
                or scope.get("database") != selected.get("shared_db_path")):
            raise ValueError("Review the changed VarAC cluster membership")
        if scope.get("scope") != "cluster":
            raise ValueError("Independent VarAC hold is awaiting native verification")
    elif scopes is not None and len(peers) > 1:
        raise ValueError("Choose which VarAC instances to hold in Set up VarAC hold")
    elif not selected.get("ptt_lock_enabled"):
        raise ValueError("Enable PTT Lock for this radio's VarAC cluster")
    db_path = str(selected.get("shared_db_path") or "").strip()
    if not db_path:
        raise ValueError("Configure the shared VarAC cluster database")
    other_databases = tuple({str(membership["shared_db_path"]) for membership in memberships.values()
                             if membership.get("cluster_db_id") != selected_cluster
                             and membership.get("shared_db_path")})
    members = []
    for member_id, membership in memberships.items():
        if membership.get("cluster_db_id") != selected_cluster:
            continue
        peer = manager._runtimes.get(member_id)
        name = str(membership.get("device_name") or f"Radio {member_id}")
        ptt = getattr(getattr(peer, "rig_client", None), "get_ptt_checked", None)
        if peer is None or not peer.profile.get("use_varac") or not callable(ptt):
            raise ValueError(f"VarAC cluster member {name} needs active rig PTT readback")
        profile = peer.profile
        install = str(profile.get("varac_install_path") or "").strip()
        ini = str(profile.get("varac_ini_path") or "").strip()
        if not ini and install:
            base = Path(install)
            ini = str((base.parent if base.suffix.casefold() == ".exe" else base) / "VarAC.ini")
        if not ini or not install:
            raise ValueError(f"Configure the VarAC installation and INI for {name}")
        settings = {
            "varac_path": install, "varac_ini_path": ini,
            "varac_db_path": str(profile.get("varac_db_path") or db_path),
            "operator_callsign": peer.settings_proxy.get("operator_callsign", ""),
        }
        members.append((name, int(membership["instance_number"]), settings, ptt))

    def prepare(directory: Path) -> VaracStationEndpoint:
        native = VaracNativeBinding(db_path, tuple(
            VaracNativeMember(
                name, settings["varac_ini_path"], settings["varac_db_path"], number,
                partial(VarACStatusClient(settings).get_status, require_log=True), ptt,
            )
            for name, number, settings, ptt in members
        ))
        for other in other_databases:
            try:
                shared = native.path.samefile(Path(other).expanduser())
            except FileNotFoundError:
                continue
            if shared:
                raise ValueError("Multiple configured VarAC clusters share this database")
        identity = native.path.stat()
        lever = VaracClusterLever(
            native.path, directory / f"varac-before-hold-{uuid4().hex}.db", qualified=True,
            journal=VaracRecoveryJournal(directory / "varac-hold-recovery.sqlite"),
            max_native_members=len(members), prepare_on_acquire=True,
        )
        return VaracStationEndpoint(
            TxParticipant(TxMode.VARAC, str(native.path)),
            VaracClusterHold(lever, refresh_interval=10, aging_limit=30, settle_interval=1),
            native.is_idle,
            f"varac:{identity.st_dev}:{identity.st_ino}",
            ", ".join(native.member_names),
            tuple(sorted((number, settings["varac_ini_path"]) for _, number, settings, _ in members)),
        )

    return prepare


def resolve_station_endpoint(scheduler, manager, radio_id: int, *, scopes=None, flamp_launch=None,
                             varac_proxy=None) -> StationEndpoint:
    """Resolve the selected radio from cached bindings without probing endpoints."""
    radio = manager._runtimes.get(radio_id)
    if radio is None:
        raise ValueError("Put this radio in use under Configuration → Radios")
    if radio.profile.get("device_class") == "observer":
        raise ValueError("TX Coordination requires a transceiver")
    endpoint_key = scheduler._endpoint_keys_by_profile.get(radio_id)
    if endpoint_key is None or radio.settings_proxy is None:
        raise ValueError("Waiting for the scheduler radio binding")
    if radio.rig_client is None or not callable(getattr(radio.rig_client, "get_ptt_checked", None)):
        raise ValueError("Configure independent FLRig or rigctld PTT readback")
    if varac_proxy is not None:
        host, port = getattr(radio.rig_client, "host", None), getattr(radio.rig_client, "port", None)
        if (not radio.profile.get("use_varac") or str(radio.profile.get("control_backend", "")).lower() != "flrig"
                or not host or not port
                or _endpoint_address(*varac_proxy.upstream_address) != _endpoint_address(host, port)):
            raise ValueError("Independent VarAC route does not match the radio's FLRig endpoint")
    if not (radio.profile.get("use_js8call") or radio.profile.get("js8_instance_id")):
        raise ValueError("Assign a supported JS8Call instance to this radio")
    if not radio.profile.get("use_fldigi"):
        raise ValueError("Assign FLDigi to this radio")
    endpoint = js8_endpoint_from_radio_profile(radio.profile, fallback_settings=radio.settings_proxy)
    fldigi_client = flrig_client_from_settings(radio.settings_proxy)
    resources = frozenset(station_command_resources(
        endpoint_key, radio_id, radio.profile, manager._rf_conflict_policies,
    ))
    for peer_id, peer in manager._runtimes.items():
        if peer_id == radio_id:
            continue
        profile = peer.profile
        name = str(profile.get("name") or f"Radio {peer_id}")
        peer_key = scheduler._endpoint_keys_by_profile.get(peer_id)
        peer_resources = set(station_command_resources(
            peer_key or endpoint_key, peer_id, profile, manager._rf_conflict_policies,
        ))
        if peer_key is None:
            peer_resources.discard("endpoint:" + endpoint_key.canonical)
        peer_rig = peer.rig_client
        rig = radio.rig_client
        same_rig = (type(peer_rig) is type(rig)
                    and getattr(rig, "host", None) and getattr(rig, "port", None)
                    and getattr(peer_rig, "host", None) and getattr(peer_rig, "port", None)
                    and _endpoint_address(rig.host, rig.port) == _endpoint_address(peer_rig.host, peer_rig.port))
        if same_rig or not resources.isdisjoint(peer_resources):
            raise ValueError(f"Shares a command or RF resource with {name}. TX Coordination needs independent resources.")
        if profile.get("use_js8call") or profile.get("js8_instance_id"):
            peer_js8 = js8_endpoint_from_radio_profile(profile, fallback_settings=peer.settings_proxy)
            if _endpoint_address(*endpoint.key) == _endpoint_address(*peer_js8.key):
                raise ValueError(f"Configure a separate JS8Call endpoint from {name}")
        if profile.get("use_fldigi"):
            peer_fldigi = flrig_client_from_settings(peer.settings_proxy)
            if _endpoint_address(fldigi_client.fldigi_host, fldigi_client.fldigi_port) == _endpoint_address(
                    peer_fldigi.fldigi_host, peer_fldigi.fldigi_port):
                raise ValueError(f"Configure a separate FLDigi endpoint from {name}")
    prepare_varac = None
    varac_issue = ""
    if radio.profile.get("use_varac") and varac_proxy is None:
        try:
            prepare_varac = _varac_preparation(manager, radio_id, scopes)
        except ValueError as exc:
            varac_issue = str(exc)
    js8_client = JS8ApiClientRegistry.get(endpoint)
    js8_activity = StockJS8ReceiveTracker(js8_client, quiet_seconds=60)
    varac_client = getattr(radio, "varac_status_client", None)
    return StationEndpoint(
        radio_id, resources, js8_client,
        TxParticipant(TxMode.FLDIGI, f"{fldigi_client.fldigi_host}:{fldigi_client.fldigi_port}"),
        radio.rig_client.get_ptt_checked, fldigi_client.get_fldigi_trx_checked,
        fldigi_receive=radio_fldigi_receive_reader(radio_id, fldigi_client, radio.profile, flamp_launch),
        js8_receive=js8_activity.sample,
        prepare_varac=prepare_varac,
        varac_issue=varac_issue,
        varac_proxy_target=(_endpoint_address(radio.rig_client.host, radio.rig_client.port)
                            if radio.profile.get("use_varac")
                            and str(radio.profile.get("control_backend", "")).lower() == "flrig"
                            and getattr(radio.rig_client, "host", None)
                            and getattr(radio.rig_client, "port", None) else None),
        varac_proxy=varac_proxy,
        varac_connection_active=(lambda: varac_connection_in_progress(varac_client.get_status(include_db_transfer=False)))
        if varac_proxy is not None and radio.profile.get("use_varac")
        and callable(getattr(varac_client, "get_status", None)) else None,
    )


@dataclass(frozen=True)
class _Sample:
    observed_at: float
    session: object | None
    clear: bool
    app_ready: bool
    detail: str = ""
    tx_clear: bool = False
    exchanges: frozenset[ProtectionReason] = frozenset()
    exchanges_known: bool = True
    receive_coverage: bool = False
    varac_idle: bool | None = True
    receive_issue: str = ""
    js8_receive_idle: bool = False
    fldigi_receive_idle: bool = False
    fldigi_exchanges_known: bool | None = None
    native_js8_clear: bool | None = None
    companion_tx_idle: bool = False
    open_receive: bool = False
    stock_tx_at: float | None = None
    blockers: frozenset[str] = frozenset()
    varac_passive_clear: bool = False
    varac_diagnostic: str = ''
    varac_checked: bool = False


class _StationWorker:
    def __init__(self, endpoint: StationEndpoint):
        self.endpoint = endpoint
        self.autoreply = SubspaceAutoreplyHold(endpoint.client, qualified=True)
        self.qualified_session = None
        self.drain_session = None
        self.autoreply_capability = None
        self._probe_retry_at = 0.0
        self._receive_sessions = {}
        self._receivers = (
            (endpoint.fldigi, endpoint.fldigi_receive, ReceiveLifecycle(), ReceiveBatchLifecycle()),
            (endpoint.js8, endpoint.js8_receive, ReceiveLifecycle(), ReceiveBatchLifecycle()),
        )
        self._batch_receivers: set[TxParticipant] = set()
        self._last_varac_diagnostic = None
        self._last_varac_diagnostic_log_at = float('-inf')
        self._events: deque[tuple[JS8ApiMessage, float]] = deque(maxlen=16)
        self._event_lock = Lock()

    def managed_js8_ready(self) -> bool:
        # Production sends use released native handoff, never CP's drain extension.
        return False

    def record_override(self, message: JS8ApiMessage) -> None:
        tracker = getattr(self.endpoint.js8_receive, "__self__", None)
        if isinstance(tracker, StockJS8ReceiveTracker):
            tracker.on_event(message)
        if (message.type != "TX.AUTOREPLY" or message.params.get("_ID") not in (-1, "-1")
                or not (message.params.get("OVERRIDE") is True or message.params.get("EXPIRED") is True)):
            return
        with self._event_lock:
            self._events.append((message, message.connection_session or self.endpoint.client.connection_session))

    def consume_overrides(self) -> None:
        with self._event_lock:
            events = tuple(self._events)
            self._events.clear()
        for message, connection in events:
            self.autoreply.on_event(message, connection=connection)

    def sample(self, runtime: TxStationRuntime, generation: int, *, enabled: bool,
               command_deadline: float | None = None, native_handoff: bool = False) -> _Sample:
        mode = Mode.COMMAND if command_deadline is not None else Mode.PERIODIC
        with diagnostics.span(Stage.SAMPLE_TOTAL, self.endpoint.radio_id, mode=mode) as timing:
            result = self._sample(runtime, generation, enabled=enabled,
                                  command_deadline=command_deadline, native_handoff=native_handoff)
            try:
                # Finite, rate-bounded explanation from this same sample. Never I/O.
                from freqinout.core.varac_diagnostics import reason_text
                diagnostic = result.varac_diagnostic if result.varac_idle is not True else ''
                now = time.monotonic()
                if (command_deadline is None and result.varac_checked
                        and (diagnostic or self._last_varac_diagnostic) and diagnostic != self._last_varac_diagnostic
                        and now - self._last_varac_diagnostic_log_at >= 30.0):
                    log.info("VarAC verification radio_id=%s reason=%s", self.endpoint.radio_id,
                             diagnostic if reason_text(diagnostic) else 'cleared' if not diagnostic else 'status_unavailable')
                    self._last_varac_diagnostic = diagnostic
                    self._last_varac_diagnostic_log_at = now
            except Exception:
                pass  # Explanations never change safety evidence or refresh cadence.
            if diagnostics.enabled:
                try:
                    if command_deadline is not None and time.monotonic() >= command_deadline:
                        timing.result = Result.DEADLINE
                    elif result.session is None or result.session is not self.qualified_session:
                        timing.result = Result.SESSION_UNQUALIFIED
                    elif not result.app_ready:
                        timing.result = Result.SAMPLE_UNQUALIFIED
                    elif not result.receive_coverage:
                        timing.result = Result.RECEIVE_UNAVAILABLE
                    elif result.varac_idle is not True:
                        timing.result = Result.VARAC_ACTIVE if result.varac_idle is False else Result.VARAC_UNVERIFIED
                    elif result.open_receive:
                        timing.result = Result.RECEIVE_ACTIVE
                    elif not result.clear:
                        timing.result = Result.TX_ACTIVE
                except Exception:
                    pass  # Diagnostics never change the sampled evidence.
            return result

    def _sample(self, runtime: TxStationRuntime, generation: int, *, enabled: bool,
               command_deadline: float | None = None, native_handoff: bool = False) -> _Sample:
        endpoint = self.endpoint
        mode = Mode.COMMAND if command_deadline is not None else Mode.PERIODIC
        now = time.monotonic()
        client = endpoint.client
        if enabled and endpoint.setup_issue:
            return _Sample(now, None, False, False, endpoint.setup_issue)
        try:
            if command_deadline is None and enabled and not client.is_running:
                client.start()
            session = client.connection_session
            if command_deadline is not None and (now >= command_deadline or session is None
                                                  or session is not self.qualified_session):
                return _Sample(now, session, False, False)
            if enabled and (session is None or session is not self.qualified_session
                            or self.autoreply_capability is not None and now >= self._probe_retry_at):
                probe = self.autoreply.probe()
                if (probe.state is AutoreplyState.UNKNOWN and not self.autoreply.release_pending
                        and session is not None and client.is_connected
                        and client.connection_session is session):
                    # A malformed optional capability is not missing mandatory
                    # TX/PTT evidence. Keep it disabled and retry later, while
                    # still requiring the ordinary app/rig reads below. Never
                    # degrade a possible native effect or a changed connection.
                    probe = AutoreplyStatus(AutoreplyState.UNSUPPORTED, probe.detail)
                if probe.state not in (AutoreplyState.IDLE, AutoreplyState.UNSUPPORTED, AutoreplyState.WAITING):
                    return _Sample(now, session, False, False, probe.detail)
                if probe.state is not AutoreplyState.IDLE and self.autoreply.release_pending:
                    return _Sample(now, session, False, False, probe.detail)
                self.autoreply_capability = probe if probe.state is not AutoreplyState.IDLE else None
                self._probe_retry_at = now + 60.0
                self.qualified_session = session
            sampled_at = time.monotonic()
            stock_sample = command_deadline is None and getattr(endpoint.varac_proxy, "stock_flrig", False)
            stock_tx_at = None
            if not stock_sample:
                with diagnostics.span(Stage.JS8_TX, endpoint.radio_id, mode=mode) as timing:
                    activity = (read_subspace_tx_evidence(client) if command_deadline is None else
                                read_subspace_tx_evidence(client, deadline=command_deadline))
                    if activity.active is not False:
                        timing.result = Result.TX_ACTIVE
                if command_deadline is not None and (activity.active is not False or time.monotonic() >= command_deadline):
                    return _Sample(now, session, False, False)
                with diagnostics.span(Stage.FLDIGI_TX, endpoint.radio_id, mode=mode):
                    fldigi = endpoint.fldigi_state()
                if command_deadline is not None and (fldigi != "RX" or time.monotonic() >= command_deadline):
                    return _Sample(now, session, False, False)
            exchanges = set()
            exchanges_known = True
            receive_coverage = True
            receive_issues = []
            js8_receive_idle = False
            fldigi_receive_idle = False
            fldigi_exchanges_known = None if endpoint.fldigi_receive is None else False
            open_receive = False
            for participant, read, lifecycle, batch_lifecycle in self._receivers:
                if read is None:
                    receive_coverage = False
                    continue
                if command_deadline is not None and time.monotonic() >= command_deadline:
                    return _Sample(now, session, False, False)
                try:
                    stage = Stage.FLDIGI_RECEIVE if participant == endpoint.fldigi else Stage.JS8_RECEIVE
                    with diagnostics.span(stage, endpoint.radio_id, mode=mode) as timing:
                        snapshot = read()
                        if snapshot is None:
                            timing.result = Result.RECEIVE_UNAVAILABLE
                except (OSError, RuntimeError):
                    snapshot = None
                now = time.monotonic()
                if command_deadline is not None and now >= command_deadline:
                    return _Sample(now, session, False, False)
                if command_deadline is not None and (snapshot is None or snapshot.observed_at < sampled_at):
                    snapshot = None
                standard = (bool(getattr(read, "standard_activity", False))
                            or isinstance(getattr(read, "__self__", None), StockJS8ReceiveTracker))
                if standard and isinstance(snapshot, ReceiveBatch):
                    if self._receive_sessions.get(participant) is not snapshot.session:
                        # CP's activity epoch is not a native assembly identity.
                        # Resume with a fresh activity baseline, never a permanent old ID.
                        batch_lifecycle = ReceiveBatchLifecycle()
                        lifecycle = ReceiveLifecycle()
                        self._receivers = tuple((p, r, lifecycle, batch_lifecycle) if p == participant
                                                else (p, r, l, b) for p, r, l, b in self._receivers)
                        self._receive_sessions[participant] = snapshot.session
                if isinstance(snapshot, ReceiveBatch):
                    self._batch_receivers.add(participant)
                if participant in self._batch_receivers:
                    batch = snapshot if isinstance(snapshot, ReceiveBatch) else None
                    open_ids = batch_lifecycle.observe(batch, now=now, max_age=_MAX_AGE)
                else:
                    single = snapshot if isinstance(snapshot, ReceiveSnapshot) else None
                    exchange = lifecycle.observe(single, now=now, max_age=_MAX_AGE)
                    open_ids = None if exchange is None else frozenset(filter(None, (exchange,)))
                open_receive |= lifecycle.has_open_receive or batch_lifecycle.has_open_receive or bool(open_ids)
                if open_ids is None:
                    exchanges_known = False
                    receive_coverage = False
                    name = "FLDigi" if participant == endpoint.fldigi else "JS8"
                    if snapshot is None:
                        receive_issues.append(f"{name} receive telemetry unavailable")
                    else:
                        receive_issues.append(
                            getattr(snapshot, "detail", "") or f"{name} receive completion or idle unconfirmed"
                        )
                        if isinstance(snapshot, ReceiveBatch):
                            exchanges.update(ProtectionReason.for_exchange(identity, owner=participant)
                                             for identity in batch_lifecycle.confirmed_activity)
                else:
                    if participant == endpoint.js8:
                        js8_receive_idle = not open_ids
                    else:
                        fldigi_exchanges_known = True
                        fldigi_receive_idle = not open_ids
                    exchanges.update(ProtectionReason.for_exchange(identity, owner=participant) for identity in open_ids)
            with diagnostics.span(Stage.VARAC, endpoint.radio_id, mode=mode) as timing:
                from freqinout.core.varac_diagnostics import check_proxy, reason_text
                proxy_diagnostic = ''
                if endpoint.varac_proxy is not None:
                    varac_idle, proxy_diagnostic = check_proxy(endpoint.varac_proxy, 'station_idle')
                else:
                    varac_idle = endpoint.varac.is_idle() if endpoint.varac else None if endpoint.varac_issue else True
                varac_qso = bool(endpoint.varac_proxy is not None and
                                 getattr(endpoint.varac_proxy, "known_connection_active", lambda: False)())
                if endpoint.varac_connection_active is not None and endpoint.varac_connection_active() is True:
                    varac_qso = True
                if varac_qso:
                    varac_idle = False
                varac_diagnostic = ((proxy_diagnostic if reason_text(proxy_diagnostic) else
                                     'status_unavailable' if varac_idle is None else '')
                    if varac_idle is not True and endpoint.varac_proxy is not None else
                    'instance_unverified' if varac_idle is None and endpoint.varac_issue else
                    'status_unavailable' if varac_idle is None else '')
                if varac_idle is not True:
                    timing.result = Result.VARAC_ACTIVE if varac_idle is False else Result.VARAC_UNVERIFIED
            if varac_qso and endpoint.varac_participant is not None:
                exchanges.add(ProtectionReason.for_exchange("varac-qso", owner=endpoint.varac_participant))
            if command_deadline is not None and ((not native_handoff and not receive_coverage)
                                                 or exchanges or open_receive or varac_idle is not True
                                                 or time.monotonic() >= command_deadline):
                return _Sample(now, session, False, False)
            if stock_sample or command_deadline is not None:
                # Required companion TX evidence must follow potentially slow
                # receive/VarAC reads. An app may queue TX before physical PTT
                # turns on, even while the earlier sample is within its TTL.
                stock_tx_at = time.monotonic()
                with diagnostics.span(Stage.JS8_TX, endpoint.radio_id, mode=mode):
                    activity = (read_subspace_tx_evidence(client) if command_deadline is None else
                                read_subspace_tx_evidence(client, deadline=command_deadline))
                if command_deadline is not None and (activity.active is not False
                                                      or time.monotonic() >= command_deadline):
                    return _Sample(now, session, False, False)
                with diagnostics.span(Stage.FLDIGI_TX, endpoint.radio_id, mode=mode):
                    fldigi = endpoint.fldigi_state()
                if command_deadline is not None and (fldigi != "RX" or time.monotonic() >= command_deadline):
                    return _Sample(now, session, False, False)
            with diagnostics.span(Stage.RIG_PTT, endpoint.radio_id, mode=mode) as timing:
                ptt = endpoint.rig_ptt()
                if ptt is True:
                    timing.result = Result.PTT_BUSY
            known = (session is not None and client.connection_session is session
                     and activity.active is not None and fldigi in {"RX", "TX"} and type(ptt) is bool)
            tx_clear = known and activity.active is False and fldigi == "RX" and ptt is False
            clear = tx_clear and varac_idle is True and exchanges_known
            return _Sample(
                sampled_at, session, clear, known,
                (activity.detail if known else "Waiting for fresh JS8, FLDigi and rig state"),
                tx_clear, frozenset(exchanges), exchanges_known, receive_coverage, varac_idle,
                receive_issue=" · ".join(receive_issues), js8_receive_idle=js8_receive_idle,
                fldigi_receive_idle=fldigi_receive_idle, fldigi_exchanges_known=fldigi_exchanges_known,
                native_js8_clear=(tx_clear and varac_idle is True and not open_receive
                                  if known and varac_idle is not None else None),
                companion_tx_idle=known and activity.active is False and fldigi == "RX",
                open_receive=open_receive,
                stock_tx_at=stock_tx_at,
                varac_passive_clear=bool(endpoint.varac_proxy is not None and
                    getattr(endpoint.varac_proxy, "autoreply_release_unblocked", lambda: False)()),
                varac_diagnostic=varac_diagnostic,
                varac_checked=bool(endpoint.varac_proxy is not None or endpoint.varac is not None or endpoint.varac_issue),
                blockers=frozenset(code for code, present in (
                    ("js8_activity", activity.active is True),
                    ("fldigi_tx", fldigi == "TX"),
                    ("radio_ptt", ptt is True),
                    ("varac_active", varac_idle is False),
                    ("varac_unknown", varac_idle is None),
                    ("receive_unknown", not exchanges_known),
                ) if present),
            )
        except Exception as exc:
            return _Sample(now, None, False, False, str(exc))


class TxStationController(QObject):
    """Qt owns intent and schedule state; a serial worker owns endpoint I/O."""

    def __init__(
        self, parent: QObject, scheduler, resolve: Callable[[], StationEndpoint],
        authority_dir: Path | LocalTxAuthority, status: Callable[[bool, str], None],
    ) -> None:
        super().__init__(parent)
        self._scheduler = scheduler
        self._resolve = resolve
        self._authority = (authority_dir if isinstance(authority_dir, LocalTxAuthority)
                           else LocalTxAuthority(authority_dir))
        self._status = status
        self._intent = False
        self._binding_revision = 0
        self._close_deadline: float | None = None
        self._abandoned = False
        self._runtime: TxStationRuntime | None = None
        self._worker: _StationWorker | None = None
        self._generation = 0
        self._future = None
        self._phase = ""
        self._stamp = None
        self._release_issue = ""
        self._effects_possible = False
        self._adapter_reasons = None
        self._varac_tx_authority = None
        self._varac_owned_authority = None
        self._refresh_lock = Lock()
        self._refresh_future = None
        self._sample_publication: Event | None = None
        self._executor = DaemonSerialExecutor(thread_name_prefix="cp-tx-coordination")
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)

    def request(self, enabled: bool) -> None:
        if self._close_deadline is not None:
            return
        if self._intent != enabled:
            self._binding_revision += 1
        self._intent = enabled
        if not enabled:
            self._begin_off()
        label = "Checking" if enabled else "Off"
        if self._runtime is not None and not self._runtime.coordinator.enabled:
            label = "Turning off"
        self._status(enabled, label)
        self._timer.start()

    def binding_changed(self) -> None:
        self._binding_revision += 1
        if self._runtime is not None:
            self._begin_off()
            self._status(self._intent, "Turning off the previous radio binding")
        if self._intent and self._close_deadline is None:
            self._timer.start()

    def stop(self) -> None:
        if self._close_deadline is None:
            self._close_deadline = time.monotonic() + 3
        self._begin_off()
        self._tick()
        if not self.is_stopped():
            self._timer.start()

    def is_stopped(self) -> bool:
        return self._abandoned or (self._close_deadline is not None
                                   and self._runtime is None and self._future is None)

    def abandon_shutdown(self) -> None:
        """Park unresolved native effects; never report their release confirmed."""
        if self._abandoned:
            return
        self._abandoned = True
        self._close_deadline = time.monotonic()
        self._varac_tx_authority = self._varac_owned_authority = None
        try:
            self._begin_off()
        except Exception:
            log.warning("TX Coordination could not drain its runtime during shutdown", exc_info=True)
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        log.warning("TX Coordination shutdown left unresolved holds or managed operations; "
                    "lease expiry or native recovery is required")
        self._status(False, "Recovery needed · shutdown did not confirm release")

    def _begin_off(self) -> None:
        self._varac_tx_authority = None
        self._varac_owned_authority = None
        runtime = self._runtime
        if runtime is not None and runtime.coordinator.enabled:
            runtime.coordinator.set_adapter_drain(True)
            self._generation = runtime.set_enabled(False)

    def varac_authority_until(self, host: str, port: int, *, owned: bool = False) -> float:
        """Cached worker-facing deadline for this exact radio and FLRig route."""
        grant = self._varac_owned_authority if owned else self._varac_tx_authority
        if grant is None:
            return 0.0
        expected, deadline, stamp, radio_id, runtime, session, client = grant
        gate = self._scheduler._command_safety_gate()
        swr_blocked = getattr(self._scheduler, "_swr_radio_blocked", None)
        lookup = getattr(self._scheduler, "_varac_independent_proxy", None)
        worker = self._worker
        current = (gate.owned_ptt_stamp(radio_id) == stamp if owned else self._current(stamp, radio_id))
        if (_endpoint_address(host, port) != expected or self._runtime is not runtime
                or time.monotonic() >= deadline or client.connection_session is not session
                or not current or not runtime.coordinator.enabled or self._close_deadline is not None
                or (lookup is not None and (worker is None or lookup(radio_id) is not worker.endpoint.varac_proxy))
                or (swr_blocked is not None and swr_blocked(radio_id)) or gate.has_claim(runtime.resources)):
            return 0.0
        return deadline

    def _attach(self) -> None:
        endpoint = self._resolve()
        gate = self._scheduler._command_safety_gate()
        revision = self._binding_revision
        stamp = gate.stamp(endpoint.radio_id)

        def prepare():
            try:
                binding = endpoint
                if endpoint.prepare_varac is not None:
                    try:
                        binding = replace(endpoint, varac=endpoint.prepare_varac(self._authority.directory))
                    except (OSError, RuntimeError, ValueError) as exc:
                        binding = replace(endpoint, varac_issue=str(exc))
                participants = {binding.js8, binding.fldigi}
                if binding.varac_participant is not None:
                    participants.add(binding.varac_participant)
                worker = _StationWorker(binding)
                runtime = TxStationRuntime(
                    [RadioTxBinding(binding.radio_id, binding.resources, frozenset(participants))],
                    gate=gate, max_age=_MAX_AGE, local_authority=self._authority,
                    command_refresh=QueuedCommandRefresh(lambda resources, deadline, begin: self._refresh_command(
                        worker, resources, deadline, begin_read=begin)),
                    js8_native_handoff=lambda: not worker.managed_js8_ready(),
                    native_js8_refresh=QueuedCommandRefresh(lambda resources, deadline, begin: self._refresh_command(
                        worker, resources, deadline, native_handoff=True, begin_read=begin)),
                )
                runtime.coordinator.set_adapters_ready(False)
                generation = runtime.set_enabled(True)
            except (OSError, RuntimeError, ValueError) as exc:
                return endpoint.radio_id, None, None, revision, stamp, None, str(exc)
            return endpoint.radio_id, worker, runtime, revision, stamp, generation, ""

        self._phase = "attach"
        self._future = self._executor.submit(prepare)

    def _complete_attach(self, result) -> None:
        radio_id, worker, runtime, revision, stamp, generation, issue = result
        if (not self._intent or self._close_deadline is not None or revision != self._binding_revision
                or not self._scheduler._command_safety_gate().current(radio_id, stamp)):
            if generation is not None:
                self._release_authority(runtime)
            return
        if generation is None:
            self._status(True, f"Setup needed · {issue}")
            self._timer.setInterval(1000)
            return
        endpoint = worker.endpoint
        try:
            domains = getattr(self._scheduler, "_varac_hold_domains", {})
            domain = endpoint.varac.domain if endpoint.varac is not None else ""
            shared = domains.get(domain)
            if shared is not None and shared.topology != endpoint.varac.topology:
                raise RuntimeError("Wait for the previous VarAC cluster membership to release")
            runtime.bind_js8(endpoint.client, endpoint.js8)
            self._scheduler.attach_tx_coordination(runtime)
        except (OSError, RuntimeError, ValueError) as exc:
            runtime.set_enabled(False)
            runtime.detach_js8()
            self._release_authority(runtime, issue=str(exc))
            return
        if domain:
            if shared is None:
                shared = SharedVaracClusterHold(endpoint.varac.hold, topology=endpoint.varac.topology)
                domains[domain] = shared
                self._scheduler._varac_hold_domains = domains
            worker.endpoint = replace(endpoint, varac=replace(endpoint.varac, hold=shared.attach()))
        self._generation = generation
        self._runtime = runtime
        self._worker = worker
        endpoint.client.add_listener(self._worker.record_override)
        self._timer.setInterval(250)
        scope = endpoint.varac.scope if endpoint.varac is not None else ""
        self._status(self._intent, f"Checking · VarAC cluster: {scope}" if scope else "Checking")

    def _release_authority(self, runtime: TxStationRuntime, *, issue: str = "") -> None:
        runtime.set_enabled(False)
        self._release_issue = issue
        self._phase = "release"
        self._future = self._executor.submit(runtime.finish_off, adapters_reconciled=True)

    def _refresh_command(self, worker: _StationWorker, resources: frozenset[str],
                         deadline: float, *, native_handoff: bool = False,
                         begin_read: Callable[[], bool] | None = None) -> Callable[[], bool] | None:
        with diagnostics.span(Stage.REFRESH_TOTAL, worker.endpoint.radio_id, mode=Mode.COMMAND) as timing:
            return self._refresh_command_sample(worker, resources, deadline,
                                                native_handoff=native_handoff, timing=timing, begin_read=begin_read)

    def _refresh_command_sample(self, worker: _StationWorker, resources: frozenset[str],
                         deadline: float, *, native_handoff: bool = False, timing=None,
                         begin_read: Callable[[], bool] | None = None) -> Callable[[], bool] | None:
        """Share the endpoint worker and admit at most one pending refresh."""
        runtime = self._runtime
        endpoint = worker.endpoint
        generation = self._generation
        gate = self._scheduler._command_safety_gate()
        stamp = gate.stamp(endpoint.radio_id)
        session = endpoint.client.connection_session

        def current() -> bool:
            return (not self._abandoned and self._close_deadline is None
                    and self._runtime is runtime and self._worker is worker and self._generation == generation
                    and session is not None and endpoint.client.connection_session is session
                    and gate.current(endpoint.radio_id, stamp))

        if runtime is None or resources != endpoint.resources or not current():
            timing.result = Result.INVALIDATED
            return None
        with self._refresh_lock:
            if self._refresh_future is not None and not self._refresh_future.done():
                timing.result = Result.QUEUE_BUSY
                return None
            publication = self._sample_publication
            if (publication is not None and not publication.is_set()
                    and QThread.currentThread() == self.thread()):
                # Qt must remain free to publish the completed periodic read.
                timing.result = Result.QUEUE_BUSY
                return None
            try:
                queued_at = None
                if diagnostics.enabled:
                    try:
                        queued_at = time.perf_counter_ns()
                    except Exception:
                        pass

                def read_sample():
                    # The preceding periodic I/O may be complete while its
                    # publication still awaits Qt. Order that publication
                    # before capturing the revision for this fresh full read.
                    if publication is not None and not publication.wait(
                            max(0.0, deadline - time.monotonic())):
                        return None
                    if time.monotonic() >= deadline or not current():
                        return None
                    try:
                        if queued_at is not None:
                            wait_ms = max(0, time.perf_counter_ns() - queued_at) / 1_000_000
                            diagnostics.record(Stage.REFRESH_QUEUE, Result.OK, endpoint.radio_id, mode=Mode.COMMAND,
                                               wall_ms=0.0, thread_cpu_ms=0.0, queue_wait_ms=wait_ms)
                    except Exception:
                        pass  # A telemetry failure must not cancel a safety read.
                    # Capture revision on the serial worker, before any endpoint
                    # read. All publications after this point still invalidate.
                    if begin_read is not None and not begin_read():
                        return None
                    return worker.sample(runtime, generation, enabled=True,
                                         command_deadline=deadline, native_handoff=native_handoff)

                future = self._executor.submit(read_sample)
            except RuntimeError:
                return None
            self._refresh_future = future
        try:
            sample = future.result(timeout=max(0.0, deadline - time.monotonic()))
        except (CancelledError, TimeoutError):
            timing.result = Result.TIMEOUT
            future.cancel()
            return None
        if sample is None:
            timing.result = Result.INVALIDATED
            return None
        expired = time.monotonic() >= deadline
        if (expired or not current() or sample.session is not session or not sample.app_ready):
            timing.result = (Result.DEADLINE if expired else
                             Result.SAMPLE_UNQUALIFIED if not sample.app_ready else Result.INVALIDATED)
            return None
        if native_handoff:
            if sample.native_js8_clear is not True:
                return None
        elif not sample.receive_coverage or not sample.clear:
            timing.result = Result.RECEIVE_UNAVAILABLE if not sample.receive_coverage else Result.TX_ACTIVE
            return None
        return current

    def _finish_off(self) -> None:
        runtime = self._runtime
        if (runtime is None or runtime.coordinator.enabled or self._effects_possible
                or runtime.coordinator.committed_reservations()):
            return
        endpoint = self._worker.endpoint
        endpoint.client.remove_listener(self._worker.record_override)
        if endpoint.varac is not None and isinstance(endpoint.varac.hold, _VaracClusterContribution):
            contribution = endpoint.varac.hold
            if contribution.owner.detach(contribution):
                self._scheduler._varac_hold_domains.pop(endpoint.varac.domain, None)
        runtime.detach_js8()
        self._scheduler.detach_tx_coordination(runtime)
        runtime.coordinator.set_adapter_drain(False)
        self._runtime = self._worker = None
        self._adapter_reasons = None
        self._release_authority(runtime)

    def _tick(self) -> None:
        if self._close_deadline is not None and time.monotonic() >= self._close_deadline:
            if not self.is_stopped():
                self.abandon_shutdown()
            else:
                self._timer.stop()
                self._executor.shutdown(wait=False, cancel_futures=True)
            return
        if self._future is not None:
            if not self._future.done():
                return
            future, self._future = self._future, None
            phase = self._phase
            publication = self._sample_publication if phase == "sample" else None
            sample_runtime = self._runtime
            sample_generation = self._stamp[0] if phase == "sample" else None
            try:
                self._complete(future.result())
            except Exception as exc:
                if phase == "sample":
                    self._invalidate_failed_sample(sample_runtime, sample_generation)
                self._status(self._intent, f"Recovery needed · {exc}")
            finally:
                if publication is not None:
                    with self._refresh_lock:
                        if self._sample_publication is publication:
                            self._sample_publication = None
                    publication.set()
            if self._future is not None:
                return
            if phase in {"attach", "release"} and self._runtime is None and self._intent and self._close_deadline is None:
                return
        if self._runtime is None:
            if not self._intent or self._close_deadline is not None:
                self._timer.stop()
                if self._close_deadline is not None:
                    self._executor.shutdown(wait=False)
                return
            try:
                self._attach()
            except (OSError, RuntimeError, ValueError) as exc:
                self._status(self._intent, f"Setup needed · {exc}")
                self._timer.setInterval(1000)
                return
            return
        runtime, worker = self._runtime, self._worker
        enabled = runtime.coordinator.enabled
        if not enabled and not self._effects_possible and not runtime.coordinator.committed_reservations():
            self._finish_off()
            return
        self._phase = "sample"
        self._stamp = (self._generation, runtime.coordinator.enabled,
                       self._scheduler._command_safety_gate().stamp(worker.endpoint.radio_id))
        self._owned_ptt_stamp = self._scheduler._command_safety_gate().owned_ptt_stamp(worker.endpoint.radio_id)
        with self._refresh_lock:
            publication = Event()
            self._sample_publication = publication
            try:
                self._future = self._executor.submit(worker.sample, runtime, self._generation, enabled=enabled)
            except BaseException:
                self._sample_publication = None
                publication.set()
                raise

    def _current(self, stamp, radio_id: int) -> bool:
        generation, enabled, gate_stamp = stamp
        runtime = self._runtime
        return ((self._close_deadline is None or time.monotonic() < self._close_deadline)
                and runtime is not None and self._generation == generation and runtime.coordinator.enabled == enabled
                and self._scheduler._command_safety_gate().current(radio_id, gate_stamp))

    def _invalidate_failed_sample(self, runtime, generation) -> None:
        # A discarded/failed periodic read cannot leave earlier evidence as
        # authority for a command waiting for its publication. Do not affect
        # a replacement runtime or another radio's coordinator.
        if runtime is not None and self._runtime is runtime and self._generation == generation:
            self._varac_tx_authority = None
            self._varac_owned_authority = None
            runtime.coordinator.set_adapters_ready(False)
            runtime.coordinator.invalidate_observations()

    def _complete(self, result) -> None:
        if self._phase == "attach":
            self._complete_attach(result)
            return
        if self._phase == "release":
            if not result:
                raise RuntimeError("TX Coordination process lock release could not be confirmed")
            if self._intent and self._close_deadline is None:
                if self._release_issue:
                    self._status(True, f"Setup needed · {self._release_issue}")
                    self._timer.setInterval(1000)
                else:
                    self._status(True, "Checking")
            else:
                self._status(False, "Off")
            return
        worker, runtime = self._worker, self._runtime
        endpoint = worker.endpoint
        stamp = self._stamp
        if self._phase == "reconcile":
            js8, varac, effects_possible, adapter_ready = result
            self._effects_possible = effects_possible
            if not self._current(stamp, endpoint.radio_id):
                return
            if not runtime.coordinator.enabled:
                self._finish_off()
                if self._runtime is not None:
                    unknown = (js8.state is AutoreplyState.UNKNOWN
                               or varac is not None and varac.state is VaracHoldState.UNKNOWN)
                    detail = (varac.detail if varac and varac.state is VaracHoldState.UNKNOWN else js8.detail)
                    if js8.lease_until is not None:
                        seconds = max(0, round(js8.lease_until - time.monotonic()))
                        detail += f" · JS8 lease up to {seconds} s"
                    label = "Recovery needed" if unknown else "Turning off"
                    self._status(self._intent, f"{label} · {detail}" if detail else label)
                return
            runtime.coordinator.set_adapters_ready(adapter_ready)
            label = "Receiving" if self._sample.exchanges else "Ready" if self._sample.clear else "Busy"
            if js8.state is AutoreplyState.HELD:
                label = "JS8 Autoreply held"
            elif js8.state is AutoreplyState.EXTERNALLY_OFF:
                label = "JS8 Autoreply is already off"
            elif js8.state in (AutoreplyState.UNSUPPORTED, AutoreplyState.WAITING):
                label = f"Partial · JS8 Autoreply control unavailable · {js8.detail}"
            elif js8.state not in (AutoreplyState.IDLE,):
                label = f"State unknown · {js8.detail}"
            if runtime.coordinator.mutation_admission(endpoint.resources) is Admission.UNKNOWN and label == "Ready":
                label = "Checking · schedule or receive evidence unavailable"
            if varac is not None:
                if varac.state is VaracHoldState.ROW_CONFIRMED:
                    label += " · Best effort: VarAC cluster row confirmed"
                elif varac.state is not VaracHoldState.IDLE:
                    label += f" · VarAC: {varac.detail}"
                elif varac.detail:
                    if varac.detail == "Another radio owns the cluster hold":
                        label += f" · {varac.detail}"
                    else:
                        label += f" · VarAC: {varac.detail}"
                elif self._sample.varac_idle is None:
                    label += " · VarAC idle state unavailable"
                if endpoint.varac.scope:
                    label += f" · VarAC cluster: {endpoint.varac.scope}"
            elif endpoint.varac_issue:
                label += f" · VarAC setup needed · {endpoint.varac_issue}"
            if self._sample.varac_diagnostic:
                from freqinout.core.varac_diagnostics import reason_text
                detail = reason_text(self._sample.varac_diagnostic)
                if detail:
                    label += f" · VarAC check: {detail}"
            if self._sample.receive_issue:
                label += f" · Receive coverage unavailable · {self._sample.receive_issue}"
            if self._sample.detail and self._sample.app_ready:
                label += f" · {self._sample.detail}"
            self._status(self._intent, label)
            return
        if not self._current(stamp, endpoint.radio_id):
            self._invalidate_failed_sample(runtime, stamp[0])
            return
        self._sample = result
        enabled = runtime.coordinator.enabled
        self._varac_tx_authority = None
        owned_authority = None
        if enabled:
            published = self._scheduler.publish_fldigi_tx_evidence(
                endpoint.radio_id, generation=self._generation, observed_at=result.observed_at,
                clear=result.clear, coverage_ready=result.app_ready and result.receive_coverage,
                fldigi=endpoint.fldigi,
                js8_companion=endpoint.js8, exchange_reasons=result.exchanges,
                exchanges_known=result.exchanges_known,
                fldigi_exchanges_known=result.fldigi_exchanges_known,
                native_js8_clear=result.native_js8_clear,
                activity_blockers=result.blockers,
                varac_diagnostic=result.varac_diagnostic,
            )
            if not published or not result.app_ready:
                runtime.coordinator.set_adapters_ready(False)
            if not published:
                self._invalidate_failed_sample(runtime, stamp[0])
            target = getattr(endpoint, "varac_proxy_target", None)
            reasons = (runtime.coordinator.adapter_hold_reasons(
                endpoint.resources, endpoint.varac_participant or TxParticipant(TxMode.VARAC, str(target))) if target is not None else None)
            if endpoint.varac_proxy is not None and reasons is not None:
                # The proxy arbitrates new and draining connections during NET/NCS.
                reasons = frozenset(reason for reason in reasons if reason.kind not in {"schedule", "ncs"})
            varac_clear = result.receive_coverage and reasons == frozenset()
            if getattr(endpoint.varac_proxy, "stock_flrig", False):
                # Stock per-radio VarAC uses a fresh net check in the proxy.
                # Optional receive observers still protect known traffic.
                # Their absence does not turn an idle radio into a net hold.
                varac_clear = (not result.open_receive and not reasons and
                               not any(reason.response_owner != endpoint.varac_participant for reason in result.exchanges))
            varac_deadline = (result.stock_tx_at or result.observed_at) + 1.5
            if (target is not None and published and result.app_ready and result.tx_clear and varac_clear):
                self._varac_tx_authority = (
                    target, varac_deadline, stamp, endpoint.radio_id, runtime, result.session, endpoint.client,
                )
            if (target is not None and endpoint.varac_proxy is not None and published
                    and result.app_ready and result.companion_tx_idle):
                owned_authority = (
                    target, varac_deadline, self._owned_ptt_stamp, endpoint.radio_id,
                    runtime, result.session, endpoint.client,
                )
            if not result.app_ready and not self._effects_possible:
                self._varac_owned_authority = None
                label = "Unavailable" if endpoint.setup_issue else "Setup needed"
                self._status(self._intent, f"{label} · {result.detail or 'Endpoint state unavailable'}")
                return
        self._varac_owned_authority = owned_authority
        generation = self._generation

        def fresh() -> bool:
            worker.consume_overrides()
            return (self._current(stamp, endpoint.radio_id) and result.app_ready
                    and time.monotonic() - result.observed_at < _MAX_AGE
                    and endpoint.client.connection_session is result.session
                    and not runtime.coordinator.committed_reservations())

        receive_monitoring = endpoint.fldigi_receive is not None or endpoint.js8_receive is not None
        receive_ready = result.receive_coverage or not receive_monitoring

        def ready() -> bool:
            # Schedule-only bindings retain their independent rig/app release
            # checks. Once a receive observer participates, release requires
            # complete coverage, including during Off and rebinding.
            return result.clear and not result.exchanges and receive_ready and fresh()

        def can_hold_js8() -> bool:
            # During a verified FLDigi receive the rig can be unkeyed and JS8
            # idle even though station-wide admission is intentionally busy.
            owned = worker.autoreply.release_pending
            reasons = runtime.coordinator.adapter_hold_reasons(endpoint.resources, endpoint.js8, autoreply=True)
            identified_fldigi = endpoint.fldigi_receive is not None and any(
                reason.kind in {"schedule", "ncs"}
                or (reason in result.exchanges and reason.response_owner == endpoint.fldigi)
                for reason in reasons or ()
            )
            identified_varac = any(reason.response_owner == endpoint.varac_participant
                                   for reason in result.exchanges) if endpoint.varac_participant is not None else False
            if identified_varac:
                return fresh() and (result.companion_tx_idle or owned)
            return fresh() and (receive_ready or owned or identified_fldigi) and (result.tx_clear or owned)

        def release_js8() -> bool:
            # JS8 receive does not require suppressing its own Autoreply.
            # Preserve stricter coverage for VarAC, sends and retunes.
            return ready() or (result.fldigi_receive_idle and result.tx_clear
                               and (result.varac_idle is True or result.varac_passive_clear) and fresh())

        def positive_hold(participant: TxParticipant) -> bool:
            # Explicit net intent or identified traffic supports a passive
            # hold without proving clearance for managed sends and retunes.
            if endpoint.fldigi_receive is None or not result.js8_receive_idle:
                return False
            reasons = runtime.coordinator.adapter_hold_reasons(endpoint.resources, participant)
            return any(reason.kind in {"schedule", "ncs"} or reason in result.exchanges
                       for reason in reasons or ())

        js8 = runtime.adapter_authority(
            endpoint.js8, generation=generation,
            hold_ready=can_hold_js8,
            release_ready=release_js8, autoreply=True,
        )
        varac = None
        if endpoint.varac is not None:
            def cluster_idle() -> bool:
                return fresh() and endpoint.varac.is_idle() is True and fresh()

            def varac_hold_ready() -> bool:
                return (result.tx_clear and (
                    receive_ready or endpoint.varac.hold.release_pending or positive_hold(endpoint.varac.participant)
                ) and cluster_idle())

            def varac_release_ready() -> bool:
                return ready() and cluster_idle()

            varac = runtime.adapter_authority(
                endpoint.varac.participant, generation=generation,
                hold_ready=varac_hold_ready, release_ready=varac_release_ready,
            )
        reasons = (js8.reasons, varac.reasons if varac is not None else frozenset())
        if reasons != self._adapter_reasons or not result.app_ready:
            runtime.coordinator.set_adapters_ready(False)
            self._adapter_reasons = reasons

        def reconcile():
            worker.consume_overrides()
            js8_status = (worker.autoreply_capability if worker.autoreply_capability is not None
                          and not worker.autoreply.release_pending else
                          worker.autoreply.reconcile(js8.reasons, may_hold=js8.may_hold, may_release=js8.may_release))
            varac_status = None
            if varac is not None:
                hold = endpoint.varac.hold
                if isinstance(hold, _VaracClusterContribution):
                    varac_status = hold.reconcile(
                        varac.current_reasons, hold_ready=varac_hold_ready, release_ready=varac_release_ready,
                    )
                else:
                    varac_status = hold.reconcile(
                        varac.reasons, may_hold=varac.may_hold, may_release=varac.may_release,
                    )
            js8_ready = (worker.autoreply_capability is not None and not worker.autoreply.release_pending) or (
                js8_status.state in (AutoreplyState.HELD, AutoreplyState.EXTERNALLY_OFF)
                if js8.reasons else js8_status.state is AutoreplyState.IDLE)
            varac_ready = (varac is None or varac_status.state is
                           (VaracHoldState.ROW_CONFIRMED if varac.reasons else VaracHoldState.IDLE))
            if varac is not None and varac.reasons:
                varac_ready = varac_ready and endpoint.varac.hold.settled
            effects = worker.autoreply.release_pending or (
                endpoint.varac is not None and endpoint.varac.hold.release_pending
            )
            return js8_status, varac_status, effects, js8_ready and varac_ready

        self._phase = "reconcile"
        self._effects_possible = True
        self._future = self._executor.submit(reconcile)
