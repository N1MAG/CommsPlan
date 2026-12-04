"""Radio-scoped FLAmp observations from CommsPlan-managed local launches."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Lock
import time
from uuid import uuid4

import psutil


_AGE = 2.0
_MAX_BYTES = 1024 * 1024
_RECEIPT_BYTES = 4096
_PROGRESS_LIMIT = 120
_RECEIVE_LIMIT = 900
_LINK = re.compile(r"127\.0\.0\.1:([1-9][0-9]{0,4})>127\.0\.0\.1:([1-9][0-9]{0,4})")
_HASH = re.compile(r"[0-9a-f]{16}")
_TAG = re.compile(r"[0-9A-F]{4}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
_ROUTE_FLAGS = ("--xmlrpc-server-address", "--xmlrpc-server-port", "--arq-server-address", "--arq-server-port")


def _route(argv, *, rpc_only=False):
    values = []
    for flag in _ROUTE_FLAGS[:2] if rpc_only else _ROUTE_FLAGS:
        matches = [i for i, argument in enumerate(argv) if argument == flag]
        if (len(matches) != 1 or matches[0] + 1 >= len(argv)
                or any(argument.startswith(flag + "=") for argument in argv)):
            return None
        values.append(argv[matches[0] + 1])
    if any(host != "127.0.0.1" for host in values[::2]):
        return None
    ports = values[1::2]
    if not all(port.isascii() and port.isdecimal() and len(port) <= 5
               and 0 < int(port) <= 65535 for port in ports):
        return None
    return tuple(map(int, ports))


@dataclass(frozen=True)
class _Launch:
    route: tuple[int, int]
    process: object
    token: str = ""
    snapshot: Path | None = None


class FlampLaunchEvidence:
    """Remember the exact native children launched for each radio in this desktop session."""

    def __init__(self, directory):
        self._directory = Path(directory).absolute()
        self._lock = Lock()
        self._launches = {}
        self._receipts = {}
        self._candidates = {}
        self._configurations = {}
        self._session = uuid4().hex

    def prepare(self, radio_id, app, command):
        if os.name != "posix" or app not in {"FLDigi", "FLAmp"} or radio_id <= 0:
            return None, {}
        route = _route(command)
        if app == "FLDigi":
            if _route(command, rpc_only=True) is None:
                return None, {}
            prepared = (route, "", None) if route and route[0] != route[1] else None
            return prepared, {"CP_FLDIGI_RECEIVE_API": "1"}
        if route is None or route[0] == route[1]:
            return None, {}
        token = uuid4().hex
        directory = self._directory / f".tx-receive-{self._session}-{radio_id}-{token}"
        target = directory / "flamp.json"
        return (route, token, target), {
            "CP_FLAMP_OBSERVER_FILE": str(target), "CP_FLAMP_OBSERVER_TOKEN": token,
            "CP_FLAMP_OBSERVER_PRIVATE": "1",
        }

    def record(self, radio_id, app, prepared, process):
        if app not in {"FLDigi", "FLAmp"} or radio_id <= 0:
            return
        key = radio_id, app
        with self._lock:
            self._receipts.pop(radio_id, None)
            self._candidates.pop(radio_id, None)
            self._configurations.pop(radio_id, None)
            if prepared is None:
                self._launches[key] = None
            else:
                route, token, snapshot = prepared
                self._launches[key] = _Launch(route, process, token, snapshot)

    def _receipt_path(self, radio_id):
        return self._directory / f".tx-receive-radio-{radio_id}.json"

    def paired(self, radio_id, rpc_port, fldigi, *, configuration=()):
        if os.name != "posix":
            return None, "Managed FLAmp receive evidence is unavailable on this platform"
        with self._lock:
            decoder = self._launches.get((radio_id, "FLDigi"))
            companion = self._launches.get((radio_id, "FLAmp"))
            launched_here = (radio_id, "FLDigi") in self._launches or (radio_id, "FLAmp") in self._launches
            configured = self._configurations.get(radio_id)
        if not launched_here:
            return self._reattach(radio_id, rpc_port, fldigi, configuration)
        if decoder is None or companion is None:
            return None, "Start the patched FLDigi and FLAmp for this radio from Launch Control"
        if configured is not None and configured != configuration:
            return None, "FLDigi or FLAmp configuration changed. Relaunch both apps for this radio"
        if (decoder.route != companion.route or decoder.route[0] != rpc_port
                or type(fldigi.get("pid")) is not int or fldigi["pid"] != decoder.process.pid):
            return None, "FLAmp and FLDigi launch routes do not match this radio"
        if decoder.process.poll() is not None or companion.process.poll() is not None:
            return None, "The managed FLDigi or FLAmp process has exited"
        snapshot, detail = self._verify(companion.snapshot, companion.process.pid, companion.token,
                                        companion.route[1], fldigi)
        if snapshot is None:
            return None, detail
        with self._lock:
            if (decoder is not self._launches.get((radio_id, "FLDigi"))
                    or companion is not self._launches.get((radio_id, "FLAmp"))):
                return None, "FLDigi or FLAmp launch changed during sampling"
            self._configurations[radio_id] = configuration
        if decoder.process.poll() is not None or companion.process.poll() is not None:
            return None, "The managed FLDigi or FLAmp process has exited"
        self._save_receipt(radio_id, decoder, companion, fldigi, snapshot, configuration)
        return snapshot, ""

    def _save_receipt(self, radio_id, decoder, companion, fldigi, snapshot, configuration):
        # Persist only trusted launch facts. A receipt contains no receive
        # history and grants no authority to release an existing hold.
        if not _id(fldigi.get("session")):
            return
        receipt = {
            "schema": 1, "radio_id": radio_id, "route": list(companion.route),
            "decoder_pid": decoder.process.pid, "companion_pid": companion.process.pid,
            "decoder_session": fldigi["session"], "companion_session": snapshot["session"],
            "stream": snapshot["stream"], "link": snapshot["arq_link"],
            "directory": companion.snapshot.parent.name, "token": companion.token,
            "configuration": _identity_digest(configuration),
        }
        cached = self._receipts.get(radio_id)
        if cached and all(cached.get(key) == value for key, value in receipt.items()):
            return
        prior = self._candidates.get(radio_id)
        self._candidates[radio_id] = (receipt.copy(), time.monotonic())
        if prior is None or prior[0] != receipt or time.monotonic() - prior[1] >= _AGE:
            return
        path = self._receipt_path(radio_id)
        try:
            receipt["decoder_process"] = _process_identity(decoder.process.pid)
            receipt["companion_process"] = _process_identity(companion.process.pid)
            if receipt["decoder_process"] is None or receipt["companion_process"] is None:
                return
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=path.name + ".", delete=False) as output:
                temp = Path(output.name)
                try:
                    json.dump(receipt, output)
                    output.flush()
                    os.fsync(output.fileno())
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
            self._receipts[radio_id] = receipt
        except OSError:
            # A healthy managed pair can still be used for this run.
            return

    def _reattach(self, radio_id, rpc_port, fldigi, configuration):
        fallback = "Start the patched FLDigi and FLAmp for this radio from Launch Control"
        receipt = self._receipts.get(radio_id)
        if receipt is None:
            try:
                receipt, _ = _read_private_json(self._receipt_path(radio_id), limit=_RECEIPT_BYTES)
            except (OSError, ValueError, RecursionError):
                return None, fallback
        route, token, directory = receipt.get("route"), receipt.get("token"), receipt.get("directory")
        if (type(receipt.get("schema")) is not int or receipt["schema"] != 1
                or type(receipt.get("radio_id")) is not int or receipt["radio_id"] != radio_id
                or not isinstance(route, list) or len(route) != 2
                or any(type(port) is not int or not 1 <= port <= 65535 for port in route)
                or route[0] != rpc_port or route[0] == route[1]
                or receipt.get("configuration") != _identity_digest(configuration)
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
                or not isinstance(directory, str)
                or not re.fullmatch(rf"\.tx-receive-[0-9a-f]{{32}}-{radio_id}-{token}", directory)
                or not _id(receipt.get("decoder_session"))
                or receipt["decoder_session"] != fldigi.get("session")
                or type(fldigi.get("schema")) is not int or fldigi["schema"] != 1
                or type(fldigi.get("pid")) is not int or fldigi["pid"] != receipt.get("decoder_pid")):
            return None, fallback
        if not self._same_processes(receipt):
            return None, fallback
        snapshot, detail = self._verify(self._directory / directory / "flamp.json", receipt["companion_pid"],
                                        token, route[1], fldigi)
        if snapshot is None:
            return None, detail
        if (snapshot["session"] != receipt.get("companion_session")
                or snapshot["stream"] != receipt.get("stream")
                or snapshot["arq_link"] != receipt.get("link") or not self._same_processes(receipt)):
            return None, fallback
        with self._lock:
            if any((radio_id, app) in self._launches for app in ("FLDigi", "FLAmp")):
                return None, "FLDigi or FLAmp launch changed during sampling"
        self._receipts[radio_id] = receipt
        return snapshot, ""

    @staticmethod
    def _same_processes(receipt):
        for name in ("decoder", "companion"):
            pid, identity = receipt.get(f"{name}_pid"), receipt.get(f"{name}_process")
            if (type(pid) is not int or pid <= 0 or not isinstance(identity, str)
                    or _process_identity(pid) != identity):
                return False
        return True

    @staticmethod
    def _verify(path, pid, token, arq_port, fldigi):
        try:
            snapshot = _read_snapshot(path)
        except (OSError, ValueError, RecursionError):
            return None, "Waiting for fresh FLAmp receive telemetry"
        if (type(snapshot.get("schema")) is not int or snapshot["schema"] != 2
                or type(snapshot.get("pid")) is not int or snapshot["pid"] != pid
                or snapshot.get("launch_token") != token
                or snapshot.get("known") is not False or snapshot.get("online") is not True
                or snapshot.get("continuity_lost") is not False
                or not _id(snapshot.get("session")) or not _id(snapshot.get("stream"))):
            return None, "FLAmp process or ARQ continuity is unconfirmed"
        link = snapshot.get("arq_link")
        match = _LINK.fullmatch(link) if isinstance(link, str) else None
        links = fldigi.get("arq_links")
        if (not match or int(match[1]) != arq_port or not 0 < int(match[2]) <= 65535
                or not isinstance(links, list) or len(links) > 16 or links.count(link) != 1):
            return None, "Waiting for a verified direct FLDigi–FLAmp ARQ link"
        return snapshot, ""


def _identity_digest(identity):
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _process_identity(pid):
    try:
        process = psutil.Process(pid)
        if process.uids().effective != os.getuid() or not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            return None
        return _identity_digest([process.create_time(), process.exe(), process.cmdline()])
    except (psutil.Error, OSError, ValueError):
        return None


def _read_snapshot(path):
    if path is None:
        raise ValueError("No managed snapshot")
    result, age = _read_private_json(path, limit=_MAX_BYTES, max_age=_AGE, private_parent=True)
    result["_snapshot_age_ms"] = int(age * 1000)
    return result


def _read_private_json(path, *, limit, max_age=None, private_parent=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(path.parent, flags | os.O_DIRECTORY)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.getuid() or parent.st_mode & (0o077 if private_parent else 0o022):
            raise ValueError("Unsafe receive evidence directory")
        with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or not 0 < info.st_size <= limit):
                raise ValueError("Unsafe receive evidence file")
            data = stream.read(limit + 1)
            current = os.fstat(stream.fileno())
        if len(data) != info.st_size or current.st_mtime_ns != info.st_mtime_ns:
            raise ValueError("Receive evidence changed while reading")
        result = json.loads(data)
        age = time.time() - info.st_mtime
        if not isinstance(result, dict) or (max_age is not None and not 0 <= age < max_age):
            raise ValueError("Invalid or stale receive evidence")
        return result, age
    finally:
        os.close(directory)


def _id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _blocks(record):
    if not isinstance(record, dict):
        return None
    tag, key = record.get("tag"), record.get("file_key")
    if (not isinstance(tag, str) or not _TAG.fullmatch(tag)
            or not isinstance(key, str) or not _HASH.fullmatch(key)):
        return None
    indexes, keys = record.get("blocks"), record.get("block_keys")
    if (not isinstance(indexes, list) or len(indexes) > 256
            or any(type(index) is not int or not 1 <= index <= 256 for index in indexes)
            or not isinstance(keys, dict) or len(indexes) != len(keys)
            or set(keys) != {str(index) for index in indexes}
            or any(not isinstance(value, str) or not _HASH.fullmatch(value) for value in keys.values())):
        return None
    return (tag, key), {index: keys[str(index)] for index in indexes}


@dataclass
class _Transfer:
    identity: tuple
    total: int
    blocks: dict
    began: float
    updated: float
    finished: bool = False


class FlampReceiveEvidence:
    """Independently match accepted and decoded DATA for each native transfer."""

    def __init__(self):
        self._scope = None
        self._decoded = {}
        self._receives = {}
        self._fenced = False

    def decoder_records_complete(self, records, completed):
        if not completed:
            return False
        for record in records:
            parsed = _blocks(record)
            if parsed is None or not parsed[1]:
                return False
            identity, blocks = parsed
            if not any(
                self._receives[key].identity == identity
                and blocks.items() <= self._receives[key].blocks.items()
                for key in completed
            ):
                return False
        return True

    def observe(self, fldigi, flamp, now):
        epoch = fldigi.get("flamp_epoch")
        if flamp is None or fldigi.get("flamp_continuous") is not True or not _id(epoch):
            return frozenset(), frozenset()
        scope = fldigi["session"], flamp["session"], flamp["stream"], flamp["arq_link"], epoch
        if scope != self._scope:
            self._decoded.clear()
            self._receives.clear()
            self._fenced = False
            self._scope = scope
        if self._fenced:
            return frozenset(), frozenset()

        decoded, active, terminal = fldigi["flamp"], flamp.get("active"), flamp.get("terminal")
        if (not isinstance(active, list) or not isinstance(terminal, list)
                or max(len(decoded), len(active), len(terminal)) > 64):
            return frozenset(), frozenset()
        # A mode change can preserve a pinned ARQ transfer. New evidence
        # still needs a matching block from the new FLDigi decoder stream.
        if fldigi["flamp_pending"]:
            return frozenset(), frozenset()
        current_decoded = {}
        for record in decoded:
            parsed = _blocks(record)
            if parsed is None:
                continue
            identity, blocks = parsed
            old = self._decoded.setdefault(identity, {})
            if any(index in old and old[index] != value for index, value in blocks.items()):
                self._fenced = True
                return frozenset(), frozenset()
            old.update(blocks)
            current_decoded[identity] = blocks
        if len(self._decoded) > 64:
            self._fenced = True
            return frozenset(), frozenset()

        confirmed, closed, seen = set(), set(), set()
        snapshot_age = flamp["_snapshot_age_ms"] / 1000
        for record, is_terminal in [(item, False) for item in active] + [(item, True) for item in terminal]:
            parsed = _blocks(record)
            if parsed is None or not _id(record.get("id")) or record.get("stream") != scope[2]:
                continue
            identity, blocks = parsed
            record_id, total = record["id"], record.get("total")
            first, last = record.get("first_block_age_ms"), record.get("last_block_age_ms")
            if (type(first) is not int or type(last) is not int or not 0 <= last <= first <= 2**63 - 1):
                self._fenced = True
                return frozenset(), frozenset()
            first_seen, last_progress = now - snapshot_age - first / 1000, now - snapshot_age - last / 1000
            if (record_id in seen or type(total) is not int or not 1 <= total <= 256
                    or type(record.get("progress")) is not int or record["progress"] != len(blocks)
                    or not blocks or max(blocks) > total):
                self._fenced = True
                return frozenset(), frozenset()
            seen.add(record_id)
            if not blocks.items() <= self._decoded.get(identity, {}).items():
                continue
            exchange = f"flamp:{scope[0]}:{scope[1]}:{scope[2]}:{epoch}:{record_id}"
            transfer = self._receives.get(exchange)
            if is_terminal:
                if transfer is None or record.get("phase") != "complete" or len(blocks) != total:
                    continue
            elif transfer is None:
                if (not blocks.items() <= current_decoded.get(identity, {}).items()
                        or now - last_progress >= _PROGRESS_LIMIT or now - first_seen >= _RECEIVE_LIMIT):
                    continue
                transfer = self._receives[exchange] = _Transfer(identity, total, blocks, first_seen, last_progress)
            if (transfer.identity != identity or transfer.total != total
                    or not transfer.blocks.items() <= blocks.items()):
                self._fenced = True
                return frozenset(), frozenset()
            if len(blocks) > len(transfer.blocks):
                transfer.blocks, transfer.updated = blocks, min(now, last_progress)
            if is_terminal:
                transfer.finished = True
                closed.add(exchange)
            elif (not transfer.finished and now - transfer.updated < _PROGRESS_LIMIT
                  and now - transfer.began < _RECEIVE_LIMIT):
                confirmed.add(exchange)
        if len(self._receives) > 64:
            self._fenced = True
            return frozenset(), frozenset()
        return frozenset(confirmed), frozenset(closed)
