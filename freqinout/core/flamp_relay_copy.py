"""Capture native FLAMP blocks and publish a verified, non-overwriting copy."""
from __future__ import annotations

import os
import hashlib
import stat
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from freqinout.core.flamp_relay_decode import MAX_RELAY_BYTES, decode_flamp_relay, looks_like_flamp_relay
from freqinout.core.varac_bbs_vault import FlampRelayStore


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class RelaySource:
    path: Path
    data: bytes
    identity: tuple[int, ...]
    parsed: dict
    source_sha256: str
    received: RelaySource | None = None


def _capture_file(path: Path) -> RelaySource:
    if path.is_symlink():
        raise ValueError("A linked source cannot establish the original FLAMP instance.")
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_RELAY_BYTES:
            raise ValueError("The source is empty, is not a regular file, or exceeds the 8 MiB relay limit.")
        data = handle.read(MAX_RELAY_BYTES + 1)
        after = os.fstat(handle.fileno())
    if _identity(before) != _identity(after) or _identity(after) != _identity(path.stat()) or len(data) != after.st_size:
        raise ValueError("The source changed while being read. Refresh Inbox and try again.")
    return RelaySource(path, data, _identity(after), {}, hashlib.sha256(data).hexdigest())


def _native_source(source: RelaySource) -> RelaySource:
    decoded = decode_flamp_relay(source.data)
    # A selected native partial transfer can retain its original blocks. A
    # decoded Rx file, however, requires a complete match in resolve below.
    if decoded is None or decoded.error not in {"", "Incomplete AMP transfer metadata", "Incomplete AMP data blocks", "Unsupported base encoding"}:
        raise ValueError("Original FLAMP relay data is missing or damaged. No new transfer was created.")
    logical_data = source.data.replace(b"\r\n", b"\n") if decoded.windows_text_mode else source.data
    parsed = FlampRelayStore(source.path.parent).parse_bytes(logical_data, source.path)
    if not parsed or not parsed.get("blocks") or parsed.get("file_id") != decoded.transfer_id:
        raise ValueError("Original FLAMP relay blocks and queue ID could not be verified.")
    # The legacy BBS parser searches within DATA too; only the strict frame
    # decoder can establish the original FILE metadata for Inbox matching.
    parsed["transfer_filename"] = decoded.filename
    return replace(source, parsed=parsed)


def capture_relay_source(path: Path) -> RelaySource:
    """Capture original AMP bytes only; never re-encode a decoded Rx payload."""
    return _native_source(_capture_file(path))


def resolve_received_relay(path: Path) -> RelaySource:
    """Find an unambiguous complete native transfer in this Rx instance only.

    Filenames or payload hashes alone do not establish transfer identity. Keep
    every differing native representation ambiguous, including CRC collisions.
    Scan bounds apply to the whole operation, not just each candidate.
    """
    received = _capture_file(path)
    if looks_like_flamp_relay(received.data):
        return _native_source(received)
    relay_dir = flamp_rx_relay_directory(path)
    guidance = ("In the same FLAMP instance, use File > Save Relay Files while the original "
                "received transfer is still in its Receive queue, then try Add to Relay again. "
                "Enable Save Relay On Exit to retain relay data for later use. "
                "If FLAMP saves zero-byte relay files, check that its Configure callsign is set. "
                "A decoded Rx file or an empty relay file cannot restore the original queue ID. "
                "No new transfer was created.")
    if relay_dir is None or relay_dir.resolve() != relay_dir.absolute():
        raise ValueError("The received file's FLAMP instance could not be verified. " + guidance)
    matches: dict[bytes, RelaySource] = {}
    total = 0
    for count, candidate in enumerate(relay_dir.iterdir(), 1):
        if count > 512:
            raise ValueError("Too many files to verify the original FLAMP transfer safely. " + guidance)
        if candidate.is_symlink() or not candidate.is_file():
            continue
        info = candidate.stat()
        if not 0 < info.st_size <= MAX_RELAY_BYTES:
            continue
        if total + info.st_size > 64 * 1024 * 1024:
            raise ValueError("The relay search exceeds its verification limit. " + guidance)
        captured = _capture_file(candidate)
        total += len(captured.data)
        if total > 64 * 1024 * 1024:
            raise ValueError("The relay search exceeds its verification limit. " + guidance)
        try:
            native = _native_source(captured)
        except ValueError:
            continue
        if native.parsed.get("transfer_filename") != path.name:
            continue
        decoded = decode_flamp_relay(native.data)
        if decoded is not None and not decoded.error and decoded.payload == received.data:
            matches.setdefault(native.data, native)
    _verify_source_unchanged(received)
    if len(matches) > 1:
        raise ValueError("Several original FLAMP transfers match this received file; their queue IDs or blocks differ. "
                         "Select the intended original transfer in FLAMP and use File > Load Relay Files. "
                         "No file was changed and no queue ID was chosen.")
    if not matches:
        raise ValueError("No complete, verified original FLAMP relay data was found. " + guidance)
    native = next(iter(matches.values()))
    _verify_source_unchanged(native)
    return replace(native, received=received)


def _verify_source_unchanged(source: RelaySource) -> None:
    if source.received is not None:
        _verify_source_unchanged(source.received)
    if source.path.is_symlink():
        raise ValueError("The source changed to a link; it was preserved.")
    # Windows ctime is creation time, so a same-size edit with restored mtime
    # can retain every stat identity field. Recheck the original content too.
    with source.path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if _identity(before) != source.identity:
            raise ValueError("The source changed before publication. Refresh Inbox and try again.")
        content = handle.read(MAX_RELAY_BYTES + 1)
        after = os.fstat(handle.fileno())
    if (_identity(after) != source.identity or _identity(source.path.stat()) != source.identity or
            hashlib.sha256(content).hexdigest() != source.source_sha256):
        raise ValueError("The source changed before publication. Refresh Inbox and try again.")


def flamp_rx_relay_directory(source: Path) -> Path | None:
    """Recognize an existing FLAMP instance from its Rx tree and preferences.

    Custom/unrelated trees return None; callers must use explicit configuration.
    No directory or preference file is created or changed.
    """
    for folder in source.parents:
        if folder.name.lower() != "rx" or folder.parent.name.lower() not in {"flamp", ".flamp", "flamp.files"}:
            continue
        root = folder.parent
        if (root / "FLAMP.prefs").is_file() and (root / "relay").is_dir():
            return root / "relay"
        return None
    return None


def publish_relay_copy(source: RelaySource, destination: Path) -> bool:
    """Return True for a new copy, False for an exact existing copy.

    A hidden staging file is verified and synced before an exclusive hard-link
    publication. Unsupported filesystems fail without a visible partial file.
    Existing files, including empty ones, are always preserved.
    """
    _verify_source_unchanged(source)
    if os.path.lexists(destination):
        if destination.is_symlink() or not destination.is_file():
            raise FileExistsError(f"Destination already exists and was left unchanged:\n{destination}")
        with destination.open("rb") as handle:
            existing = handle.read(len(source.data) + 1)
        if existing == source.data:
            return False
        detail = "Existing relay file is empty" if not existing else "Destination already contains different data"
        raise FileExistsError(f"{detail}; it was left unchanged:\n{destination}")
    preferences = destination.parent.parent / "FLAMP.prefs"
    if preferences.is_file():
        native_call = ""
        for line in preferences.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("mycall:"):
                native_call = line.split(":", 1)[1].strip()
        if not native_call:
            raise ValueError("This FLAMP instance has a blank callsign. Set its Config callsign first and save its configuration; FLAMP can save empty relay files with a blank callsign. No relay file was changed.")
    fd, name = tempfile.mkstemp(prefix=".commsplan-relay-", suffix=".tmp", dir=destination.parent)
    staging = Path(name)
    try:
        with os.fdopen(fd, "w+b") as handle:
            if handle.write(source.data) != len(source.data):
                raise OSError("Incomplete relay write")
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            if handle.read() != source.data:
                raise OSError("Relay copy verification failed")
        _verify_source_unchanged(source)
        os.link(staging, destination)  # Atomic creation; never replaces a competing file.
        return True
    finally:
        staging.unlink(missing_ok=True)


@dataclass(frozen=True)
class RelayCopyReceipt:
    source: Path
    destination: Path
    identity: tuple[int, ...]
    sha256: str


def relay_copy_receipt(source: RelaySource, destination: Path) -> RelayCopyReceipt:
    with destination.open("rb") as handle:
        before = os.fstat(handle.fileno())
        content = handle.read(len(source.data) + 1)
        after = os.fstat(handle.fileno())
    if content != source.data or _identity(before) != _identity(after) or _identity(after) != _identity(destination.stat()):
        raise ValueError("Relay file changed before its copy receipt could be verified.")
    return RelayCopyReceipt(source.path, destination, _identity(after), hashlib.sha256(content).hexdigest())


def remove_relay_copy(receipt: RelayCopyReceipt) -> None:
    """Explicit removal only of the unchanged file named by a verified receipt."""
    dst = receipt.destination
    if dst.is_symlink() or dst.resolve() == receipt.source.resolve():
        raise ValueError("The relay path now refers to the received source or a link; it was preserved.")
    with dst.open("rb") as handle:
        before = os.fstat(handle.fileno())
        content = handle.read(MAX_RELAY_BYTES + 1)
        after = os.fstat(handle.fileno())
    if (_identity(before) != receipt.identity or _identity(after) != receipt.identity or
            hashlib.sha256(content).hexdigest() != receipt.sha256 or
            _identity(dst.stat()) != receipt.identity):
        raise ValueError("The relay file has changed since Add to Relay; it was preserved.")
    dst.unlink()
