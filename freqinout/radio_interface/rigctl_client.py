from __future__ import annotations

import logging
import math
import re
import socket
import threading
from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable

from xmlrpc.client import ServerProxy, Transport

from freqinout.core.mode_utils import voice_sideband_for_band

log = logging.getLogger(__name__)


_FLRIG_ENDPOINT_LOCKS_GUARD = threading.Lock()
_FLRIG_ENDPOINT_LOCKS: dict[tuple[str, int], threading.RLock] = {}


def _flrig_endpoint_lock(host: str, port: int) -> threading.RLock:
    """Return the process-wide serialization lock for one FLRig endpoint."""

    key = (str(host or "").strip().casefold() or "127.0.0.1", int(port))
    with _FLRIG_ENDPOINT_LOCKS_GUARD:
        lock = _FLRIG_ENDPOINT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FLRIG_ENDPOINT_LOCKS[key] = lock
        return lock


def _settings_text(settings: object, key: str, default: str = "") -> str:
    try:
        getter = getattr(settings, "get", None)
        if callable(getter):
            return str(getter(key, default) or "").strip()
    except Exception:
        pass
    return str(default or "").strip()


def _settings_int(settings: object, key: str, default: int) -> int:
    try:
        getter = getattr(settings, "get", None)
        if callable(getter):
            value = getter(key, default)
            return int(value if value not in (None, "") else default)
    except Exception:
        pass
    return int(default)


@runtime_checkable
class RigControlClient(Protocol):
    def is_available(self) -> bool:
        ...

    def get_ptt(self) -> bool:
        ...

    def get_vfo_frequency(self) -> Optional[int]:
        ...

    def get_active_vfo(self) -> Optional[str]:
        ...

    def set_frequency(self, cmd: "FrequencyCommand") -> bool:
        ...


@dataclass
class FrequencyCommand:
    """
    Represents a frequency change request to the rig or JS8Call.

    Accepts both the legacy 'frequency_hz' (used by older SchedulerEngine code)
    and the newer 'rig_hz' name. Extra fields (offsets, band, js8 group) are
    ignored by FLRig but passed through by callers for JS8Call where relevant.
    """

    # Preferred field names
    rig_hz: Optional[int] = None
    fldigi_center_hz: Optional[int] = None
    js8_tune_hz: Optional[int] = None
    band: Optional[str] = None

    # Legacy / shared fields
    frequency_hz: Optional[int] = None
    mode: Optional[str] = None
    vfo: Optional[str] = None
    js8_group: Optional[str] = None

    @property
    def hz(self) -> int:
        """
        Return the chosen frequency in Hz, preferring rig_hz but falling back
        to legacy frequency_hz for compatibility.
        """
        if self.rig_hz is not None:
            return int(self.rig_hz)
        if self.frequency_hz is not None:
            return int(self.frequency_hz)
        raise ValueError("FrequencyCommand missing rig_hz/frequency_hz")


class FLRigClient:
    """
    Minimal XML-RPC client for FLRig.

    Default FLRig server address is 127.0.0.1:12345.

    Uses documented XML-RPC methods, for example: :contentReference[oaicite:1]{index=1}
      - main.get_version
      - rig.get_ptt
      - rig.get_vfo
      - rig.set_AB
      - rig.set_verify_frequency
      - rig.set_mode
      - rig.tune
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 12345,
        fldigi_port: int = 7362,
        fldigi_host: Optional[str] = None,
        timeout: float = 0.8,
    ):
        self.host = host
        self.port = port
        self._proxy: Optional[ServerProxy] = None
        self._lock = threading.RLock()
        # Multiple FIO services create short-lived clients for status, launch,
        # and scheduler work.  FLRig serves these through one XML-RPC endpoint,
        # so serialize only callers sharing that exact host/port.  Other radios
        # (and therefore other ports) remain independent.
        self._endpoint_lock = _flrig_endpoint_lock(host, port)
        self.fldigi_port = fldigi_port
        self.fldigi_host = fldigi_host or host
        self._fldigi_proxy: Optional[ServerProxy] = None
        self.timeout = float(timeout)
        self.swr_tx_blocked = None

    def _transport(self) -> Transport:
        timeout = self.timeout

        class TimeoutTransport(Transport):
            def __init__(self, timeout_val: float):
                super().__init__()
                self._timeout_val = timeout_val

            def make_connection(self, host):
                conn = super().make_connection(host)
                try:
                    conn.timeout = self._timeout_val
                except Exception:
                    pass
                return conn

        return TimeoutTransport(timeout)

    # ------------- INTERNAL -------------

    def _connect(self) -> ServerProxy:
        if self._proxy is None:
            url = f"http://{self.host}:{self.port}"
            log.info("Connecting to FLRig XML-RPC at %s", url)
            self._proxy = ServerProxy(url, allow_none=True, transport=self._transport())
        return self._proxy

    def _with_proxy(self, func, *, label: str) -> object:
        """
        Serialize access to the XML-RPC proxy and retry once on transport glitches.
        """
        with self._endpoint_lock:
            with self._lock:
                try:
                    proxy = self._connect()
                    return func(proxy)
                except Exception as e:
                    msg = str(e)
                    if "Request-sent" in msg or "Idle" in msg:
                        log.warning("FLRig XML-RPC transient error during %s; reconnecting.", label)
                        self._proxy = None
                        proxy = self._connect()
                        return func(proxy)
                    raise

    def _connect_fldigi(self) -> Optional[ServerProxy]:
        if self._fldigi_proxy is None:
            url = f"http://{self.fldigi_host}:{self.fldigi_port}"
            try:
                log.info("Connecting to FLDigi XML-RPC at %s", url)
                self._fldigi_proxy = ServerProxy(url, allow_none=True, transport=self._transport())
            except Exception as e:
                log.warning("FLDigi XML-RPC connect failed: %s", e)
                self._fldigi_proxy = None
        return self._fldigi_proxy

    def is_fldigi_available(self) -> bool:
        proxy = self._connect_fldigi()
        if proxy is None:
            return False
        try:
            _ = proxy.modem.get_name()
            return True
        except Exception as e:
            log.debug("FLDigi XML-RPC probe failed: %s", e)
            self._fldigi_proxy = None
            return False

    def get_fldigi_trx_checked(self) -> str:
        """Read FLDigi's transmit state without implying a message receive."""
        # Scheduler and TX Coordination can sample concurrently. Each read
        # owns its connection so it cannot interrupt a modem command.
        url = f"http://{self.fldigi_host}:{self.fldigi_port}"
        with ServerProxy(url, allow_none=True, transport=self._transport()) as proxy:
            state = proxy.main.get_trx_state()
        if state not in ("RX", "TX", "OTHER"):
            raise RuntimeError("FLDigi returned an invalid T/R state")
        return state

    def get_fldigi_receive_checked(self) -> dict:
        """Read the optional native receive observer on the bound FLDigi endpoint."""
        proxy = self._connect_fldigi()
        if proxy is None:
            raise RuntimeError("FLDigi XML-RPC is unavailable")
        try:
            state = proxy.rx.get_file_state()
        except Exception:
            self._fldigi_proxy = None
            raise
        if not isinstance(state, dict):
            raise RuntimeError("FLDigi returned an invalid receive observation")
        return state

    def get_fldigi_activity_checked(self, tail_bytes: int = 4096) -> dict:
        """Read a bounded RX tail and modem state using released, non-consuming APIs."""
        limit = max(64, min(4096, int(tail_bytes)))
        with ServerProxy(f"http://{self.fldigi_host}:{self.fldigi_port}",
                         allow_none=True, transport=self._transport()) as proxy:
            trx = proxy.main.get_trx_state()
            mode = proxy.modem.get_name()
            carrier = proxy.modem.get_carrier()
            length = proxy.text.get_rx_length()
            if type(length) is not int or length < 0:
                raise RuntimeError("FLDigi returned an invalid RX pane length")
            raw = proxy.text.get_rx(max(0, length - limit), min(length, limit)) if length else b""
            final_trx = proxy.main.get_trx_state()
            if final_trx not in ("RX", "TX", "OTHER"):
                raise RuntimeError("FLDigi returned an invalid final T/R state")
            if trx != "TX":
                trx = final_trx
        tail = getattr(raw, "data", raw)
        if isinstance(tail, str):
            tail = tail.encode("utf-8")
        if (not isinstance(tail, bytes) or len(tail) > limit * 4
                or not isinstance(mode, str) or not mode or len(mode) > 128
                or type(carrier) not in (int, float) or not 0 <= carrier <= 100000
                or trx not in ("RX", "TX", "OTHER")):
            raise RuntimeError("FLDigi returned invalid activity state")
        return {"trx": trx, "mode": mode, "offset": int(carrier), "length": length, "tail": tail}

    def get_fldigi_rx_length_checked(self) -> int:
        """Read pane size on a caller-owned worker connection."""
        with ServerProxy(f"http://{self.fldigi_host}:{self.fldigi_port}",
                         allow_none=True, transport=self._transport()) as proxy:
            value = proxy.text.get_rx_length()
        if type(value) is not int or value < 0:
            raise RuntimeError("FLDigi returned an invalid RX pane length")
        return value

    def clear_fldigi_rx_checked(self) -> None:
        """Issue one clear, preserving an ambiguous result for the caller."""
        with ServerProxy(f"http://{self.fldigi_host}:{self.fldigi_port}",
                         allow_none=True, transport=self._transport()) as proxy:
            proxy.text.clear_rx()

    def fldigi_rx_clear_supported(self) -> bool:
        with ServerProxy(f"http://{self.fldigi_host}:{self.fldigi_port}",
                         allow_none=True, transport=self._transport()) as proxy:
            methods = proxy.system.listMethods()
        return isinstance(methods, (list, tuple)) and all(
            name in methods for name in ("text.get_rx_length", "text.clear_rx", "main.get_trx_state")
        )

    def set_fldigi_mode_offset(self, mode: Optional[str], offset_hz: Optional[int]) -> bool:
        return self.set_fldigi_mode_offset_guarded(mode, offset_hz, None)

    def set_fldigi_mode_offset_guarded(self, mode: Optional[str], offset_hz: Optional[int], guard) -> bool:
        proxy = self._connect_fldigi()
        if proxy is None:
            return False
        try:
            if mode:
                if guard is not None and guard():
                    return False
                log.info("Setting FLDigi mode to %s", mode)
                proxy.modem.set_by_name(mode)
            if offset_hz is not None:
                if guard is not None and guard():
                    return False
                log.info("Setting FLDigi carrier offset to %s Hz", offset_hz)
                proxy.modem.set_carrier(int(offset_hz))
            return True
        except Exception as e:
            log.warning("Failed to set FLDigi mode/offset: %s", e)
            self._fldigi_proxy = None
            return False

    def get_net_tuning_state(self) -> dict:
        """Worker-only observed FLRig/FLDigi state for an explicit net action."""
        frequency = self.get_vfo_frequency()
        offset = self.get_fldigi_offset()
        vfo = self.get_active_vfo()
        mode = str(self._with_proxy(lambda p: p.rig.get_mode(), label="get_mode") or "").strip().upper()
        sideband = {"USB": "USB", "DATA-U": "USB", "DIGU": "USB", "PKTUSB": "USB",
                    "LSB": "LSB", "DATA-L": "LSB", "DIGL": "LSB", "PKTLSB": "LSB"}.get(mode, "")
        width = None
        try:
            raw = str(self._with_proxy(lambda p: p.rig.get_bw(), label="get_bw")).strip()
            if re.fullmatch(r"[0-9]+", raw):
                width = int(raw)
        except Exception:
            # Width is optional; never invent a previous width for Restore.
            pass
        return dict(frequency_hz=frequency, audio_offset_hz=offset, vfo=vfo,
                    sideband=sideband, filter_width_hz=width)

    def set_filter_width(self, width_hz: int) -> bool:
        """Request radio filter width through documented FLRig XML-RPC.

        The caller must read back rig.get_bw; a successful RPC is not proof
        that the radio supports or selected the requested width.
        """
        return self.set_filter_width_guarded(width_hz, None)

    def set_filter_width_guarded(self, width_hz: int, guard) -> bool:
        try:
            def send(proxy):
                if guard is not None and guard():
                    return False
                proxy.rig.set_bandwidth(int(width_hz))
                return True
            return self._with_proxy(send, label="set_bandwidth")
        except Exception as exc:
            log.warning("Failed to request FLRig filter width: %s", exc)
            return False

    def get_fldigi_offset(self) -> Optional[int]:
        proxy = self._connect_fldigi()
        if proxy is None:
            return None
        try:
            val = proxy.modem.get_carrier()
            return int(val) if val is not None else None
        except Exception as e:
            log.debug("Failed to read FLDigi carrier offset: %s", e)
            self._fldigi_proxy = None
            return None

    def get_fldigi_mode(self) -> Optional[str]:
        proxy = self._connect_fldigi()
        if proxy is None:
            return None
        try:
            mode = proxy.modem.get_name()
            return str(mode).strip() if mode else None
        except Exception as e:
            log.debug("Failed to read FLDigi mode: %s", e)
            self._fldigi_proxy = None
            return None

    def _set_fldigi_wfhz(self, offset_hz: Optional[int]) -> None:
        """
        Best-effort FLDigi waterfall offset via XML-RPC using the documented
        script syntax: FLDIGI.WFHZ:<offset>. Non-fatal if FLDigi is unavailable.
        Tries both "fldigi.main.shell" and fallback "main.shell".
        """
        if offset_hz is None:
            return
        proxy = self._connect_fldigi()
        if proxy is None:
            return
        cmd = f"FLDIGI.WFHZ:{int(offset_hz)}"
        for path in ("fldigi.main.shell", "main.shell"):
            try:
                fn = proxy
                for part in path.split("."):
                    fn = getattr(fn, part)
                fn(cmd)
                log.info("Set FLDigi WFHZ via %s to %s Hz", path, offset_hz)
                return
            except Exception as e:
                log.debug("FLDigi WFHZ via %s failed: %s", path, e)
        log.warning("Failed to set FLDigi WFHZ to %s Hz (all paths tried).", offset_hz)

    # ------------- STATUS METHODS -------------

    def is_available(self) -> bool:
        """
        Quick health check: ask FLRig for its version.
        """
        try:
            self._with_proxy(lambda p: p.main.get_version(), label="get_version")
            return True
        except Exception as e:
            log.debug("FLRig not available: %s", e)
            return False

    def get_ptt(self) -> bool:
        """
        Returns True if FLRig reports PTT active (transmitting).
        """
        try:
            return self.get_ptt_checked()
        except Exception as e:
            log.warning("Failed to get PTT from FLRig: %s", e)
            return False

    def get_ptt_checked(self) -> bool:
        """Return PTT or raise so safety callers can distinguish read failure."""

        state = self._with_proxy(lambda p: p.rig.get_ptt(), label="get_ptt")
        if type(state) not in (int, bool) or state not in (0, 1):
            raise RuntimeError("FLRig returned unverified PTT state")
        return bool(state)

    def get_swr_ratio(self) -> float:
        # FLRig's lowercase get_swrmeter is a scaled meter, not a ratio.
        return _parse_swr_ratio(self._with_proxy(lambda p: p.rig.get_SWR(), label="get_SWR"))

    def request_tx_stop(self) -> None:
        self._with_proxy(lambda p: p.rig.set_ptt(0), label="stop_tx")

    def get_swr_tx_frequency(self) -> Optional[int]:
        # The SWR worker calls this only after a fresh TX-time sample.
        # FLRig selects the TX VFO from get_vfo while PTT is asserted.
        return self.get_vfo_frequency()

    def confirm_swr_clear(self) -> bool:
        # The server can return its cached PTT bit while the radio is offline.
        self.get_swr_ratio()
        return self.get_ptt_checked() is False

    def get_vfo_frequency(self) -> Optional[int]:
        """
        Returns the current VFO frequency in Hz, or None on failure.
        """
        try:
            freq_str = self._with_proxy(
                lambda p: p.rig.get_vfo(),
                label="get_vfo",
            )  # documented as "return current VFO in Hz" :contentReference[oaicite:2]{index=2}
            return int(float(freq_str))
        except Exception as e:
            log.warning("Failed to get VFO frequency from FLRig: %s", e)
            return None

    def get_radio_mode(self) -> Optional[str]:
        try:
            return str(self._with_proxy(lambda p: p.rig.get_mode(), label="get_mode") or "").strip() or None
        except Exception:
            return None

    def get_transceiver_name(self) -> Optional[str]:
        """Return FLRig's online transceiver name, or None when it is offline.

        FLRig's ``rig.get_vfo`` method returns a fallback frequency even when
        its transceiver is offline.  ``rig.get_xcvr`` is the documented
        online-state-aware method: FLRig returns an empty string while its
        internal transceiver connection is not online.
        """

        try:
            raw = self._with_proxy(lambda p: p.rig.get_xcvr(), label="get_xcvr")
            name = str(raw or "").strip()
            return name or None
        except Exception as e:
            log.warning("Failed to get transceiver identity from FLRig: %s", e)
            return None

    def get_launch_readback(self) -> tuple[Optional[str], Optional[int]]:
        """Return the standard FLRig identity/frequency launch proof.

        ``rig.get_xcvr`` and ``rig.get_vfo`` are established XML-RPC methods
        present in FLRig 2.0.8 and later.  Read both in one endpoint-serialized
        transaction so FIO's scheduler and launch/status workers cannot overlap
        requests to the same FLRig instance.  Deliberately do not send a raw
        CAT command here: launch readiness must not compete with FLRig's radio
        polling queue or depend on a model-specific CAT response deadline.
        """

        try:
            def _read(proxy: ServerProxy) -> tuple[object, object]:
                raw_name = proxy.rig.get_xcvr()
                if not str(raw_name or "").strip():
                    return raw_name, None
                return raw_name, proxy.rig.get_vfo()

            raw_name, raw_frequency = self._with_proxy(
                _read,
                label="launch_readback",
            )
            name = str(raw_name or "").strip() or None
            if not name:
                return None, None
        except Exception as e:
            log.warning("Failed FLRig launch readback: %s", e)
            return None, None
        try:
            frequency = int(float(raw_frequency))
        except (TypeError, ValueError):
            return name, None
        return name, frequency if frequency > 0 else None

    def get_live_transceiver_name(self) -> Optional[str]:
        """Return the transceiver name after any supported fresh CAT proof.

        FLRig retains its internal online flag after some already-initialized
        radios are subsequently powered off.  Its FTdx10 and FT710 drivers use
        the read-only Yaesu ``ID;`` command for their own initialization check,
        and ``rig.cat_string`` exposes the actual response rather than a cached
        display value.  Require that fresh response for those two drivers.
        Other drivers retain the nonempty online identity check until an
        equally safe model-specific proof is defined.
        """

        name = self.get_transceiver_name()
        if not name:
            return None
        normalized_name = re.sub(r"[^A-Z0-9]", "", name.upper())
        if normalized_name not in {"FTDX10", "FT710"}:
            return name
        try:
            raw = self._with_proxy(
                lambda p: p.rig.cat_string("ID;"),
                label="cat_identity",
            )
            response = str(raw or "").strip().upper()
            if response and "NO RESPONSE" not in response and "ID" in response:
                return name
        except Exception as e:
            log.warning("Failed live transceiver identity check through FLRig: %s", e)
        return None

    def get_active_vfo(self) -> Optional[str]:
        """
        Returns the active FLRig VFO ("A" or "B"), or None on failure.
        """
        try:
            raw = self._with_proxy(lambda p: p.rig.get_AB(), label="get_AB")
            vfo = str(raw or "").strip().upper()[:1]
            return vfo if vfo in {"A", "B"} else None
        except Exception as e:
            log.debug("Failed to get active VFO from FLRig: %s", e)
            return None

    # ------------- CONTROL METHODS -------------

    @staticmethod
    def _normalize_rig_mode(mode: Optional[str], band: Optional[str]) -> Optional[str]:
        txt = str(mode or "").strip()
        if not txt:
            return None
        up = txt.upper()
        if up in {"USB", "LSB"}:
            return up
        if up in {"SSB", "VOICE"}:
            return voice_sideband_for_band(band)
        if up in {"DIGI", "DIGITAL", "DATA"}:
            # FLRig expects explicit data mode labels, not "DIGI".
            return "DATA-U"
        return txt

    def set_frequency_guarded(self, cmd: FrequencyCommand, guard) -> bool:
        return self.set_frequency(cmd, mutation_guard=guard)

    def set_frequency(self, cmd: FrequencyCommand, *, mutation_guard=None) -> bool:
        """
        Set rig frequency (and optionally mode/VFO) via FLRig.
        """
        try:
            def _do_set(p):
                freq_hz = cmd.hz
                freq = float(freq_hz)
                target_vfo = cmd.vfo if cmd.vfo in ("A", "B") else None

                def _set_vfo(vfo: str) -> None:
                    log.info("Setting FLRig VFO to %s", vfo)
                    if mutation_guard and mutation_guard():
                        raise RuntimeError("Radio mutation held by safety/authority check")
                    p.rig.set_AB(vfo)

                def _set_mode(mode_cmd: str, vfo: Optional[str]) -> None:
                    if vfo == "A":
                        try:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_verify_modeA(mode_cmd)
                            return
                        except Exception:
                            try:
                                if mutation_guard and mutation_guard():
                                    raise RuntimeError("Radio mutation held by safety/authority check")
                                p.rig.set_modeA(mode_cmd)
                                return
                            except Exception:
                                pass
                    elif vfo == "B":
                        try:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_verify_modeB(mode_cmd)
                            return
                        except Exception:
                            try:
                                if mutation_guard and mutation_guard():
                                    raise RuntimeError("Radio mutation held by safety/authority check")
                                p.rig.set_modeB(mode_cmd)
                                return
                            except Exception:
                                pass
                    try:
                        if mutation_guard and mutation_guard():
                            raise RuntimeError("Radio mutation held by safety/authority check")
                        p.rig.set_verify_mode(mode_cmd)
                    except Exception:
                        if mutation_guard and mutation_guard():
                            raise RuntimeError("Radio mutation held by safety/authority check")
                        p.rig.set_mode(mode_cmd)

                def _set_frequency(freq_val: float, vfo: Optional[str]) -> None:
                    if vfo == "A":
                        try:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_verify_vfoA(freq_val)
                            return
                        except Exception:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_vfoA(freq_val)
                            return
                    if vfo == "B":
                        try:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_verify_vfoB(freq_val)
                            return
                        except Exception:
                            if mutation_guard and mutation_guard():
                                raise RuntimeError("Radio mutation held by safety/authority check")
                            p.rig.set_vfoB(freq_val)
                            return
                    try:
                        if mutation_guard and mutation_guard():
                            raise RuntimeError("Radio mutation held by safety/authority check")
                        p.rig.set_verify_frequency(freq_val)
                    except Exception:
                        if mutation_guard and mutation_guard():
                            raise RuntimeError("Radio mutation held by safety/authority check")
                        p.rig.set_frequency(freq_val)

                def _readback_frequency(vfo: Optional[str]) -> int:
                    if vfo == "A":
                        try:
                            return int(float(p.rig.get_vfoA()))
                        except Exception:
                            pass
                    elif vfo == "B":
                        try:
                            return int(float(p.rig.get_vfoB()))
                        except Exception:
                            pass
                    return int(float(p.rig.get_vfo()))

                # Select target VFO first so subsequent mode/frequency calls apply
                # to the intended side.
                if target_vfo:
                    _set_vfo(target_vfo)

                mode_cmd = self._normalize_rig_mode(cmd.mode, cmd.band)
                if mode_cmd:
                    log.info("Setting FLRig mode to %s", mode_cmd)
                    _set_mode(mode_cmd, target_vfo)

                # Apply frequency after mode so rigs with band-stack-per-mode do
                # not drift off the requested target frequency.
                log.info("Setting FLRig frequency to %d Hz", freq_hz)
                _set_frequency(freq, target_vfo)

                # Re-assert selected VFO; some rigs can flip active side during
                # mode/frequency writes.
                if target_vfo:
                    try:
                        _set_vfo(target_vfo)
                    except Exception:
                        pass
                    active_mismatch = False
                    try:
                        active_raw = str(p.rig.get_AB() or "").strip().upper()
                        active_vfo = active_raw[:1] if active_raw else ""
                        if active_vfo in {"A", "B"} and active_vfo != target_vfo:
                            active_mismatch = True
                    except Exception:
                        active_mismatch = False

                # Explicit readback check so scheduler can back off when rig does
                # not converge to requested frequency.
                try:
                    verify_hz = _readback_frequency(target_vfo)
                except Exception as e:
                    log.warning("Failed to verify FLRig frequency readback: %s", e)
                    return False
                if abs(verify_hz - freq_hz) > 20:
                    log.warning(
                        "FLRig frequency verify mismatch: target=%dHz readback=%dHz",
                        freq_hz,
                        verify_hz,
                    )
                    return False
                if target_vfo and active_mismatch:
                    log.warning(
                        "FLRig VFO verify mismatch: target=%s readback=%s (frequency verified on target VFO)",
                        target_vfo,
                        active_vfo,
                    )
                return True

            return bool(self._with_proxy(_do_set, label="set_frequency"))
        except Exception as e:
            log.error("Failed to set frequency via FLRig: %s", e)
            return False

    def tune(self) -> bool:
        return self.tune_guarded(None)

    def tune_guarded(self, guard) -> bool:
        """
        Ask FLRig to run the rig's tune function (if supported).
        """
        try:
            log.info("Invoking FLRig tune()")
            def send(proxy):
                if self.swr_tx_blocked is not None and self.swr_tx_blocked():
                    return False
                if guard is not None and guard():
                    return False
                proxy.rig.tune()
                return True
            return self._with_proxy(send, label="tune")
        except Exception as e:
            log.error("Failed to start tune via FLRig: %s", e)
            return False


class RigctldClient:
    """
    Minimal Hamlib rigctld TCP client.

    Uses single-command request/response exchanges with short timeouts so an
    unavailable endpoint fails safely without blocking the UI for long periods.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4532,
        timeout: float = 0.8,
        fldigi_host: Optional[str] = None,
        fldigi_port: Optional[int] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._lock = threading.RLock()
        self._fldigi_client = (FLRigClient(fldigi_host=fldigi_host or host,
                                          fldigi_port=fldigi_port, timeout=timeout)
                               if fldigi_port is not None else None)

    def is_fldigi_available(self) -> bool:
        return bool(self._fldigi_client and self._fldigi_client.is_fldigi_available())

    def get_fldigi_mode(self) -> Optional[str]:
        return self._fldigi_client.get_fldigi_mode() if self._fldigi_client else None

    def get_fldigi_trx_checked(self) -> str:
        if self._fldigi_client is None:
            raise RuntimeError("FLDigi XML-RPC is unavailable")
        return self._fldigi_client.get_fldigi_trx_checked()

    def get_fldigi_offset(self) -> Optional[int]:
        return self._fldigi_client.get_fldigi_offset() if self._fldigi_client else None

    def set_fldigi_mode_offset(self, mode: Optional[str], offset_hz: Optional[int]) -> bool:
        return bool(self._fldigi_client and self._fldigi_client.set_fldigi_mode_offset(mode, offset_hz))

    def set_fldigi_mode_offset_guarded(self, mode: Optional[str], offset_hz: Optional[int], guard) -> bool:
        return bool(self._fldigi_client and self._fldigi_client.set_fldigi_mode_offset_guarded(mode, offset_hz, guard))

    @staticmethod
    def _normalize_rig_mode(mode: Optional[str], band: Optional[str]) -> Optional[str]:
        txt = str(mode or "").strip()
        if not txt:
            return None
        up = txt.upper()
        if up in {"USB", "LSB", "CW", "FM", "AM", "RTTY"}:
            return up
        if up in {"SSB", "VOICE"}:
            return voice_sideband_for_band(band)
        if up in {"DIGI", "DIGITAL", "DATA", "DATA-U", "DATAU", "PKTUSB"}:
            return "PKTUSB"
        if up in {"DATA-L", "DATAL", "PKTLSB"}:
            return "PKTLSB"
        return up

    def _request_lines_locked(self, command: str) -> list[str]:
        cmd_txt = str(command or "").strip()
        if not cmd_txt:
            raise ValueError("rigctld command cannot be empty")
        payload = (cmd_txt + "\n").encode("utf-8", errors="ignore")
        chunks: list[bytes] = []
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.settimeout(self.timeout)
            sock.sendall(payload)
            try:
                sock.shutdown(socket.SHUT_WR)
            except Exception:
                pass
            while True:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8", errors="ignore")
        return [line.strip() for line in raw.splitlines() if line.strip()]

    @staticmethod
    def _rprt_code(lines: list[str]) -> Optional[int]:
        for line in reversed(lines):
            txt = str(line or "").strip()
            if not txt.upper().startswith("RPRT"):
                continue
            parts = txt.split()
            if len(parts) < 2:
                return None
            try:
                return int(parts[1])
            except Exception:
                return None
        return None

    def _command_ok_locked(self, command: str, *, label: str) -> bool:
        lines = self._request_lines_locked(command)
        rprt = self._rprt_code(lines)
        if rprt is not None:
            if rprt == 0:
                return True
            log.debug("rigctld %s failed with RPRT %s", label, rprt)
            return False
        return bool(lines)

    def _scalar_response_locked(self, command: str, *, label: str) -> Optional[str]:
        lines = self._request_lines_locked(command)
        rprt = self._rprt_code(lines)
        if rprt not in (None, 0):
            log.debug("rigctld %s failed with RPRT %s", label, rprt)
            return None
        for line in lines:
            txt = str(line or "").strip()
            if txt and not txt.upper().startswith("RPRT"):
                return txt
        return None

    @staticmethod
    def _parse_first_int(text: Optional[str]) -> Optional[int]:
        txt = str(text or "").strip()
        if not txt:
            return None
        match = re.search(r"(-?\d+(?:\.\d+)?)", txt)
        if not match:
            return None
        try:
            return int(round(float(match.group(1))))
        except Exception:
            return None

    def is_available(self) -> bool:
        try:
            return self.get_vfo_frequency() is not None
        except Exception:
            return False

    def get_ptt(self) -> bool:
        with self._lock:
            try:
                return self.get_ptt_checked()
            except Exception as e:
                log.debug("Failed to get PTT from rigctld: %s", e)
                return False

    def get_ptt_checked(self) -> bool:
        """Return PTT or raise so safety callers can distinguish read failure."""

        with self._lock:
            raw = self._scalar_response_locked("t", label="get_ptt")
            value = raw.strip() if isinstance(raw, str) else None
            if value not in ("0", "1", "2", "3"):
                raise RuntimeError("rigctld returned unverified PTT state")
            return value != "0"

    def get_swr_ratio(self) -> float:
        with self._lock:
            return _parse_swr_ratio(self._scalar_response_locked("l SWR", label="get_swr"))

    def request_tx_stop(self) -> None:
        with self._lock:
            if self._rprt_code(self._request_lines_locked("T 0")) != 0:
                raise RuntimeError("rigctld did not acknowledge PTT off")

    def get_forward_power_watts(self) -> float:
        with self._lock:
            value = float(self._scalar_response_locked("l RFPOWER_METER_WATTS", label="get_rf_power"))
        if not math.isfinite(value) or value < 0:
            raise RuntimeError("rigctld returned invalid forward power")
        return value

    def get_vfo_frequency(self) -> Optional[int]:
        with self._lock:
            try:
                raw = self._scalar_response_locked("f", label="get_frequency")
                return self._parse_first_int(raw)
            except Exception as e:
                log.debug("Failed to get VFO frequency from rigctld: %s", e)
                return None

    def get_active_vfo(self) -> Optional[str]:
        with self._lock:
            try:
                raw = self._scalar_response_locked("v", label="get_vfo")
                txt = str(raw or "").strip().upper()
                if "VFOA" in txt or txt == "A":
                    return "A"
                if "VFOB" in txt or txt == "B":
                    return "B"
            except Exception as e:
                log.debug("Failed to get active VFO from rigctld: %s", e)
            return None

    def get_radio_mode(self) -> Optional[str]:
        with self._lock:
            try:
                return self._scalar_response_locked("m", label="get_mode")
            except Exception:
                return None

    def _set_vfo_locked(self, vfo: Optional[str]) -> bool:
        target = str(vfo or "").strip().upper()
        if target not in {"A", "B"}:
            return True
        hamlib_vfo = "VFOA" if target == "A" else "VFOB"
        return self._command_ok_locked(f"V {hamlib_vfo}", label="set_vfo")

    def _set_mode_locked(self, mode: Optional[str], band: Optional[str]) -> bool:
        mode_cmd = self._normalize_rig_mode(mode, band)
        if not mode_cmd:
            return True
        return self._command_ok_locked(f"M {mode_cmd} 0", label="set_mode")

    def set_frequency_guarded(self, cmd: FrequencyCommand, guard) -> bool:
        return self.set_frequency(cmd, mutation_guard=guard)

    def set_frequency(self, cmd: FrequencyCommand, *, mutation_guard=None) -> bool:
        freq_hz = cmd.hz
        with self._lock:
            try:
                if mutation_guard and mutation_guard():
                    return False
                if not self._set_vfo_locked(cmd.vfo):
                    log.warning("rigctld VFO select failed for target=%s", cmd.vfo)
                    return False
                if mutation_guard and mutation_guard():
                    return False
                if not self._set_mode_locked(cmd.mode, cmd.band):
                    log.warning("rigctld mode apply failed for mode=%s band=%s", cmd.mode, cmd.band)
                if mutation_guard and mutation_guard():
                    return False
                if not self._command_ok_locked(f"F {int(freq_hz)}", label="set_frequency"):
                    return False
                verify_hz = self._parse_first_int(self._scalar_response_locked("f", label="verify_frequency"))
                if verify_hz is None:
                    log.warning("rigctld frequency verify readback failed after set.")
                    return False
                if abs(int(verify_hz) - int(freq_hz)) > 20:
                    log.warning(
                        "rigctld frequency verify mismatch: target=%dHz readback=%dHz",
                        freq_hz,
                        verify_hz,
                    )
                    return False
                return True
            except Exception as e:
                log.error("Failed to set frequency via rigctld: %s", e)
                return False


def _parse_swr_ratio(raw) -> float:
    if isinstance(raw, bool):
        raise RuntimeError("Invalid SWR ratio")
    try:
        ratio = float(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("SWR ratio is unavailable") from exc
    if math.isnan(ratio) or ratio < 1.0:
        raise RuntimeError("SWR ratio is unavailable")
    return ratio


def flrig_client_from_settings(settings: object) -> FLRigClient:
    """
    Build an FLRig client from persisted settings.
    """
    host = _settings_text(settings, "flrig_host", "127.0.0.1") or "127.0.0.1"
    port = _settings_int(settings, "flrig_port", 12345)
    fldigi_port = _settings_int(settings, "fldigi_port", 7362)
    fldigi_host = _settings_text(settings, "fldigi_host", "") or None
    return FLRigClient(host=host, port=port, fldigi_port=fldigi_port, fldigi_host=fldigi_host)


def rigctld_client_from_settings(settings: object) -> RigctldClient:
    host = _settings_text(settings, "rig_host", "127.0.0.1") or "127.0.0.1"
    port = _settings_int(settings, "rig_port", 4532)
    return RigctldClient(host=host, port=port,
                        fldigi_host=_settings_text(settings, "fldigi_host", "127.0.0.1"),
                        fldigi_port=_settings_int(settings, "fldigi_port", 7362)
                        if getattr(settings, "get", lambda _key, default: default)("use_fldigi", False) else None)


def legacy_radio_control_is_configured(settings: object) -> bool:
    """Form defaults are not permission to contact a station-level rig endpoint."""
    backend = _settings_text(settings, "control_via", "").upper()
    if backend and backend not in {"FLRIG", "RIGCTLD"}:
        return False
    family = backend or "FLRIG"
    prefix, port_key, default_port = ("flrig", "flrig_port", 12345) if family == "FLRIG" else ("rig", "rig_port", 4532)
    enabled = getattr(settings, "get", lambda _key, default=None: default)(
        "use_flrig" if family == "FLRIG" else "use_rigctld", None)
    if enabled not in (None, ""):
        return str(enabled).strip().casefold() in {"true", "1", "yes", "on"}
    host = _settings_text(settings, prefix + "_host", "").casefold()
    return bool(backend or _settings_text(settings, "path_flrig" if family == "FLRIG" else "path_rigctld", "")
                or host not in {"", "localhost", "127.0.0.1", "::1", "[::1]"}
                or _settings_int(settings, port_key, default_port) != default_port)


def rig_control_client_from_settings(settings: object) -> Optional[RigControlClient]:
    backend = _settings_text(settings, "control_via", "FLRig").upper()
    if backend == "FLRIG":
        return flrig_client_from_settings(settings)
    if backend == "RIGCTLD":
        return rigctld_client_from_settings(settings)
    return None
