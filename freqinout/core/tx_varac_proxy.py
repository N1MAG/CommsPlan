"""Local FLRig relay for one VarAC instance.

PTT-enabled routes use a separate recovery process. Read-only routes never
start that process.
"""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
import math
from socketserver import ThreadingMixIn
from threading import local, BoundedSemaphore, Lock, Thread
from time import monotonic
from typing import Callable
from urllib.parse import urlsplit
from xmlrpc.client import Fault, dumps, loads

from freqinout.core.tx_varac_ptt_recovery import PTT_METHODS, VaracPttRecovery, flrig_call


_READ_METHODS = frozenset({
    "main.get_version", "rig.get_ptt", "rig.get_vfo", "rig.get_vfoA",
    "rig.get_vfoB", "rig.get_frequency", "rig.get_mode", "rig.get_modeA",
    "rig.get_modeB", "rig.get_xcvr", "rig.get_info", "rig.get_AB",
    "rig.get_split", "rig.get_bw", "rig.get_bws", "rig.get_modes",
    "rig.get_bandwidth", "rig.get_smeter", "rig.get_power",
})
_RETUNE_METHODS = frozenset({
    "main.set_frequency", "rig.set_frequency", "rig.set_vfo", "rig.set_vfoA",
    "rig.set_vfoB", "rig.set_mode", "rig.set_modeA", "rig.set_modeB",
    "rig.set_bandwidth", "rig.set_bw", "rig.set_split", "rig.set_AB",
})
_MAX_REQUEST_BYTES = 65536


@dataclass(frozen=True)
class VaracProxyStatus:
    listening: bool
    owned_ptt: bool
    rejected_attempt: bool
    recovery_needed: bool
    last_error: str
    last_read_at: float | None
    last_ptt_block: str = ""
    ptt_on_seen: bool = False


class _BoundedServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # Rebind a saved port after an orderly restart even while a completed
    # connection is in TIME_WAIT. A live listener still owns its port.
    allow_reuse_address = True

    def __init__(self, address, handler, owner, max_connections):
        self.owner = owner
        self._slots = BoundedSemaphore(max_connections)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(2.0)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= _MAX_REQUEST_BYTES:
                raise ValueError("Invalid request size")
            params, method = loads(self.rfile.read(size))
            value = self.server.owner._dispatch(method, params)
            body = dumps((value,), methodresponse=True, allow_none=True).encode()
        except Fault as error:
            body = dumps(error, allow_none=True).encode()
        except Exception:
            body = dumps(Fault(400, "Invalid or failed request")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class VaracFlrigProxy:
    """One loopback listener with a separate admission decision per radio."""

    def __init__(
        self,
        upstream_url: str,
        admit: Callable[[str, tuple], bool],
        *,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        timeout: float = 0.8,
        max_connections: int = 8,
        bench_ptt: bool = False,
        recovery_directory=None,
        acknowledge_recovery: bool = False,
        authority_until: Callable[[], float] | None = None,
        renewal_until: Callable[[], float] | None = None,
        recovery_executable=None,
        recovery_identity=None,
        require_ptt_ownership: bool = False,
        rf_disabled_stock: bool = False,
        net_active: Callable[[], bool | None] | None = None,
        connection_session: Callable[[], str | None] | None = None,
        connection_diagnostic: Callable[[], str] | None = None,
        forwarding_enabled: Callable[[], bool] | None = None,
        authority_detail: Callable[[], str] | None = None,
        net_deadline: Callable[[], bool | None] | None = None,
        verify_route: Callable[[], object] | None = None,
    ):
        target = urlsplit(upstream_url)
        if target.scheme != "http" or not target.hostname or not target.port:
            raise ValueError("A concrete HTTP FLRig endpoint is required")
        if target.username or target.password or target.path not in ("", "/") or target.query or target.fragment:
            raise ValueError("Invalid FLRig endpoint")
        if listen_host != "127.0.0.1":
            raise ValueError("The proxy listener must use IPv4 loopback")
        if not callable(admit) or not 0 <= listen_port <= 65535 or timeout <= 0 or max_connections < 1:
            raise ValueError("Invalid proxy configuration")
        if net_deadline is not None and (not callable(net_deadline) or net_active is None):
            raise ValueError("A scheduled net deadline requires scoped net callbacks")
        if require_ptt_ownership and not bench_ptt:
            raise ValueError("PTT ownership negotiation requires bench mode")
        if rf_disabled_stock and (
            not bench_ptt or require_ptt_ownership or net_active is None or recovery_directory is None
        ):
            raise ValueError("Stock VarAC forwarding requires a separate isolated RF-disabled plan")
        if net_active is not None and (
            not callable(net_active) or not callable(connection_session) or not bench_ptt
            or not (require_ptt_ownership or rf_disabled_stock) or not callable(authority_until)
        ):
            raise ValueError("Net-only VarAC testing requires scoped radio authority on a qualified bench endpoint")
        self._net_active = net_active
        self._net_deadline = net_deadline
        if verify_route is not None and not callable(verify_route):
            raise ValueError("A native route verifier must be callable")
        self._verify_route = verify_route
        self._last_known_connection = None
        self._net_window_seen = False
        self._observed_off_net = False
        # Empty means confirmed closed. None means unavailable or ambiguous.
        self._connection_session = connection_session
        self._connection_diagnostic = connection_diagnostic
        self._diagnostic_state = local()
        self._verification_diagnostic = ''
        self._draining_session = ""
        self._net_held = False
        self._url = upstream_url
        self._admit = admit
        self._timeout = timeout
        self._lock = Lock()
        self._owned = False
        self._rejected = False
        self._uncertain = False
        self._error = ""
        self._closing = False
        self._last_read_at = None
        self._bench_ptt = bench_ptt
        self._recovery_directory = recovery_directory
        self._acknowledge_recovery = acknowledge_recovery
        self._authority_until = authority_until or (lambda: 0)
        self._renewal_until = renewal_until
        self._recovery_executable = recovery_executable
        self._recovery_identity = recovery_identity
        self._require_ptt_ownership = require_ptt_ownership
        self._rf_disabled_stock = rf_disabled_stock
        self._forwarding_enabled = forwarding_enabled
        self._authority_detail = authority_detail
        self._last_ptt_block = ""
        self._last_ptt_block_logged_at = 0.0
        self._ptt_on_seen = False
        self._recovery = None
        self._server = _BoundedServer((listen_host, listen_port), _RequestHandler, self, max_connections)
        self._thread = None

    @property
    def address(self):
        return self._server.server_address

    @property
    def upstream_address(self) -> tuple[str, int]:
        target = urlsplit(self._url)
        return target.hostname, target.port

    @property
    def stock_flrig(self) -> bool:
        return self._rf_disabled_stock

    def start(self):
        if self._thread is not None or self._closing:
            raise RuntimeError("Proxy cannot be started again")
        try:
            if self._bench_ptt and self._forwarding_enabled is None:
                self._start_recovery_locked()
            thread = Thread(target=self._server.serve_forever, name="varac-flrig-proxy", daemon=True)
            thread.start()
            self._thread = thread
        except BaseException:
            self.close()
            raise

    def _start_recovery_locked(self):
        self._recovery = VaracPttRecovery(
            self._url, self._timeout, state_directory=self._recovery_directory,
            acknowledge_recovery=self._acknowledge_recovery,
            authority_until=self._authority_until,
            renewal_until=self._renewal_until,
            executable=self._recovery_executable, radio_identity=self._recovery_identity,
            bench_ptt=True, require_ptt_ownership=self._require_ptt_ownership,
            isolated_stock=self._rf_disabled_stock,
        )
        if self._recovery.unresolved:
            self._uncertain = True
            self._error = "Previous PTT release is unconfirmed. Verify the radio before acknowledging recovery."

    def _collect_net_recovery_locked(self):
        if self._net_active is None or self._recovery is None:
            return
        code = self._recovery.process.poll()
        if code is None:
            return
        self._recovery.close()
        self._recovery = None
        if code == 0:
            self._owned = False
            self._uncertain = False
            self._error = ""
        else:
            self._uncertain = True
            self._error = "PTT recovery process exited without confirming release"

    @property
    def _verification_diagnostic(self) -> str:
        return getattr(self._diagnostic_state, 'code', '')

    @_verification_diagnostic.setter
    def _verification_diagnostic(self, code: str) -> None:
        self._diagnostic_state.code = code

    @property
    def verification_diagnostic(self) -> str:
        """Calling thread's last check; no lock, I/O or cross-check borrowing."""
        return self._verification_diagnostic

    def _connection_reason_locked(self) -> str:
        from freqinout.core.varac_diagnostics import reason_text
        try:
            code = self._connection_diagnostic() if self._connection_diagnostic else ''
        except Exception:
            code = ''
        return code if reason_text(code) else 'connection_unverified'

    def _observe_connection_locked(self):
        try:
            connection = self._connection_session()
        except Exception:
            self._verification_diagnostic = self._connection_reason_locked()
            raise
        if connection is None:
            self._verification_diagnostic = self._connection_reason_locked()
        if connection is not None:
            self._last_known_connection = connection
        return self._last_known_connection if connection is None and self._last_known_connection else connection

    def autoreply_release_unblocked(self) -> bool:
        """Passive-hold policy only, not verified QSO idle or TX permission."""
        with self._lock:
            return not self._closing and not self._uncertain and not self._owned and not self._last_known_connection

    def known_connection_active(self) -> bool:
        """Cached positive QSO evidence, independent of PTT/admission readiness."""
        with self._lock:
            return bool(self._last_known_connection)

    def _observe_net_window_locked(self, active, connection):
        if active is False:
            self._net_window_seen = False
            self._observed_off_net = True
        elif active is True and not self._net_window_seen:
            # CP may attach during early check-in to an already open QSO.
            # Capture this one session once; subsequent new sessions cannot
            # replace it and the nominal deadline still overrides its drain.
            if not self._observed_off_net:
                self._draining_session = connection or ""
            self._net_window_seen = True

    def _net_write_block_locked(self, *, ptt: bool) -> str:
        if self._net_active is None:
            return ""
        try:
            active = self._net_active()
            if active is True and self._net_deadline is not None:
                deadline = self._net_deadline()
                if deadline is None:
                    return "Scheduled net deadline is unavailable for this radio"
                if deadline is True:
                    self._net_held = True
                    return "This radio is held for scheduled net start"
            if active is False:
                connection = self._observe_connection_locked()
                self._observe_net_window_locked(active, connection)
                if self._net_active() is not False:
                    return "Net state changed during the request"
                self._net_held = False
                self._draining_session = connection or ""
            elif active is not True:
                return "Schedule or net state is unavailable for this radio"
            elif not ptt or self._net_held:
                return "This radio is held for a scheduled net or NCS"
            else:
                connection = self._observe_connection_locked()
                self._observe_net_window_locked(active, connection)
                if connection == "" or (connection is not None and connection != self._draining_session):
                    self._net_held = True
                if connection is None:
                    return "Net active and the existing VarAC link could not be verified"
                if not connection or connection != self._draining_session:
                    return "This radio is held for a scheduled net or NCS"
            deadline = float(self._authority_until())
            if not math.isfinite(deadline) or deadline <= monotonic():
                detail = self._authority_detail() if self._authority_detail is not None else ""
                return detail or "Fresh TX clearance is unavailable for this radio"
        except Exception as exc:
            return f"Could not verify this VarAC route: {exc}"
        return ""

    def schedule_handoff_ready(self, *, net_deadline: bool = False) -> bool | None:
        """Latch deadline holds and verify RF-off; unknown history is not a QSO.

        Does not grant TX authority, release owned PTT, or claim verified QSO
        idle. Retain any positively observed link through telemetry loss.
        """
        with self._lock:
            self._verification_diagnostic = ''
            self._collect_net_recovery_locked()
            if self._closing or self._uncertain or self._net_active is None:
                self._verification_diagnostic = ('proxy_stopping' if self._closing else
                                                 'ptt_recovery' if self._uncertain else 'schedule_unverified')
                return False
            try:
                if net_deadline:
                    # Ignore the QSO state at the deadline, never native route
                    # validation. A stale listener cannot fence a changed INI.
                    if self._verify_route is not None:
                        try:
                            self._verify_route()
                        except Exception:
                            self._verification_diagnostic = self._connection_reason_locked()
                            raise
                    else:
                        self._observe_connection_locked()
                    if self._net_deadline is None or self._net_deadline() is not True or self._net_active() is not True:
                        return False
                    self._net_held = True
                else:
                    connection = self._observe_connection_locked()
                    if connection is not None:
                        self._last_known_connection = connection
                    if self._last_known_connection:
                        return False
                if self._owned:
                    return False
                ptt = self._call("rig.get_ptt", ())
                if type(ptt) not in (bool, int) or ptt != 0:
                    return False
                return (self._net_deadline() is True and self._net_active() is True) if net_deadline else True
            except Exception:
                if not self._verification_diagnostic:
                    self._verification_diagnostic = 'status_unavailable'
                return None

    def _prepare_write_locked(self, *, ptt: bool) -> str:
        if self._net_active is None:
            return ""
        self._collect_net_recovery_locked()
        if self._closing:
            return "Proxy is stopping"
        if self._uncertain:
            return self._error or "Previous PTT release is unconfirmed"
        issue = self._net_write_block_locked(ptt=ptt)
        if issue:
            return issue
        if self._recovery is None:
            try:
                self._start_recovery_locked()
            except (OSError, RuntimeError) as exc:
                self._error = str(exc)
                return f"PTT recovery could not start: {exc}"
        return (self._error or "Previous PTT release is unconfirmed") if self._uncertain else ""

    def net_handoff_ready(self) -> bool:
        """Worker readback. Latch new writes out before declaring the radio ready."""
        with self._lock:
            self._verification_diagnostic = ''
            self._collect_net_recovery_locked()
            try:
                if self._closing or self._uncertain or self._net_active is None:
                    self._verification_diagnostic = ('proxy_stopping' if self._closing else
                                                     'ptt_recovery' if self._uncertain else 'schedule_unverified')
                    return False
                active = self._net_active()
                connection = self._observe_connection_locked()
                self._observe_net_window_locked(active, connection)
                if active is False:
                    if self._net_active() is False:
                        self._net_held = False
                        self._draining_session = connection or ""
                    return False
                if active is not True or connection != "":
                    if active is None:
                        self._verification_diagnostic = 'schedule_unverified'
                    return False
                # Keep writes fenced even if this readback is delayed or the
                # connection source temporarily loses its terminal event.
                self._net_held = True
                if self._owned:
                    return False
                ptt = self._call("rig.get_ptt", ())
                if type(ptt) not in (bool, int) or ptt != 0:
                    return False
                return self._net_active() is True and self._observe_connection_locked() == ""
            except Exception:
                if not self._verification_diagnostic:
                    self._verification_diagnostic = 'status_unavailable'
                return False

    def station_idle(self) -> bool | None:
        """Worker-side link and handoff evidence for the attached radio."""
        with self._lock:
            self._verification_diagnostic = ''
            self._collect_net_recovery_locked()
            if self._closing or self._uncertain or self._net_active is None:
                self._verification_diagnostic = ('proxy_stopping' if self._closing else
                                                 'ptt_recovery' if self._uncertain else 'schedule_unverified')
                return None
            try:
                net = self._net_active()
                if net is False:
                    connection = self._observe_connection_locked()
                    self._observe_net_window_locked(net, connection)
                    if self._net_active() is not False:
                        return False
                    self._draining_session = connection or ""
                    self._net_held = False
                    return None if connection is None else connection == "" and not self._owned
                if net is None:
                    self._verification_diagnostic = 'schedule_unverified'
                    return None
            except Exception:
                if not self._verification_diagnostic:
                    self._verification_diagnostic = 'status_unavailable'
                return None
        return self.net_handoff_ready()

    def status(self) -> VaracProxyStatus:
        with self._lock:
            self._collect_net_recovery_locked()
            recovery_lost = bool(self._recovery is not None and not self._closing
                                 and self._recovery.process.poll() is not None)
            return VaracProxyStatus(
                bool(self._thread and self._thread.is_alive() and not self._closing),
                self._owned, self._rejected, self._uncertain or recovery_lost,
                self._error or ("PTT recovery process exited" if recovery_lost else ""), self._last_read_at,
                self._last_ptt_block, self._ptt_on_seen,
            )

    def _call(self, method, params):
        return flrig_call(self._url, self._timeout, method, params)

    def _write_block_locked(self, method, params, *, ptt: bool) -> str:
        issue = self._prepare_write_locked(ptt=ptt)
        if issue:
            return issue
        if self._closing or self._uncertain:
            return self._error or "Proxy is unavailable"
        if self._recovery is None or (not ptt and self._recovery.process.poll() is not None):
            return "PTT recovery helper is unavailable"
        if ptt and self._rejected:
            return "Waiting for PTT off after a declined request"
        try:
            if self._admit(method, params) is not True:
                return "The VarAC route is not ready"
        except Exception as exc:
            return f"Radio verification failed: {exc}"
        return self._net_write_block_locked(ptt=ptt)

    def _record_ptt_block_locked(self, detail):
        now = monotonic()
        if detail != self._last_ptt_block or now - self._last_ptt_block_logged_at >= 30:
            from freqinout.core.logger import log

            log.warning("VarAC PTT not forwarded on proxy port %s (FLRig %s:%s): %s",
                        self.address[1], *self.upstream_address, detail)
            self._last_ptt_block_logged_at = now
        self._last_ptt_block = detail

    def _dispatch(self, method, params):
        if method in _READ_METHODS:
            if self._closing:
                raise Fault(503, "Proxy is stopping")
            result = self._call(method, params)
            self._last_read_at = monotonic()
            return result
        if method in PTT_METHODS:
            if len(params) != 1 or type(params[0]) not in (int, bool) or params[0] not in (0, 1):
                with self._lock:
                    self._record_ptt_block_locked("Invalid FLRig PTT argument")
                raise Fault(400, "Invalid PTT request")
            return self._ptt(method, bool(params[0]))
        if method in _RETUNE_METHODS:
            with self._lock:
                if not self._bench_ptt or (self._forwarding_enabled is not None and not self._forwarding_enabled()):
                    raise Fault(403, "This VarAC proxy is read-only. Retune was not forwarded.")
                issue = self._write_block_locked(method, params, ptt=False)
                if issue:
                    raise Fault(403, issue)
                return self._call(method, params)
        if isinstance(method, str) and "ptt" in method.casefold():
            with self._lock:
                self._record_ptt_block_locked(f"Unsupported FLRig PTT method: {method[:80]!r}")
        raise Fault(403, "Unsupported FLRig method")

    def _ptt(self, method: str, active: bool):
        with self._lock:
            self._collect_net_recovery_locked()
            if active:
                self._ptt_on_seen = True
                if self._owned:
                    raise Fault(409, "PTT is already active")
                if not self._bench_ptt or (self._forwarding_enabled is not None and not self._forwarding_enabled()):
                    if self._net_active is None:
                        self._rejected = True
                    issue = "This VarAC proxy is read-only. PTT was not forwarded."
                    self._record_ptt_block_locked(issue)
                    raise Fault(403, issue)
                issue = self._write_block_locked(method, (1,), ptt=True)
                if issue:
                    if self._net_active is None:
                        self._rejected = True
                    self._record_ptt_block_locked(issue)
                    raise Fault(403, issue)
                try:
                    reply = self._recovery.request(method, True)
                except Exception as error:
                    self._uncertain = True
                    self._error = f"PTT-on result uncertain: {error}"
                    self._record_ptt_block_locked(self._error)
                    raise Fault(503, "PTT result uncertain")
                self._owned = reply.pending
                if reply.error:
                    self._uncertain = reply.pending
                    self._error = reply.error
                    self._record_ptt_block_locked(reply.error)
                    raise Fault(503, reply.error)
                self._last_ptt_block = ""
                return reply.result
            if self._rejected:
                self._rejected = False
                return 0
            if not self._owned:
                if self._net_active is not None and not self._uncertain:
                    # A denied request has no ownership to release.
                    return 0
                raise Fault(409, "No proxy-owned PTT to release")
            if self._recovery is None:
                raise Fault(503, "PTT-off could not be confirmed")
            return self._release_locked()

    def _release_locked(self):
        try:
            reply = self._recovery.request("rig.set_ptt", False)
            if reply.pending or reply.error:
                raise RuntimeError(reply.error or "PTT-off is not confirmed")
        except Exception as error:
            self._uncertain = True
            self._error = f"PTT-off result uncertain: {error}"
            raise Fault(503, "PTT-off could not be confirmed")
        self._owned = False
        self._uncertain = False
        self._error = ""
        return reply.result

    def stop_owned_ptt(self) -> bool:
        """Worker-side emergency stop for this proxy's claim only."""
        with self._lock:
            self._collect_net_recovery_locked()
            if self._owned and self._recovery is not None:
                self._release_locked()
                return True
            if self._uncertain or self._owned:
                raise RuntimeError("VarAC PTT release could not be confirmed")
            return False

    def close(self):
        with self._lock:
            self._closing = True
            close_reader = getattr(self._connection_session, "close", None)
            if callable(close_reader):
                close_reader()
            self._collect_net_recovery_locked()
            if self._recovery is not None:
                if self._recovery.close():
                    self._owned = False
                    self._uncertain = False
                    self._error = ""
                else:
                    self._uncertain = True
                    self._error = "PTT recovery process did not confirm release"
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=2.0)
        self._server.server_close()
