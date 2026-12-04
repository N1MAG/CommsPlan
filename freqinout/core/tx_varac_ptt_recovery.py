"""Process-isolated FLRig PTT ownership for the RF-disabled bench."""

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4
from xmlrpc.client import ServerProxy, Transport

from freqinout.core.config_paths import get_station_state_dir, prepare_station_state_dir


PTT_METHODS = frozenset({"rig.set_ptt", "rig.set_ptt_fast", "rig.set_verify_ptt"})
_HEARTBEAT_INTERVAL = 0.25
_HEARTBEAT_TIMEOUT = 1.5


def recovery_state_directory():
    directory = get_station_state_dir()
    from freqinout.core.config_paths import get_station_state_dir as current_station_state_dir

    if directory == current_station_state_dir():
        prepare_station_state_dir()
    return directory / "varac-ptt-recovery"


def unresolved_flrig_ports(directory):
    """Read durable bench markers without claiming or altering PTT."""
    ports = []
    for marker in Path(directory).glob("flrig-*.state"):
        port = marker.stem.removeprefix("flrig-")
        if not port.isdecimal() or not 0 < int(port) < 65536:
            continue
        try:
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                unresolved = handle.read(16) != b"clear\n"
        except OSError:
            unresolved = True
        if unresolved:
            ports.append(int(port))
    return frozenset(ports)


class NoReplayTransport(Transport):
    def __init__(self, timeout):
        super().__init__()
        self._timeout = timeout

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = self._timeout
        return connection

    def request(self, host, handler, request_body, verbose=False):
        return self.single_request(host, handler, request_body, verbose)


def flrig_call(url, timeout, method, params=()):
    with ServerProxy(url, transport=NoReplayTransport(timeout), allow_none=True) as proxy:
        return getattr(proxy, method)(*params)


@dataclass(frozen=True)
class PttReply:
    pending: bool
    error: str = ""
    result: object = None


def _send(channel, message):
    channel.sendall(json.dumps(message).encode() + b"\n")


def _receive(channel):
    data = bytearray()
    while len(data) < 4096:
        chunk = channel.recv(1)
        if not chunk:
            return None
        if chunk == b"\n":
            return json.loads(data)
        data.extend(chunk)
    raise ValueError("Invalid PTT recovery message")


class VaracPttRecovery:
    """Private socket lifetime follows the desktop process, even on SIGKILL."""

    def __init__(self, url, timeout, *, authority_until, state_directory=None,
                 acknowledge_recovery=False, executable=None, radio_identity=None, bench_ptt=False,
                 require_ptt_ownership=False, renewal_until=None, isolated_stock=False):
        if os.name != "posix":
            raise RuntimeError("The FLRig recovery bench requires POSIX descriptor inheritance")
        if urlsplit(url).hostname != "127.0.0.1":
            raise ValueError("The PTT recovery bench requires an IPv4 loopback rig endpoint")
        if require_ptt_ownership and not bench_ptt:
            raise ValueError("PTT ownership negotiation requires bench mode")
        if isolated_stock and (not bench_ptt or require_ptt_ownership or state_directory is None):
            raise ValueError("Stock PTT recovery requires an isolated RF-disabled endpoint and state directory")
        if renewal_until is not None and (
            not (require_ptt_ownership or isolated_stock) or not callable(renewal_until)
        ):
            raise ValueError("Separate renewal requires a renewal callback and an isolated or leased PTT path")
        mode = "owned-bench-ptt" if require_ptt_ownership else "bench-ptt" if bench_ptt else "acknowledge-only"
        directory = Path(state_directory or recovery_state_directory()).resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._authority_until = authority_until
        self._renewal_until = renewal_until
        self._pending = False
        command = ([str(executable or sys.executable), "--varac-ptt-recovery"]
                   if executable or getattr(sys, "frozen", False)
                   else [sys.executable, "-m", __name__])
        parent, child = socket.socketpair()
        parent.settimeout(max(2.0, 3 * timeout + 0.5))
        try:
            self.process = subprocess.Popen(
                [*command, str(child.fileno()), url, str(timeout), str(directory),
                 json.dumps(radio_identity), mode],
                pass_fds=(child.fileno(),), start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            )
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self._channel = parent
        self._io = Lock()
        self._stop = Event()
        self._heartbeat = None
        try:
            ready = _receive(parent)
            if not ready or ready.get("ready") is not True:
                raise RuntimeError((ready or {}).get("error", "PTT recovery process failed to start"))
            if renewal_until is not None and not isolated_stock and ready.get("ownership_version") != 2:
                raise RuntimeError("Separate renewal requires a version 2 FLRig ownership endpoint")
            self.unresolved = ready.get("unresolved") is True
            if acknowledge_recovery:
                reply = PttReply(*self._exchange(["acknowledge", False, 0]))
                if reply.error:
                    raise RuntimeError(reply.error)
                self.unresolved = False
            self._heartbeat = Thread(target=self._keep_alive, name="varac-ptt-heartbeat", daemon=True)
            self._heartbeat.start()
        except BaseException:
            self.close()
            raise

    def request(self, method, active):
        with self._io:
            deadline = self._deadline(self._authority_until) if active else 0
            reply = PttReply(*self._exchange([method, active, deadline]))
            self._pending = reply.pending
            return reply

    @staticmethod
    def _deadline(authority):
        try:
            deadline = float(authority())
            return deadline if math.isfinite(deadline) else 0
        except Exception:
            return 0

    def _keep_alive(self):
        while not self._stop.wait(_HEARTBEAT_INTERVAL):
            with self._io:
                if self._stop.is_set():
                    return
                try:
                    authority = self._renewal_until if self._pending and self._renewal_until else self._authority_until
                    self._pending = self._exchange(["heartbeat", False, self._deadline(authority)])[0]
                except (OSError, ValueError, RuntimeError):
                    return

    def _exchange(self, message):
        if self._channel is None:
            raise RuntimeError("PTT recovery process is unavailable")
        try:
            _send(self._channel, message)
            reply = _receive(self._channel)
            if reply is None:
                raise RuntimeError("PTT recovery process disconnected")
            return reply
        except (OSError, ValueError, RuntimeError):
            # Closing signals EOF. The child can still complete cleanup if
            # its last upstream command was in flight when the link failed.
            self._channel.close()
            self._channel = None
            raise

    def close(self):
        self._stop.set()
        with self._io:
            if self._channel is not None:
                self._channel.close()
                self._channel = None
        try:
            return self.process.wait(timeout=6) == 0
        except subprocess.TimeoutExpired:
            # Leave the child alive to finish its recovery.
            return False


def _checkpoint(marker, pending, identity=None):
    fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.ftruncate(fd, 0)
        payload = json.dumps({"radio": identity}).encode() if pending and identity is not None else (
            b"pending\n" if pending else b"clear\n")
        if os.write(fd, payload) != len(payload):
            raise OSError("PTT recovery record could not be written completely")
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(marker.parent, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _serve(channel, url, timeout, marker, identity, *, bench_ptt=False, require_ptt_ownership=False):
    pending = False
    token = None
    deadline = 0.0
    version = 0
    endpoint_session = ""
    try:
        with marker.open("rb") as handle:
            saved = handle.read(4096)
        unresolved = saved != b"clear\n"
    except FileNotFoundError:
        saved = b""
        unresolved = False

    def require_idle():
        state = flrig_call(url, timeout, "rig.get_ptt")
        if type(state) not in (int, bool) or state != 0:
            raise RuntimeError("FLRig does not report idle PTT")

    def release():
        if require_ptt_ownership:
            # The endpoint compares the token and releases under one lock.
            # A different owner can key immediately after a confirmed release.
            result = flrig_call(url, timeout, "commsplan.ptt_release", (token,))
            if result not in ("released", "idle"):
                raise RuntimeError("FLRig did not confirm release of the VarAC PTT token")
            _checkpoint(marker, False)
            return 0
        result = flrig_call(url, timeout, "rig.set_ptt", (0,))
        require_idle()
        _checkpoint(marker, False)
        return result

    try:
        channel.settimeout(_HEARTBEAT_TIMEOUT)
        if require_ptt_ownership:
            try:
                capability = flrig_call(url, timeout, "commsplan.ptt_capabilities")
                supported = (isinstance(capability, dict)
                             and type(capability.get("version")) is int and capability["version"] in (1, 2)
                             and capability.get("direct_writes_blocked") is True)
                if supported:
                    version = capability["version"]
                    endpoint_session = capability.get("session")
                    if version == 2:
                        supported = (isinstance(endpoint_session, str) and len(endpoint_session) == 32
                                     and all(char in "0123456789abcdef" for char in endpoint_session))
            except Exception:
                supported = False
            if not supported:
                _send(channel, {"ready": False, "error": "FLRig PTT ownership unavailable or direct PTT writers allowed"})
                return 1
        _send(channel, {"ready": True, "unresolved": unresolved, "ownership_version": version})
        while True:
            remaining = deadline - time.monotonic() if pending else _HEARTBEAT_TIMEOUT
            if remaining <= 0:
                break
            channel.settimeout(min(remaining, _HEARTBEAT_TIMEOUT))
            request = _receive(channel)
            if request is None:
                break
            method, active, authority = request
            now = time.monotonic()
            authority = min(authority, now + _HEARTBEAT_TIMEOUT)
            if pending and (now >= deadline or (method == "heartbeat" and authority <= now)):
                break
            if method == "heartbeat":
                if pending:
                    if version == 2:
                        milliseconds = int((authority - time.monotonic()) * 1000)
                        if milliseconds <= 0:
                            break
                        try:
                            renewed = flrig_call(url, timeout, "commsplan.ptt_renew", (token, milliseconds))
                        except Exception:
                            break
                        if renewed != "renewed":
                            break
                    deadline = authority
                _send(channel, [pending, "", None])
                continue
            if method == "acknowledge":
                if pending or not unresolved:
                    _send(channel, [pending, "", None])
                    continue
                try:
                    if saved != b"pending\n" and json.loads(saved)["radio"] != identity:
                        raise RuntimeError("The saved PTT recovery radio does not match this radio")
                    require_idle()
                    _checkpoint(marker, False)
                    unresolved = False
                except (ValueError, TypeError, KeyError):
                    _send(channel, [False, "The PTT recovery record could not be verified", None])
                    continue
                except Exception as exc:
                    _send(channel, [False, str(exc)[:512], None])
                    continue
                _send(channel, [False, "", None])
                continue
            if method not in PTT_METHODS or type(active) is not bool:
                break
            if not bench_ptt:
                _send(channel, [False, "PTT commands require an isolated bench", None])
                continue
            result = None
            error = ""
            try:
                if active and pending:
                    raise RuntimeError("Previous PTT ownership is unresolved")
                if active:
                    if unresolved:
                        raise RuntimeError("Previous PTT release is unconfirmed. Verify the radio before acknowledging recovery.")
                    if not require_ptt_ownership:
                        require_idle()
                    if time.monotonic() >= authority:
                        raise RuntimeError("Station TX authority expired")
                    _checkpoint(marker, True, identity)
                    if time.monotonic() >= authority:
                        _checkpoint(marker, False)
                        raise RuntimeError("Station TX authority expired")
                    # Set possible ownership before the request. A lost reply
                    # leaves the same token available for conditional release.
                    pending = True
                    deadline = authority
                    if require_ptt_ownership:
                        token = uuid4().hex
                        claim_args = (token,)
                        if version == 2:
                            milliseconds = int((authority - time.monotonic()) * 1000)
                            if milliseconds <= 0:
                                _checkpoint(marker, False)
                                pending = False
                                raise RuntimeError("Station TX authority expired")
                            claim_args = (token, milliseconds, endpoint_session)
                        claim = flrig_call(url, timeout, "commsplan.ptt_claim", claim_args)
                        if claim == "denied":
                            _checkpoint(marker, False)
                            pending = False
                            raise RuntimeError("FLRig denied the VarAC PTT claim")
                        if claim != "acquired":
                            raise RuntimeError("FLRig PTT claim outcome is unconfirmed")
                        result = 0
                    else:
                        result = flrig_call(url, timeout, method, (1,))
                elif pending:
                    result = release()
                    pending = False
            except Exception as exc:
                error = str(exc)[:512] or "FLRig PTT operation failed"
            _send(channel, [pending, error, result])
    except (OSError, ValueError):
        pass
    if pending:
        for _ in range(3):
            try:
                release()
                return 0
            except Exception:
                time.sleep(0.1)
        print("CommsPlan VarAC PTT recovery could not confirm release.", file=sys.stderr, flush=True)
        return 2
    return 2 if unresolved else 0


def main(args):
    import fcntl

    descriptor, url, timeout, directory, *options = args
    with socket.socket(fileno=int(descriptor)) as connection:
        target = urlsplit(url)
        lock = Path(directory) / f"flrig-{target.port}.lock"
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _send(connection, {"ready": False})
                return 1
            mode = options[1] if len(options) == 2 else ""
            return _serve(connection, url, float(timeout), lock.with_suffix(".state"),
                          json.loads(options[0]) if options else None,
                          bench_ptt=mode in {"bench-ptt", "owned-bench-ptt"},
                          require_ptt_ownership=mode == "owned-bench-ptt")
        finally:
            os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
