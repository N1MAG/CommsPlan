"""Read-only transmit activity evidence for the qualified Subspace wire shape."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable
from threading import Lock

from freqinout.core.tx_receive_evidence import ReceiveBatch
from freqinout.radio_interface.js8_api_client import JS8ApiClient, JS8ApiError, JS8ApiMessage


class StockJS8ReceiveTracker:
    """Track recent decoded events without consuming the client's receive stream.

    Register ``on_event`` as a client listener and remove it when disposing the
    endpoint. Activity represents decoded traffic, not an in-progress file or
    proof that the receiver is idle. Each connection starts a fresh baseline.
    """

    def __init__(self, client: JS8ApiClient, *, quiet_seconds: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not 0 < quiet_seconds < float("inf"):
            raise ValueError("quiet_seconds must be finite and positive")
        self._client = client
        self._quiet_seconds = quiet_seconds
        self._clock = clock
        self._lock = Lock()
        self._session = None
        self._last_activity = None
        self._reported_active = False

    def on_event(self, message: JS8ApiMessage) -> None:
        if message.type not in ("RX.ACTIVITY", "RX.DIRECTED", "RX.DIRECTED.ME"):
            return
        text = message.params.get("TEXT") or message.value
        if not isinstance(text, str) or not text.strip():
            return
        session = message.connection_session
        with self._lock:
            if session is None or session is not self._client.connection_session:
                return
            if session is not self._session:
                self._session = session
                self._last_activity = None
                self._reported_active = False
            self._last_activity = self._clock()

    def sample(self) -> ReceiveBatch | None:
        with self._lock:
            session = self._client.connection_session
            if session is None:
                return None
            now = self._clock()
            if session is not self._session:
                self._session = session
                self._last_activity = None
                self._reported_active = False
            active = (self._last_activity is not None
                      and 0 <= now - self._last_activity < self._quiet_seconds)
            terminal = self._reported_active and not active
            self._reported_active = self._reported_active or active
            return ReceiveBatch(
                session, now, frozenset({"decoded-activity"}) if active else frozenset(),
                frozenset({"decoded-activity"}) if terminal else frozenset(), True,
                terminal_confirmed=terminal, active_confirmed=active,
                detail="Recent decoded JS8 activity" if active else "No recent decoded JS8 activity",
            )


@dataclass(frozen=True)
class SubspaceTxEvidence:
    observed_at: float
    active: bool | None
    detail: str = ""
    queue_known: bool = False


class _InvalidTxEvidence(JS8ApiError):
    pass


def read_subspace_tx_evidence(
    client: JS8ApiClient, *, timeout: float = 0.5,
    clock: Callable[[], float] = time.monotonic, deadline: float | None = None,
    stock_only: bool = False,
) -> SubspaceTxEvidence:
    """Check armed UI sends as well as queue, ARQ, and software PTT.

    The observation is scoped to one connection and gives no proof that a
    particular send completed. Callers also need independent rig evidence.
    """
    sampled_at = clock()
    session = client.connection_session
    if session is None:
        return SubspaceTxEvidence(sampled_at, None, "Subspace is disconnected")

    def read(command: str, expected: str) -> dict:
        remaining = timeout if deadline is None else min(timeout, deadline - clock())
        if deadline is not None and remaining < .05:
            raise JS8ApiError("Subspace status deadline expired")
        reply = client.request(command, expect_types=(expected,), timeout_s=remaining, require_id=True)
        if client.connection_session is not session:
            raise JS8ApiError("Subspace changed connection during status sampling")
        if reply.type != expected or reply.params.get("MODE") != "JS8":
            raise _InvalidTxEvidence("Subspace did not verify the JS8 status response")
        return reply.params

    def flags(record: dict, *keys: str) -> bool:
        values = tuple(record.get(key) for key in keys)
        if any(type(value) is not bool for value in values):
            raise _InvalidTxEvidence("Subspace returned incomplete transmit state")
        return any(values)

    def ui_activity() -> bool:
        state = read("UI.GET_SNAPSHOT", "UI.SNAPSHOT").get("STATE")
        if not isinstance(state, dict) or state.get("MODE") != "JS8":
            raise _InvalidTxEvidence("Subspace did not verify its UI transmit mode")
        return flags(state, "TRANSMITTING", "QUEUED")

    def stock_sample() -> SubspaceTxEvidence:
        def request(command: str, expected: str) -> JS8ApiMessage:
            remaining = timeout if deadline is None else min(timeout, deadline - clock())
            if remaining < .05:
                raise JS8ApiError("JS8 status deadline expired")
            result = client.request(command, expect_types=(expected,), timeout_s=remaining)
            if client.connection_session is not session:
                raise JS8ApiError("JS8 changed connection during status sampling")
            return result

        try:
            ptt = request("RIG.GET_PTT", "RIG.PTT_STATUS")
            value = ptt.params.get("PTT", ptt.params.get("PTT_ACTIVE", ptt.value))
            if isinstance(value, bool):
                active = value
            elif str(value).strip().lower() in {"1", "true", "yes", "on", "active", "ptt"}:
                active = True
            elif str(value).strip().lower() in {"0", "false", "no", "off", "inactive", "idle"}:
                active = False
            else:
                raise JS8ApiError("JS8 PTT state is unavailable")
            text_present = False
            try:
                text = request("TX.GET_TEXT", "TX.TEXT")
                content = text.value or text.params.get("TEXT") or ""
                if not isinstance(content, str):
                    raise JS8ApiError("JS8 transmit text is invalid")
                # TX text may be an unsent operator draft. It does not prove
                # queued/keyed TX, and must not hold an unrelated app forever.
                text_present = bool(content.strip())
            except JS8ApiError:
                if client.connection_session is not session:
                    raise
            return SubspaceTxEvidence(sampled_at, active,
                "Limited JS8 queue visibility" + ("; transmit text is present (draft or pending)" if text_present else ""))
        except JS8ApiError as exc:
            return SubspaceTxEvidence(sampled_at, None, str(exc))

    cached = getattr(client, "_cp_tx_stock_profile", None)
    if stock_only or (isinstance(cached, tuple) and len(cached) == 2
                      and cached[0] is session and clock() < cached[1]):
        return stock_sample()
    try:
        first_ui = ui_activity()
        busy = flags(read("STATION.GET_BUSY", "STATION.BUSY"), "BUSY", "PTT", "ARQ_TX_ACTIVE", "ARQ_RX_ACTIVE")
        depth = read("TX.GET_QUEUE_DEPTH", "TX.QUEUE_DEPTH").get("DEPTH")
        if type(depth) is not int or depth < 0:
            raise _InvalidTxEvidence("Subspace returned invalid transmit queue depth")
        final_ui = ui_activity()
        return SubspaceTxEvidence(sampled_at, first_ui or busy or depth > 0 or final_ui, queue_known=True)
    except _InvalidTxEvidence as exc:
        return SubspaceTxEvidence(sampled_at, None, str(exc))
    except JS8ApiError:
        if client.connection_session is not session:
            return SubspaceTxEvidence(sampled_at, None, "JS8 changed connection during status sampling")
        result = stock_sample()
        if result.active is not None:
            # Recheck optional capabilities periodically and on every reconnect.
            try:
                client._cp_tx_stock_profile = (session, clock() + 60.0)
            except (AttributeError, TypeError):
                pass
        return result


@dataclass(frozen=True)
class SubspaceDrainEvidence:
    token: str
    session: object | None
    observed_at: float
    drained: bool | None
    detail: str = ""
    supported: bool = False


def read_subspace_drain_state(
    client: JS8ApiClient, token: str, *, timeout: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
) -> SubspaceDrainEvidence:
    """Read the optional native direct-send barrier, never the stock idle proxy."""
    session = client.connection_session
    if session is None:
        return SubspaceDrainEvidence(token, None, clock(), None, "Subspace is disconnected")
    try:
        reply = client.request(
            "TX.GET_DRAIN_STATE", params={"CP_TX_TOKEN": token},
            expect_types=("TX.DRAIN_STATE",), timeout_s=timeout, require_id=True,
        )
        if client.connection_session is not session:
            raise JS8ApiError("Subspace changed connection during the drain check")
        params = reply.params
        if (reply.type != "TX.DRAIN_STATE" or params.get("MODE") != "JS8"
                or type(params.get("SCHEMA")) is not int or params["SCHEMA"] != 1
                or params.get("CP_TX_TOKEN") != token
                or type(params.get("SEEN")) is not bool or type(params.get("TERMINAL")) is not bool
                or type(params.get("PENDING")) is not bool
                or (params["TERMINAL"] and not params["SEEN"])):
            raise JS8ApiError("Subspace returned unverified drain state")
        if not token or not params["SEEN"]:
            detail = "Subspace has not seen the managed send" if token else ""
            return SubspaceDrainEvidence(token, session, clock(), None, detail, supported=True)
        drained = params["TERMINAL"] and not params["PENDING"]
        return SubspaceDrainEvidence(token, session, clock(), drained, supported=True)
    except JS8ApiError as exc:
        return SubspaceDrainEvidence(token, session, clock(), None, str(exc))



def read_subspace_assembly_state(
    client: JS8ApiClient, *, timeout: float = 0.5, clock: Callable[[], float] = time.monotonic,
    require_audio: bool = False,
) -> ReceiveBatch | None:
    """Probe the candidate's correlated, read-only directed-assembly snapshot."""
    session = client.connection_session
    started = clock()
    if session is None:
        return None
    try:
        reply = client.request(
            "RX.GET_ASSEMBLY_STATE", expect_types=("RX.ASSEMBLY_STATE",),
            timeout_s=timeout, require_id=True,
        )
    except JS8ApiError:
        return None
    params = reply.params
    if (client.connection_session is not session or reply.type != "RX.ASSEMBLY_STATE"
            or params.get("MODE") != "JS8" or type(params.get("SCHEMA")) is not int
            or params["SCHEMA"] != 1 or type(params.get("KNOWN")) is not bool):
        return None

    def valid_id(value: object) -> bool:
        return (isinstance(value, str) and 0 < len(value) <= 20
                and value[0] != "0" and value.isascii() and value.isdecimal())

    active_ids = params.get("ACTIVE")
    entries = params.get("TERMINAL")
    if (not isinstance(active_ids, list) or len(active_ids) > 64 or not all(map(valid_id, active_ids))
            or not isinstance(entries, list) or len(entries) > 64):
        return None
    terminal_ids = set()
    for record in entries:
        if (not isinstance(record, dict) or not valid_id(record.get("ID"))
                or record.get("STATE") not in ("complete", "discarded")):
            return None
        terminal_ids.add(record["ID"])
    active = frozenset(active_ids)
    terminal = frozenset(terminal_ids)
    if len(active) != len(active_ids) or len(terminal) != len(entries) or active & terminal:
        return None
    known = params["KNOWN"] and (not require_audio or params.get("AUDIO_READY") is True)
    process_session = params.get("PROCESS_SESSION")
    if not (isinstance(process_session, str) and len(process_session) == 36
            and all(char in "0123456789abcdef-" for char in process_session)):
        process_session = None
    return ReceiveBatch(session, started, active, terminal, known, process_session=process_session)
