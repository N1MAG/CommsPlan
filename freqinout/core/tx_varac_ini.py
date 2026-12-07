"""Reversible edits to the rig endpoints of stopped VarAC instances.

Call from the setup worker after binding the reviewed proxy listeners.  The
journal holds both the original controlled values and a write-ahead record
of each multi-file operation.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from freqinout.core.config_varac_managed import (
    VarACNativeConfigurationError,
    VarACWriterCapability,
    _KEY_RE,
    _SECTION_RE,
    _semantic_verify,
    _stage_bytes,
    parse_varac_ini_bytes,
    read_varac_ini_source,
    render_varac_ini,
)

_KEYS = {
    "RIG_FLRIG_CONFIG": ("FlrigHost", "FlrigPort"),
    "VARAC_CLUSTER": ("PTTLock",),
}
_CAPABILITY = VarACWriterCapability(
    version="13.2.7", platform="linux-wine", operation="update-member",
    layout_fingerprint="", required_sections=tuple(_KEYS),
    required_varahf_keys=(), creatable_sections=(),
)


@contextmanager
def _transaction_lock(directory):
    directory = Path(directory).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "varac-port.lock"
    if path.is_symlink():
        raise VarACNativeConfigurationError("VarAC port transaction lock is a symbolic link")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise VarACNativeConfigurationError("Another VarAC port update is in progress") from exc
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise VarACNativeConfigurationError("Another VarAC port update is in progress") from exc
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _journal_path(directory, cluster_id):
    digest = hashlib.sha256(str(cluster_id).encode("utf-8")).hexdigest()
    return Path(directory).expanduser() / f"varac-port-{digest}.json"


def _sync_directory(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path, payload, mode):
    staged = _stage_bytes(path, payload)
    try:
        os.chmod(staged, mode)
        os.replace(staged, path)
        _sync_directory(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def _save_journal(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_atomic(path, json.dumps(state, sort_keys=True).encode("utf-8"), 0o600)


def _read_journal(path):
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise VarACNativeConfigurationError("VarAC port recovery journal is not a regular file")
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        if journal["version"] != 1 or not isinstance(journal["members"], list):
            raise ValueError("Unsupported journal")
        return journal
    except (ValueError, KeyError, TypeError) as exc:
        raise VarACNativeConfigurationError("VarAC port recovery journal is invalid") from exc


def pending_varac_port_update(journal_dir, plan_id):
    """Return whether this saved port plan needs an explicit recovery action."""
    journal = _read_journal(_journal_path(journal_dir, plan_id)) if plan_id else None
    return bool(journal and journal.get("pending"))


def _target(member):
    original = Path(member.ini).expanduser()
    if original.is_symlink():
        raise VarACNativeConfigurationError(f"{member.radio_name} · INI is a symbolic link")
    path = original.resolve(strict=True)
    if not path.is_file() or path.is_symlink():
        raise VarACNativeConfigurationError(f"{member.radio_name} · INI is not a regular file")
    if member.backend != "flrig":
        raise VarACNativeConfigurationError(f"{member.radio_name} · A FLRig endpoint is required")
    return path


def _values_once(source):
    # Duplicate sections or keys can be interpreted differently by VarAC and
    # the reader. Require the exact reviewed fields to occur once.
    section = ""
    found = {}
    controlled_sections = {name.casefold() for name in _KEYS}
    seen_sections = set()
    text = source.raw_bytes.decode(source.encoding)
    for line in text.splitlines(keepends=True):
        match = _SECTION_RE.match(line.rstrip("\r\n"))
        if match:
            section = match.group("section").strip().casefold()
            if section in controlled_sections:
                if section in seen_sections:
                    raise VarACNativeConfigurationError("Duplicate VarAC port or PTT Lock section")
                seen_sections.add(section)
            continue
        match = _KEY_RE.match(line)
        if match:
            key = (section, match.group("key").strip().casefold())
            if key in {(s.casefold(), k.casefold()) for s, keys in _KEYS.items() for k in keys}:
                if key in found:
                    raise VarACNativeConfigurationError("Duplicate VarAC port or PTT Lock setting")
                found[key] = match.group("value")
    values = {}
    for section, keys in _KEYS.items():
        values[section] = {}
        for key in keys:
            identity = (section.casefold(), key.casefold())
            if identity not in found:
                raise VarACNativeConfigurationError(f"Missing [{section}] {key} in VarAC INI")
            values[section][key] = found[identity]
    return values


def _encoded(raw):
    return base64.b64encode(raw).decode("ascii")


def _decoded(raw):
    try:
        return base64.b64decode(raw, validate=True)
    except (TypeError, ValueError) as exc:
        raise VarACNativeConfigurationError("VarAC recovery data is invalid") from exc


def _recover_pending(journal_path, journal, members_by_path, check_stopped):
    pending = journal.get("pending")
    if not pending:
        return
    check_stopped()
    entries = pending["files"]
    for item in entries:
        path = Path(item["path"])
        if str(path) not in members_by_path or _target(members_by_path[str(path)]) != path:
            raise VarACNativeConfigurationError("VarAC recovery member mapping changed")
        actual = path.read_bytes()
        if actual not in (_decoded(item["before"]), _decoded(item["after"])):
            raise VarACNativeConfigurationError(f"VarAC INI changed during recovery: {path}")
    for item in reversed(entries):
        path = Path(item["path"])
        before, after = _decoded(item["before"]), _decoded(item["after"])
        check_stopped()
        if _target(members_by_path[str(path)]) != path:
            raise VarACNativeConfigurationError("VarAC recovery target changed")
        actual = path.read_bytes()
        if actual not in (before, after):
            raise VarACNativeConfigurationError(f"VarAC INI changed during recovery: {path}")
        if actual == after and before != after:
            _write_atomic(path, before, item["mode"])
    recovered = {**journal, "pending": None}
    _save_journal(journal_path, recovered)
    journal.update(recovered)


def apply_varac_port_ini(members, database, ports, *, original_lock, restore,
                         journal_dir, cluster_id, version, check_stopped, finalize):
    """Apply or restore a reviewed proxy route for all stopped instances.

    An interrupted write is rolled back on explicit retry. A caller must
    preserve the saved listener plan until a successful restore returns.
    """
    with _transaction_lock(journal_dir):
        return _apply_varac_port_ini(
            members, database, ports, original_lock=original_lock, restore=restore,
            journal_dir=journal_dir, cluster_id=cluster_id, version=version,
            check_stopped=check_stopped, finalize=finalize,
        )


def _apply_varac_port_ini(members, database, ports, *, original_lock, restore,
                          journal_dir, cluster_id, version, check_stopped, finalize):
    if version != _CAPABILITY.version:
        raise VarACNativeConfigurationError("VarAC version is not qualified for automatic port updates")
    members = tuple(members)
    if not members:
        raise VarACNativeConfigurationError("Select at least one VarAC instance")
    paths = [_target(member) for member in members]
    if len(set(paths)) != len(paths):
        raise VarACNativeConfigurationError("VarAC INI paths must be distinct")
    identities = [(path.stat().st_dev, path.stat().st_ino) for path in paths]
    if len(set(identities)) != len(identities):
        raise VarACNativeConfigurationError("VarAC INI files must not share the same inode")
    members_by_path = {str(path): member for member, path in zip(members, paths)}
    if len({member.radio_id for member in members}) != len(members):
        raise VarACNativeConfigurationError("VarAC radio assignments must be distinct")
    journal_path = _journal_path(journal_dir, cluster_id)
    journal = _read_journal(journal_path)
    check_stopped()
    if journal is not None:
        if journal.get("cluster_id") != str(cluster_id):
            raise VarACNativeConfigurationError("VarAC recovery cluster identity changed")
        _recover_pending(journal_path, journal, members_by_path, check_stopped)
        identities = [(path.stat().st_dev, path.stat().st_ino) for path in paths]
    if restore and journal is None:
        return False

    if restore and not journal.get("active"):
        if not journal.get("restored"):
            return False
        saved = {row["path"]: row for row in journal["members"]}
        if set(saved) != set(members_by_path):
            raise VarACNativeConfigurationError("VarAC port members changed since setup")
        for member, path in zip(members, paths):
            row = saved[str(path)]
            if row["radio_id"] != member.radio_id or row["instance_number"] != member.instance_number:
                raise VarACNativeConfigurationError("VarAC port member identity changed since setup")
            current = _values_once(read_varac_ini_source(path))
            if current != row["original"]:
                raise VarACNativeConfigurationError(f"{member.radio_name} · Original settings changed after restore")
            lock = current["VARAC_CLUSTER"]["PTTLock"].strip().strip('"').casefold() == "on"
            member.verify_native(database, cluster_lock=lock, host=member.host, port=member.port)
        finalize()
        return True

    saved = {row["path"]: row for row in journal["members"]} if journal and journal.get("active") else {}
    if saved and set(saved) != set(members_by_path):
        raise VarACNativeConfigurationError("VarAC port members changed since setup")
    if saved:
        for path, member in members_by_path.items():
            row = saved[path]
            if row["radio_id"] != member.radio_id or row["instance_number"] != member.instance_number:
                raise VarACNativeConfigurationError("VarAC port member identity changed since setup")

    prepared = []
    originals = []
    for member, path, identity in zip(members, paths, identities):
        proxy_port = int(ports[str(member.radio_id)])
        if not 0 < proxy_port < 65536:
            raise VarACNativeConfigurationError("Invalid VarAC proxy port")
        source = read_varac_ini_source(path)
        current = _values_once(source)
        if restore:
            desired = saved[str(path)]["original"]
            if current == desired:
                old_lock = current["VARAC_CLUSTER"]["PTTLock"].strip().strip('"').casefold() == "on"
                member.verify_native(database, cluster_lock=old_lock, host=member.host, port=member.port)
            else:
                member.verify_native(database, cluster_lock=False, host="127.0.0.1", port=proxy_port)
        else:
            # A retry after success verifies the already configured route.
            already_applied = bool(saved)
            member.verify_native(database, cluster_lock=False if already_applied else original_lock,
                                 host="127.0.0.1" if already_applied else member.host,
                                 port=proxy_port if already_applied else member.port)
            desired = {"RIG_FLRIG_CONFIG": {"FlrigHost": "127.0.0.1", "FlrigPort": str(proxy_port)},
                       "VARAC_CLUSTER": {"PTTLock": "OFF"}}
        newline = source.newline.encode("ascii")
        has_final_newline = source.raw_bytes.endswith((b"\n", b"\r"))
        render_source = source if has_final_newline else parse_varac_ini_bytes(path, source.raw_bytes + newline)
        rendered = render_varac_ini(render_source, desired, capability=_CAPABILITY)
        if not has_final_newline:
            if not rendered.endswith(newline):
                raise VarACNativeConfigurationError("VarAC INI final line could not be preserved")
            rendered = rendered[:-len(newline)]
        _semantic_verify(rendered, desired)
        prepared.append({"path": str(path), "before": _encoded(source.raw_bytes),
                         "after": _encoded(rendered), "mode": stat.S_IMODE(path.stat().st_mode),
                         "identity": list(identity)})
        originals.append(saved.get(str(path)) or {"path": str(path), "radio_id": member.radio_id,
                         "instance_number": member.instance_number, "original": current,
                         "backup": _encoded(source.raw_bytes)})

    state = journal or {"version": 1, "cluster_id": str(cluster_id), "members": originals, "active": False}
    state["members"] = originals
    state["pending"] = {"files": prepared, "restore": bool(restore)}
    _save_journal(journal_path, state)
    try:
        check_stopped()
        for item in prepared:
            path = Path(item["path"])
            if path.read_bytes() != _decoded(item["before"]):
                raise VarACNativeConfigurationError(f"VarAC INI changed after review: {path}")
        for item in prepared:
            path = Path(item["path"])
            check_stopped()
            if _target(members_by_path[str(path)]) != path:
                raise VarACNativeConfigurationError("VarAC apply target changed")
            current = path.stat()
            if [current.st_dev, current.st_ino] != item["identity"]:
                raise VarACNativeConfigurationError(f"VarAC INI was replaced during apply: {path}")
            if path.read_bytes() != _decoded(item["before"]):
                raise VarACNativeConfigurationError(f"VarAC INI changed during apply: {path}")
            if item["before"] != item["after"]:
                _write_atomic(path, _decoded(item["after"]), item["mode"])
        for item in prepared:
            path = Path(item["path"])
            if path.read_bytes() != _decoded(item["after"]):
                raise VarACNativeConfigurationError(f"VarAC INI changed during readback: {path}")
        finalize()
        completed = {**state, "active": not restore, "restored": bool(restore), "pending": None}
        _save_journal(journal_path, completed)
    except Exception as exc:
        try:
            persisted = _read_journal(journal_path)
            if persisted and persisted.get("pending"):
                _recover_pending(journal_path, persisted, members_by_path, check_stopped)
        except Exception as recovery_error:
            raise VarACNativeConfigurationError(
                f"VarAC configuration update failed: {exc}. Recovery is pending: {recovery_error}"
            ) from exc
        raise
    return True
