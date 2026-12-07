from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sqlite3
import stat
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import Iterable, List, Mapping, Optional, Tuple

from freqinout.core.config_paths import get_config_dir
from freqinout.core.checkins_db import ensure_operator_checkins_schema
from freqinout.core.logger import log
from freqinout.core.varac_log_parser import parse_varac_event_timestamp_to_epoch
from freqinout.core.varac_bbs_config import base_callsign, callsigns_match, normalize_callsign, parse_callsign_list
from freqinout.core.varac_file_action import delete_file, quarantine_file, file_identity, VaracFileActionResult


EVENT_TS_RE = re.compile(r"^(?P<stamp>\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2})\s+-\s+(?P<body>.*)$")
CALLSIGN_RE = re.compile(r"\b([A-Z0-9/]{3,15})\b")
CONNECTED_RE = re.compile(r"\bCONNECTED\s+(?:TO|FROM)\s+([A-Z0-9/]{3,15})\b", re.IGNORECASE)
DISCONNECT_RE = re.compile(r"\bDISCONNECTED(?:\s+(?:FROM|BY|TO)\s+[A-Z0-9/+\-]+)?\b", re.IGNORECASE)
FILENAME_RE = re.compile(r"(?:FILE|FILENAME|NAME|AS)\s*[:=]\s*([^\r\n]+)", re.IGNORECASE)
QUOTED_FILE_RE = re.compile(r'"([^"]+\.(?:b2s|k2s|txt|rtf|html?|sig|asc|gpg)(?:\.[A-Za-z0-9]+)?)"', re.IGNORECASE)
TRAILING_FILE_RE = re.compile(r"([A-Za-z0-9_.\- ]+\.(?:b2s|k2s|txt|rtf|html?|sig|asc|gpg))(?:\s|$)", re.IGNORECASE)
FIO_HELPER_FILE_PREFIXES = (
    "BBS MSG - ",
    "BBS_QUEUE_LIST",
    "BBS_BLOCK_LIST",
)


@dataclass(frozen=True)
class VaracTransferEvent:
    timestamp_utc: float
    sender: str
    filename: str
    raw_line: str
    log_path: str
    sender_source: str = ""
    sender_candidates: Tuple[str, ...] = ()
    log_epoch: int = 0
    logged_file_path: str = ""


@dataclass(frozen=True)
class VaracGuardDecision:
    action: str
    reason: str
    sender: str = ""
    filename: str = ""
    source_path: str = ""
    destination_path: str = ""
    log_path: str = ""


@dataclass(frozen=True)
class VaracGuardRunResult:
    scanned_events: int
    processed_events: int
    allowed_events: int
    unauthorized_events: int
    deleted_files: int
    quarantined_files: int
    pending_events: int
    skipped_events: int
    summary: str
    review_events: int = 0


def _normalize_call(value: object) -> str:
    return normalize_callsign(value)


def _base_call(value: object) -> str:
    return base_callsign(value)


def _callsign_matches(candidate: object, expected: object) -> bool:
    return callsigns_match(candidate, expected)


def _callsign_set_matches(candidate: object, allowed: Iterable[object]) -> bool:
    return any(_callsign_matches(candidate, item) for item in allowed)


def _resolve_varac_base_paths(settings) -> List[Path]:
    bases: List[Path] = []
    for raw in (
        settings.get("varac_path", "") if settings is not None else "",
        settings.get("varac_db_path", "") if settings is not None else "",
    ):
        txt = str(raw or "").strip()
        if not txt:
            continue
        try:
            path = Path(txt).expanduser()
        except Exception:
            continue
        if path.is_file():
            bases.append(path.parent)
        else:
            bases.append(path)
    message_paths = settings.get("message_paths", {}) if settings is not None else {}
    incoming = str((message_paths or {}).get("varac", "") or "").strip()
    if incoming:
        try:
            path = Path(incoming).expanduser()
            if path.exists():
                bases.append(path.parent)
        except Exception:
            pass
    uniq: List[Path] = []
    seen: set[str] = set()
    for base in bases:
        key = str(base).lower()
        if key in seen:
            continue
        seen.add(key)
        uniq.append(base)
    return uniq


def resolve_varac_traffic_log_paths(settings) -> List[Path]:
    out: List[Path] = []
    for base in _resolve_varac_base_paths(settings):
        for name in ("VarAC_traffic.log", "VarAC.log", "varalog.log"):
            path = base / name
            if path.exists():
                out.append(path)
    return out


def _log_cursor_key(path: Path) -> str:
    try:
        return str(path.expanduser().resolve())
    except Exception:
        return str(path)


def _read_log_increment(
    path: Path,
    cursor: Mapping[str, object],
    *,
    initial_max_bytes: int = 262144,
    overlap_bytes: int = 0,
) -> Tuple[str, dict, bool]:
    try:
        stat = path.stat()
    except Exception as exc:
        log.debug("varac_guard: failed to stat %s: %s", path, exc)
        return "", dict(cursor or {}), False

    size = int(getattr(stat, "st_size", 0) or 0)
    inode = int(getattr(stat, "st_ino", 0) or 0)
    device = int(getattr(stat, "st_dev", 0) or 0)
    previous_offset = int((cursor or {}).get("offset", 0) or 0)
    previous_inode = int((cursor or {}).get("inode", 0) or 0)
    previous_device = int((cursor or {}).get("device", 0) or 0)
    previous_mtime_ns = int((cursor or {}).get("mtime_ns", 0) or 0)
    current_mtime_ns = int(getattr(stat, "st_mtime_ns", 0) or 0)

    rotated = bool(
        previous_offset
        and (
            size < previous_offset
            or (previous_inode and inode and previous_inode != inode)
            or (previous_device and device and previous_device != device)
        )
    )
    rewritten = bool(previous_offset and size == previous_offset and previous_mtime_ns
                     and current_mtime_ns != previous_mtime_ns)
    epoch = int(cursor.get("epoch", 0) or 0) + int(rotated or rewritten)
    extra = {} if rotated or rewritten else dict(cursor)
    if rotated or rewritten:
        start = max(0, size - max(1, int(initial_max_bytes)))
    elif previous_offset > 0:
        if size <= previous_offset:
            return "", {
                    **extra,
                    "path": str(path),
                    "offset": size,
                    "size": size,
                    "mtime_ns": current_mtime_ns,
                    "inode": inode,
                    "device": device,
                    "epoch": epoch,
                }, True
        else:
            start = max(0, previous_offset - max(0, int(overlap_bytes)))
    else:
        start = max(0, size - max(1, int(initial_max_bytes)))

    try:
        with path.open("rb") as handle:
            handle.seek(start)
            payload = handle.read(max(1, int(initial_max_bytes)))
            offset = start + len(payload)
            text = payload.decode("utf-8", errors="replace")
    except Exception as exc:
        log.debug("varac_guard: failed to read %s: %s", path, exc)
        return "", dict(cursor or {}), False

    return text, {
        **extra,
        "path": str(path),
        "offset": offset,
        "size": size,
        "mtime_ns": current_mtime_ns,
        "inode": inode,
        "device": device,
        "epoch": epoch,
    }, True


def _read_tail(path: Path, max_bytes: int = 32768) -> str:
    try:
        with path.open("rb") as handle:
            try:
                handle.seek(-max_bytes, os.SEEK_END)
            except OSError:
                handle.seek(0)
            return handle.read().decode("utf-8", errors="replace")
    except Exception as exc:
        log.debug("varac_guard: failed to tail %s: %s", path, exc)
        return ""


def _parse_timestamp(stamp: str) -> float:
    return parse_varac_event_timestamp_to_epoch(stamp)


def _split_events(text: str) -> List[str]:
    events: List[str] = []
    current: List[str] = []
    for raw_line in str(text or "").splitlines():
        if EVENT_TS_RE.match(raw_line):
            if current:
                events.append("\n".join(current))
            current = [raw_line]
        elif current:
            current.append(raw_line)
    if current:
        events.append("\n".join(current))
    return events


def _extract_sender_from_fields(body: str) -> str:
    values = _explicit_senders(body)
    return values[0] if len(values) == 1 else ""


def _explicit_senders(body: str) -> Tuple[str, ...]:
    patterns = [
        r"\bFROM\b\s*[:=]?\s*([A-Z0-9/]{3,15})(?=$|[\s;,|)])",
        r"\bDE\b\s*([A-Z0-9/]{3,15})(?=$|[\s;,|)])",
        r"\bSENDER\b\s*[:=]?\s*([A-Z0-9/]{3,15})(?=$|[\s;,|)])",
        r"\bCALLSIGN\b\s*[:=]?\s*([A-Z0-9/]{3,15})(?=$|[\s;,|)])",
    ]
    fields = []
    for line in body.upper().splitlines():
        # Quoted text is opaque regardless of whether a FILE field follows it.
        # An unmatched quote makes this line's identity grammar ambiguous.
        line = re.sub(r'"[^"]*"', ' ', line)
        if '"' in line:
            continue
        # File payload is opaque: words such as FROM/DE in a filename are not
        # sender fields. Only the receipt prefix or explicit metadata lines may
        # establish identity, before the filename value starts.
        file_field = FILENAME_RE.search(line)
        if not file_field:
            file_field = TRAILING_FILE_RE.search(line)
        prefix = line[:file_field.start()] if file_field else line
        if "FILE SUCCESSFULLY RECEIVED" in prefix:
            prefix = prefix.split("FILE SUCCESSFULLY RECEIVED", 1)[1]
        elif not re.match(r"^\s*(?:FROM|DE|SENDER|CALLSIGN)\b", prefix):
            continue
        fields.extend(_normalize_call(match.group(1)) for pattern in patterns
                      for match in re.finditer(pattern, prefix))
    return tuple(dict.fromkeys(fields))


def _extract_sender_guess(body: str) -> str:
    upper = str(body or "").upper()
    if "FILE SUCCESSFULLY RECEIVED" in upper:
        tokens = [tok for tok in CALLSIGN_RE.findall(upper) if tok not in {"FILE", "SUCCESSFULLY", "RECEIVED", "FROM", "SENDER", "CALLSIGN"}]
        if tokens:
            return _normalize_call(tokens[0])
    return ""


def _validated_sender_for_file_event(body: str, active_remote: str) -> tuple[str, str, Tuple[str, ...]]:
    session_sender = _normalize_call(active_remote)
    explicit = _explicit_senders(body)
    line_sender = explicit[0] if explicit else ""
    guessed_sender = _extract_sender_guess(body)
    candidates = tuple(dict.fromkeys(item for item in (session_sender, *explicit, guessed_sender) if item))
    if any(not _callsign_matches(line_sender, item) for item in explicit):
        return "", "sender_conflict", candidates
    if session_sender and line_sender and not _callsign_matches(session_sender, line_sender):
        return "", "sender_conflict", candidates
    if session_sender:
        return session_sender, "session", candidates
    if line_sender:
        return line_sender, "line", candidates
    if guessed_sender:
        return guessed_sender, "guess", candidates
    return "", "sender_unresolved", candidates


def _extract_filename(body: str) -> str:
    for regex in (FILENAME_RE, QUOTED_FILE_RE, TRAILING_FILE_RE):
        match = regex.search(body)
        if match:
            candidate = str(match.group(1) or "").strip()
            if len(candidate) >= 2 and candidate[0] == candidate[-1] == '"':
                candidate = candidate[1:-1]
            if candidate:
                return candidate
    return ""


def _native_receipt_path(body: str) -> str:
    """Literal path emitted by released VarAC; never guess URL encodings/names."""
    paths = tuple(dict.fromkeys(re.findall(
        r"(?im)^FILE SUCCESSFULLY RECEIVED:\s*file://([^\r\n]+)$", body)))
    if len(paths) > 1:
        return "ambiguous native receipt paths"
    if not paths:
        return ""
    raw = paths[0].strip()
    name = PureWindowsPath(raw).name
    if any(value.strip().strip('"') != name for value in FILENAME_RE.findall(body)
           if not value.strip().startswith("//")):
        return "conflicting native receipt filename"
    return raw


def _contained_native_receipt(event: VaracTransferEvent, incoming_dir: Path) -> Optional[Path]:
    raw = event.logged_file_path
    if not raw or any(ord(ch) < 32 for ch in raw) or raw.startswith(("//", "\\\\")):
        return None
    # No percent-decoding: a literal percent name and an encoded name could be
    # different files. Unknown encodings remain reviewable, not guessed.
    if "%" in raw or " (Size:" in raw or any(ch in raw for ch in '<>"'):
        return None
    if re.match(r"^[A-Za-z]:[\\/]", raw):
        parts = PureWindowsPath(raw).parts
        if ".." in parts:
            return None
        if os.name == "nt":
            path = Path(raw)
        else:
            # Derive only from this log's explicit Wine instance, not the
            # process-wide/default prefix (which may belong to another radio).
            log_parts = Path(event.log_path).parts
            drive_index = next((i for i,p in enumerate(log_parts) if re.fullmatch(r"drive_[A-Za-z]", p)), None)
            if drive_index is None or not Path(event.log_path).is_absolute():
                return None
            prefix = Path(*log_parts[:drive_index])
            drive = raw[0].lower()
            mapping = prefix/'dosdevices'/(drive+':')
            root = mapping.resolve() if mapping.is_symlink() else prefix/('drive_'+drive)
            path = root.joinpath(*parts[1:])
    else:
        path = Path(raw)
        if not path.is_absolute() or ".." in path.parts:
            return None
    try:
        return path if path.parent.resolve() == incoming_dir.resolve() and _safe_filename(path.name) else None
    except (OSError, ValueError):
        return None


def parse_varac_transfer_events(text: str, *, log_path: str = "", session_state: Optional[dict] = None,
                                log_epoch: int = 0) -> List[VaracTransferEvent]:
    events: List[VaracTransferEvent] = []
    context = session_state if session_state is not None else {}
    active_remote = str(context.get("sender", "") or "")
    session_ts = float(context.get("timestamp", 0) or 0)
    for block in _split_events(text):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        match = EVENT_TS_RE.match(lines[0])
        if not match:
            continue
        body = "\n".join([match.group("body")] + lines[1:]).strip()
        upper = body.upper()
        timestamp = _parse_timestamp(match.group("stamp"))
        # Connection identity is bounded to observed activity in this log epoch.
        # No disconnected/expired/reversed-time session may authorize a file.
        if timestamp <= 0 or (session_ts and (timestamp < session_ts or timestamp - session_ts > 1800)):
            active_remote = ""
            session_ts = 0.0
        connected = CONNECTED_RE.match(upper)
        if connected:
            active_remote = _normalize_call(connected.group(1))
            session_ts = timestamp
            continue
        if DISCONNECT_RE.match(upper):
            active_remote = ""
            session_ts = 0.0
            continue
        if "FILE SUCCESSFULLY RECEIVED" not in upper:
            continue
        sender, sender_source, sender_candidates = _validated_sender_for_file_event(body, active_remote)
        filename = _extract_filename(body)
        events.append(
            VaracTransferEvent(
                timestamp_utc=timestamp,
                sender=sender,
                filename=filename,
                raw_line=block,
                log_path=log_path,
                sender_source=sender_source,
                sender_candidates=sender_candidates,
                log_epoch=log_epoch,
                logged_file_path=_native_receipt_path(body),
            )
        )
    context.update(sender=active_remote, timestamp=session_ts)
    return events


def _load_guard_state(settings) -> dict:
    raw = settings.get("varac_guard_state_v1", {}) if settings is not None else {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _save_guard_state(settings, state: dict) -> None:
    if settings is None:
        return
    try:
        settings.set("varac_guard_state_v1", state)
    except Exception as exc:
        log.debug("varac_guard: failed to persist state: %s", exc)


def _state_key(event: VaracTransferEvent) -> str:
    return "|".join(
        [
            event.log_path,
            str(int(event.timestamp_utc or 0.0)),
            event.sender,
            event.filename.lower(),
            *([str(event.log_epoch)] if event.log_epoch else []),
        ]
    )


def _event_to_state(event: VaracTransferEvent) -> dict:
    return {
        "timestamp_utc": float(event.timestamp_utc or 0.0),
        "sender": event.sender,
        "filename": event.filename,
        "raw_line": event.raw_line,
        "log_path": event.log_path,
        "sender_source": event.sender_source,
        "sender_candidates": list(event.sender_candidates),
        "log_epoch": event.log_epoch,
        "logged_file_path": event.logged_file_path,
    }


def _event_from_state(value: object) -> Optional[VaracTransferEvent]:
    if not isinstance(value, dict):
        return None
    try:
        candidates_raw = value.get("sender_candidates", [])
        if isinstance(candidates_raw, (list, tuple)):
            candidates = tuple(str(item or "") for item in candidates_raw if str(item or "").strip())
        else:
            candidates = tuple()
        return VaracTransferEvent(
            timestamp_utc=float(value.get("timestamp_utc", 0.0) or 0.0),
            sender=str(value.get("sender", "") or ""),
            filename=str(value.get("filename", "") or ""),
            raw_line=str(value.get("raw_line", "") or ""),
            log_path=str(value.get("log_path", "") or ""),
            sender_source=str(value.get("sender_source", "") or ""),
            sender_candidates=candidates,
            log_epoch=int(value.get("log_epoch", 0) or 0),
            logged_file_path=str(value.get("logged_file_path", "") or ""),
        )
    except Exception:
        return None


def _candidate_files(incoming_dir: Path, filename: str) -> List[Path]:
    if not _safe_filename(filename):
        return []
    candidates: List[Path] = []
    # A bounded directory walk also detects case collisions on case-sensitive
    # systems; an exact match must not silently win over another case variant.
    with os.scandir(incoming_dir) as entries:
        for index, entry in enumerate(entries):
            if index >= 4096:
                raise ValueError("incoming_folder_scan_limit")
            if entry.name.casefold() == filename.casefold():
                candidates.append(incoming_dir / entry.name)
    return candidates


def _safe_filename(filename: str) -> bool:
    return bool(filename and filename not in {".", ".."}
                and filename == filename.strip() and not filename.endswith(".")
                and not any(ch in filename for ch in '/\\:')
                and not any(ord(ch) < 32 for ch in filename))


def _resolve_incoming_dir(settings) -> Optional[Path]:
    raw = ""
    if settings is not None:
        raw = str(settings.get("varac_incoming_path", "") or "").strip()
        if not raw:
            message_paths = settings.get("message_paths", {}) or {}
            raw = str(message_paths.get("varac", "") or "").strip()
    if not raw:
        return None
    try:
        path = Path(raw).expanduser()
    except Exception:
        return None
    if not path.exists() or not path.is_dir():
        return None
    return path


def _resolve_quarantine_dir(settings, incoming_dir: Path) -> Path:
    raw = str(settings.get("varac_guard_quarantine_dir", "") or "").strip() if settings is not None else ""
    if raw:
        try:
            path = Path(raw).expanduser()
            return path
        except Exception:
            pass
    return incoming_dir / "VGuard_Quarantine"


def _local_operator_db_path() -> Path:
    return get_config_dir() / "config" / "freqinout_nets.db"


def _operator_history_trust_enabled(settings) -> bool:
    if settings is None:
        return False
    try:
        return bool(settings.get("varac_guard_allow_operator_trusted", True))
    except Exception:
        return False


def _bbs_allowed_trust_enabled(settings) -> bool:
    if settings is None:
        return False
    try:
        return bool(settings.get("varac_guard_allow_bbs_allowed_callsigns", True))
    except Exception:
        return False


def _trusted_operator_callsigns() -> List[str]:
    db_path = _local_operator_db_path()
    if not db_path.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=1.0)
        ensure_operator_checkins_schema(conn)
        cur = conn.execute("SELECT callsign FROM operator_checkins WHERE COALESCE(trusted, 0) != 0")
        return [str(row[0] or "").strip() for row in cur.fetchall() if str(row[0] or "").strip()]
    except Exception as exc:
        log.debug("varac_guard: failed to load trusted operator callsigns: %s", exc)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class _UnavailableOperatorTrust(set):
    """Explicit manual grants remain usable; unknown roster evidence is not denial."""


def _operator_allowed_callsigns(settings):
    if _operator_history_trust_enabled(settings):
        policy_text = settings.get("varac_guard_access_policy_v1", "") if settings is not None else ""
        if policy_text is not None and policy_text != '':
            from freqinout.core.bbs_access_policy import (
                normalize_access_policy, refresh_access_policy, load_access_families, load_access_membership,
            )
            try:
                policy = normalize_access_policy(policy_text)
            except ValueError:
                return _UnavailableOperatorTrust()
            if not policy["group_sources"] and not policy.get('role_sources'):
                return set(policy["manual_callsigns"])
            try:
                db_path = getattr(settings, "db_path", None)
                roster_path = Path(db_path).with_name("freqinout_nets.db") if db_path else _local_operator_db_path()
                if policy.get('role_sources'):
                    snapshot = load_access_membership(roster_path)
                    live = refresh_access_policy(policy, snapshot['families'], snapshot['roles'])
                else:
                    live = refresh_access_policy(policy, load_access_families(roster_path))
                # Newly trusted members require reviewed refresh; revoked trust
                # and removed memberships cease authorizing on the next check.
                trusted = set(policy["resolved_group_callsigns"]) & set(live["resolved_group_callsigns"])
                trusted.update(set(policy.get('resolved_role_callsigns', ())) & set(live.get('resolved_role_callsigns', ())))
            except Exception:
                return _UnavailableOperatorTrust(policy["manual_callsigns"])
            allowed = set(policy["manual_callsigns"]) | trusted
        else:
            allowed = _trusted_operator_callsigns()
        return allowed
    return ()


def _sender_allow_reason(sender: str, settings, *, operator_callsigns=None) -> str:
    if not sender:
        return ""
    if _bbs_allowed_trust_enabled(settings):
        allowed = parse_callsign_list(settings.get("varac_bbs_allowed_callsigns", "") if settings is not None else "")
        if _callsign_set_matches(sender, allowed):
            return "authorized_bbs_allowed_callsign"
    if _operator_history_trust_enabled(settings):
        allowed = _operator_allowed_callsigns(settings) if operator_callsigns is None else operator_callsigns
        if _callsign_set_matches(sender, allowed):
            return "authorized_operator_history_trusted"
    return ""


def _deny_reason_for_event(event: VaracTransferEvent) -> str:
    source = str(event.sender_source or "").strip()
    if source in {"sender_conflict", "sender_unresolved"}:
        return source
    return "unauthorized_sender"


def _is_fio_generated_helper_file(filename: object) -> bool:
    clean = Path(str(filename or "").strip()).name
    upper = clean.upper()
    return any(upper.startswith(prefix.upper()) for prefix in FIO_HELPER_FILE_PREFIXES)


def evaluate_varac_guard_event(
    event: VaracTransferEvent,
    *,
    settings,
    state: Optional[dict] = None,
    now_utc: Optional[float] = None,
    retry_seconds: int = 120,
    operator_callsigns=None,
) -> tuple[VaracGuardDecision, Optional[VaracFileActionResult], bool]:
    incoming_dir = _resolve_incoming_dir(settings)
    if incoming_dir is None:
        return (
            VaracGuardDecision(action="skip", reason="incoming_folder_missing", sender=event.sender, filename=event.filename, log_path=event.log_path),
            None,
            False,
        )

    sender = _normalize_call(event.sender)
    mode = str(settings.get("varac_guard_mode", "Log only") or "Log only").strip().lower() if settings is not None else "log only"
    now = float(now_utc if now_utc is not None else dt.datetime.now(dt.timezone.utc).timestamp())
    age = now - float(event.timestamp_utc or 0)

    def uncertain(reason: str, *, terminal: bool = False):
        if mode == "log only":
            return (VaracGuardDecision(action="review", reason=reason, sender=sender,
                                       filename=event.filename, log_path=event.log_path), None, True)
        finished = terminal or age >= max(1, retry_seconds)
        return (VaracGuardDecision(action="review" if finished else "pending", reason=reason, sender=sender,
                                   filename=event.filename, log_path=event.log_path), None, finished)

    # Persisted legacy/guessed/conflicting identity cannot authorize or destroy.
    if not sender or event.sender_source not in {"line", "session"}:
        return uncertain("sender_evidence_uncertain")
    if operator_callsigns is None:
        operator_callsigns = _operator_allowed_callsigns(settings)
    allow_reason = _sender_allow_reason(sender, settings, operator_callsigns=operator_callsigns)
    if allow_reason:
        return (
            VaracGuardDecision(action="allow", reason=allow_reason, sender=sender, filename=event.filename, log_path=event.log_path),
            None,
            True,
        )
    if isinstance(operator_callsigns, _UnavailableOperatorTrust):
        # Failed trust lookup must not delete/quarantine a potentially authorized
        # sender. Retain the event for the next normal worker scan.
        return (
            VaracGuardDecision(action="pending", reason="operator_trust_unavailable", sender=sender,
                               filename=event.filename, log_path=event.log_path),
            None, False,
        )

    if state is None:
        state = {}
    filename = str(event.filename or "").strip()
    if event.logged_file_path:
        native_path = _contained_native_receipt(event, incoming_dir)
        if native_path is None:
            return uncertain("native_receipt_path_unverified", terminal=True)
        filename = native_path.name
    deny_reason = _deny_reason_for_event(event)
    if _is_fio_generated_helper_file(filename):
        return (
            VaracGuardDecision(action="skip", reason="fio_helper_file", sender=sender, filename=filename, log_path=event.log_path),
            None,
            True,
        )

    if not _safe_filename(filename):
        return uncertain("filename_evidence_unsafe_or_missing", terminal=bool(filename))
    if not math.isfinite(event.timestamp_utc) or not math.isfinite(now) or event.timestamp_utc <= 0 or age < -5:
        return uncertain("event_time_uncertain", terminal=True)
    if age > max(1, retry_seconds):
        return uncertain("file_association_expired", terminal=True)
    try:
        candidates = _candidate_files(incoming_dir, filename)
    except (OSError, ValueError):
        return uncertain("incoming_folder_unavailable_or_too_large")
    if len(candidates) > 1:
        return uncertain("filename_ambiguous", terminal=True)

    if not candidates:
        if age < float(retry_seconds):
            return (
                VaracGuardDecision(action="pending", reason="waiting_for_delayed_file_write", sender=sender, filename=filename, log_path=event.log_path),
                None,
                False,
            )
        return (
            VaracGuardDecision(action="skip", reason="file_not_found", sender=sender, filename=filename, log_path=event.log_path),
            None,
            True,
        )

    src = candidates[0]
    if _is_fio_generated_helper_file(src.name):
        return (
            VaracGuardDecision(action="skip", reason="fio_helper_file", sender=sender, filename=src.name, source_path=str(src), log_path=event.log_path),
            None,
            True,
        )
    try:
        st = src.lstat()
        if not stat.S_ISREG(st.st_mode) or src.is_symlink() or src.parent.resolve() != incoming_dir.resolve():
            return uncertain("file_not_contained_regular_file", terminal=True)
    except Exception:
        return (
            VaracGuardDecision(action="pending", reason="file_stat_unavailable", sender=sender, filename=filename, source_path=str(src), log_path=event.log_path),
            None,
            False,
        )

    # VarAC writes and moves files outside FIO's control. This mtime check is a
    # conservative heuristic to avoid acting on an older same-name file.
    if event.timestamp_utc > 0 and float(st.st_mtime or 0.0) < (float(event.timestamp_utc) - 30.0):
        return (
            VaracGuardDecision(action="skip", reason="preexisting_file", sender=sender, filename=filename, source_path=str(src), log_path=event.log_path),
            None,
            True,
        )
    if st.st_mtime > min(now + 5, event.timestamp_utc + max(1, retry_seconds)):
        return uncertain("file_time_uncertain", terminal=True)
    associations = state.setdefault("file_associations", {})
    association_key = _state_key(event)
    identity = list(file_identity(st))
    if association_key in associations and associations[association_key] != identity:
        return uncertain("file_changed_since_receipt", terminal=True)
    associations[association_key] = identity

    if mode == "log only":
        return (
            VaracGuardDecision(action="log_only", reason=deny_reason, sender=sender, filename=filename, source_path=str(src), log_path=event.log_path),
            None,
            True,
        )

    if mode == "delete unauthorized files":
        result = delete_file(src, expected_identity=file_identity(st), incoming_dir=incoming_dir)
        if result.reason != "deleted":
            return uncertain(result.reason, terminal=result.reason in {"file_changed_before_action", "incoming_folder_changed", "verified_file_action_unavailable"})
        return (
            VaracGuardDecision(action="delete", reason=deny_reason, sender=sender, filename=filename, source_path=str(src), log_path=event.log_path),
            result,
            True,
        )

    if mode == "quarantine unauthorized files":
        quarantine_dir = _resolve_quarantine_dir(settings, incoming_dir)
        result = quarantine_file(src, quarantine_dir, expected_identity=file_identity(st), incoming_dir=incoming_dir)
        if result.reason != "quarantined":
            decision, _, done = uncertain(result.reason, terminal=bool(result.destination) or result.reason in {"file_changed_before_action", "incoming_folder_changed", "verified_file_action_unavailable"})
            return replace(decision, source_path=str(src), destination_path=result.destination), result, done
        return (
            VaracGuardDecision(action="quarantine", reason=deny_reason, sender=sender, filename=filename, source_path=str(src), destination_path=result.destination, log_path=event.log_path),
            result,
            True,
        )

    return (
        VaracGuardDecision(action="skip", reason="unknown_mode", sender=sender, filename=filename, source_path=str(src), log_path=event.log_path),
        None,
        True,
    )


def run_varac_guard(settings, *, retry_seconds: Optional[int] = None) -> VaracGuardRunResult:
    if not bool(settings.get("varac_guard_enabled", False) if settings is not None else False):
        return VaracGuardRunResult(0, 0, 0, 0, 0, 0, 0, 0, "File RX Guard disabled")

    log_paths = resolve_varac_traffic_log_paths(settings)
    if not log_paths:
        summary = "File RX Guard enabled, but no VarAC traffic log was found"
        try:
            settings.set("varac_guard_last_summary", summary)
        except Exception:
            pass
        return VaracGuardRunResult(0, 0, 0, 0, 0, 0, 0, 0, summary)

    retry_seconds = int(retry_seconds if retry_seconds is not None else settings.get("varac_guard_retry_seconds", 120) if settings is not None else 120)
    state = _load_guard_state(settings)
    seen = set(str(x) for x in state.get("processed_event_keys", []) if str(x).strip())
    processed_keys: List[str] = list(state.get("processed_event_keys", [])) if isinstance(state.get("processed_event_keys", []), list) else []
    log_cursor_map = {
        str(key): dict(value)
        for key, value in (state.get("log_cursors", {}) or {}).items()
        if isinstance(value, dict)
    } if isinstance(state.get("log_cursors", {}), dict) else {}
    pending_records = state.get("pending_events", [])
    pending_events: List[VaracTransferEvent] = []
    if isinstance(pending_records, list):
        for record in pending_records:
            event = _event_from_state(record)
            if event is not None:
                pending_events.append(event)
    now_utc = dt.datetime.now(dt.timezone.utc).timestamp()

    scanned = 0
    processed = 0
    allowed = 0
    unauthorized = 0
    deleted = 0
    quarantined = 0
    review = 0
    pending = 0
    skipped = 0
    recent_decisions: List[dict] = []
    buffered_receipts = 0
    events_by_key: dict[str, VaracTransferEvent] = {}
    for event in pending_events:
        key = _state_key(event)
        if key and key not in seen:
            events_by_key[key] = event

    for log_path in log_paths:
        log_path = Path(log_path)
        cursor_key = _log_cursor_key(log_path)
        text, next_cursor, readable = _read_log_increment(log_path, log_cursor_map.get(cursor_key, {}))
        if readable:
            log_cursor_map[cursor_key] = next_cursor
        epoch = int(next_cursor.get("epoch", 0) or 0)
        # Pending events belong to their original file epoch, never a replacement
        # log/session. Retain no destructive association across rotation/rewrite.
        for key, old_event in list(events_by_key.items()):
            if _log_cursor_key(Path(old_event.log_path)) == cursor_key and old_event.log_epoch != epoch:
                events_by_key.pop(key)
                review += 1
        if not text:
            buffered_receipts += int("FILE SUCCESSFULLY RECEIVED" in str(next_cursor.get("event_tail", "")).upper())
            continue
        text = str(next_cursor.pop("event_tail", "") or "") + str(next_cursor.pop("line_tail", "") or "") + text
        if next_cursor.get("discard_event"):
            recovery = re.search(r"(?m)^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}\s+-\s+", text)
            if recovery is None:
                continue
            text = text[recovery.start():]
            next_cursor.pop("discard_event", None)
        if not text.endswith(("\n", "\r")):
            split = text.rfind("\n")
            tail = text[split + 1:]
            next_cursor["line_tail"] = tail if len(tail) <= 4096 else ""
            if len(tail) > 4096:
                next_cursor.pop("session", None)
                next_cursor["discard_event"] = True
                next_cursor.pop("event_tail", None)
                next_cursor.pop("line_tail", None)
                review += 1
                continue
            text = text[:split + 1] if split >= 0 else ""
        headers = list(re.finditer(r"(?m)^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}\s+-\s+", text))
        if headers:
            # A following timestamp closes the previous multiline record.
            # EOF/newline alone cannot prove that a conflicting continuation
            # will not follow in the next flush/worker chunk.
            tail = text[headers[-1].start():]
            if len(tail) <= 16384:
                next_cursor["event_tail"] = tail
                buffered_receipts += int("FILE SUCCESSFULLY RECEIVED" in tail.upper())
            else:
                next_cursor.pop("session", None)
                next_cursor["discard_event"] = True
                review += 1
                continue
            text = text[:headers[-1].start()]
        context = dict(next_cursor.get("session", {}) or {})
        for event in parse_varac_transfer_events(text, log_path=str(log_path), session_state=context, log_epoch=epoch):
            key = _state_key(event)
            if key and key not in seen:
                events_by_key[key] = event
        next_cursor["session"] = context

    next_pending_events: List[dict] = []
    # One roster snapshot per worker scan, not one SQL read per received file.
    operator_callsigns = _operator_allowed_callsigns(settings) if any(
        event.sender and event.sender_source in {"line", "session"} for event in events_by_key.values()
    ) else ()
    for key, event in events_by_key.items():
        scanned += 1
        if key in seen:
            skipped += 1
            continue
        decision, action_result, should_mark = evaluate_varac_guard_event(
            event,
            settings=settings,
            state=state,
            now_utc=now_utc,
            retry_seconds=retry_seconds,
            operator_callsigns=operator_callsigns,
        )
        if decision.action == "allow":
            allowed += 1
            processed += 1
        elif decision.action == "pending":
            pending += 1
            next_pending_events.append(_event_to_state(event))
        elif decision.action == "skip":
            skipped += 1
        elif decision.action == "review":
            review += 1
            processed += 1
        else:
            processed += 1
            unauthorized += 1
            if decision.action == "delete":
                deleted += 1
            elif decision.action == "quarantine":
                quarantined += 1
        if should_mark and decision.action != "pending":
            seen.add(key)
            processed_keys.append(key)
            if len(processed_keys) > 256:
                processed_keys = processed_keys[-256:]
        if decision.action in {"allow", "log_only", "delete", "quarantine", "review", "pending"}:
            recent_decisions.append(
                {
                    "action": decision.action,
                    "reason": decision.reason,
                    "sender": decision.sender,
                    "filename": decision.filename,
                    "log_path": decision.log_path,
                    "source_path": decision.source_path,
                    "destination_path": decision.destination_path,
                }
            )
            if len(recent_decisions) > 20:
                recent_decisions = recent_decisions[-20:]
        if action_result is not None:
            log.debug("varac_guard: %s", action_result)

    state["processed_event_keys"] = processed_keys
    state["log_cursors"] = log_cursor_map
    state["pending_events"] = next_pending_events[-128:]
    pending_keys = {_state_key(event) for item in state["pending_events"] if (event := _event_from_state(item)) is not None}
    state["file_associations"] = {key: value for key, value in state.get("file_associations", {}).items() if key in pending_keys}
    overflow = max(0, len(next_pending_events) - 128)
    review += overflow
    state["last_run_utc"] = now_utc
    state["last_summary"] = {
        "scanned_events": scanned,
        "processed_events": processed,
        "allowed_events": allowed,
        "unauthorized_events": unauthorized,
        "deleted_files": deleted,
        "quarantined_files": quarantined,
        "pending_events": pending,
        "skipped_events": skipped,
        "review_events": review,
    }
    state["last_decisions"] = recent_decisions
    _save_guard_state(settings, state)

    summary = (
        f"File RX Guard {str(settings.get('varac_guard_mode', 'Log only') or 'Log only')} | "
        f"scanned {scanned}, processed {processed}, allowed {allowed}, unauthorized {unauthorized}, "
        f"deleted {deleted}, quarantined {quarantined}, pending {pending}, awaiting log completion {buffered_receipts}, needs review {review}, skipped {skipped}"
    )
    try:
        settings.set("varac_guard_last_summary", summary)
    except Exception:
        pass
    return VaracGuardRunResult(
        scanned_events=scanned,
        processed_events=processed,
        allowed_events=allowed,
        unauthorized_events=unauthorized,
        deleted_files=deleted,
        quarantined_files=quarantined,
        pending_events=pending,
        skipped_events=skipped,
        summary=summary,
        review_events=review,
    )
