"""Worker-only checks for a VarAC cluster PTT-lock binding."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import time
from typing import Callable, Mapping

from freqinout.core.config_varac_managed import read_varac_ini_source
from freqinout.core.tx_varac_connection import ConnectionState, VaracConnectionReader
from freqinout.core.varac_bbs_config import _infer_wine_prefix_from_path, parse_varac_bool
from freqinout.radio_interface.js8_status import varac_connection_in_progress


@dataclass(frozen=True)
class VaracNativeMember:
    name: str
    ini_path: str | Path
    db_path: str | Path
    instance_number: int
    status: Callable[[], Mapping[str, object]]
    rig_ptt: Callable[[], bool]


@dataclass
class _MemberConnection:
    process_identity: tuple[int, float]
    reader: VaracConnectionReader
    link_open: bool = False


def _ini_value(values: Mapping[str, Mapping[str, str]], section: str, key: str) -> str:
    sections = [row for name, row in values.items() if name.casefold() == section.casefold()]
    if len(sections) != 1:
        return ""
    matches = [value for name, value in sections[0].items() if name.casefold() == key.casefold()]
    return str(matches[0]).strip().strip('"') if len(matches) == 1 else ""


def _native_path(value: str, ini_path: Path) -> Path:
    text = str(value).strip().strip('"')
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", text)
    if os.name != "nt" and match:
        drive = match.group(1).lower()
        relative = PureWindowsPath(text).parts[1:]
        prefix = _infer_wine_prefix_from_path(ini_path)
        mapped = prefix / "dosdevices" / f"{drive}:"
        if mapped.exists():
            root = mapped
        elif drive == "z":
            root = Path("/")
        else:
            root = prefix / f"drive_{drive}"
        # Windows paths are case-insensitive while Wine's host directories may
        # use different case. Accept only an unambiguous host match.
        for part in relative:
            direct = root / part
            if direct.exists():
                root = direct
                continue
            matches = [entry for entry in root.iterdir() if entry.name.casefold() == part.casefold()]
            if len(matches) != 1:
                raise ValueError(f"Wine path component is missing or ambiguous: {part}")
            root = matches[0]
        return root
    path = Path(text).expanduser()
    return path if path.is_absolute() else ini_path.parent / path


def _database_path(value: str | Path, ini_path: Path) -> Path:
    path = _native_path(str(value), ini_path)
    if path.is_dir():
        path = path / "VarAC.db"
    return path.resolve(strict=True)


def _fresh(stamp: object, max_age: float, now: float) -> bool:
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and 0 < value <= now and now - value <= max_age


class VaracNativeBinding:
    """A specific shared database and the native members that can key it.

    Construction and all methods perform filesystem or native status work.
    The caller must run them on the radio coordination worker.
    """

    def __init__(self, db_path: str | Path, members: tuple[VaracNativeMember, ...]):
        self.path = Path(db_path).expanduser().resolve(strict=True)
        database = self.path.stat()
        if not stat.S_ISREG(database.st_mode) or database.st_nlink != 1:
            raise ValueError("VarAC cluster database must be a single-link regular file")
        self._identity = (database.st_dev, database.st_ino)
        self._members = tuple(members)
        if not self._members:
            raise ValueError("No VarAC cluster members are configured")
        numbers = [member.instance_number for member in self._members]
        if any(type(number) is not int or number <= 0 for number in numbers) or len(set(numbers)) != len(numbers):
            raise ValueError("VarAC cluster instance numbers must be distinct positive integers")
        self.member_names = tuple(member.name for member in self._members)
        self._connections: dict[int, _MemberConnection] = {}
        self.validate()

    def validate(self) -> None:
        database = self.path.stat()
        if (not stat.S_ISREG(database.st_mode) or database.st_nlink != 1
                or (database.st_dev, database.st_ino) != self._identity):
            raise ValueError("VarAC cluster database identity changed")
        for member in self._members:
            ini = Path(member.ini_path).expanduser().resolve(strict=True)
            values = read_varac_ini_source(ini).values
            if not parse_varac_bool(_ini_value(values, "VARAC_CLUSTER", "ClusterEnabled")):
                raise ValueError(f"{member.name}: VarAC Cluster is not enabled")
            if not parse_varac_bool(_ini_value(values, "VARAC_CLUSTER", "PTTLock")):
                raise ValueError(f"{member.name}: VarAC PTT Lock is not enabled")
            native_number = _ini_value(values, "VARAC_CLUSTER", "InstanceNumber")
            if native_number != str(member.instance_number):
                raise ValueError(f"{member.name}: VarAC cluster instance number changed")
            configured = _ini_value(values, "OTHER", "DBCustomFilePath")
            configured_db = _database_path(configured or "VarAC.db", ini)
            if (not configured_db.samefile(self.path)
                    or not _database_path(member.db_path, ini).samefile(self.path)):
                raise ValueError(f"{member.name}: VarAC database does not match the cluster")

    def _connection_open(self, number: int, status: Mapping[str, object], now: float) -> bool:
        tracked = self._connections.get(number)
        identity = status.get("process_identity")
        if (status.get("process_running") is not True
                or not _fresh(status.get("process_checked_monotonic"), 30.0, now)
                or not isinstance(identity, tuple) or len(identity) != 2):
            return bool(tracked and tracked.link_open)
        if tracked is None or tracked.process_identity != identity:
            # Do not carry connection evidence across a verified process
            # restart. The cluster still needs its process, log and PTT checks.
            reader = VaracConnectionReader(self.path, number, tracked.reader.instance_guid if tracked else None)
            tracked = _MemberConnection(identity, reader)
            self._connections[number] = tracked
        evidence = tracked.reader.poll()
        if evidence.state is ConnectionState.OPEN:
            tracked.link_open = True
        elif evidence.state is ConnectionState.CLOSED:
            tracked.link_open = False
        return tracked.link_open

    def is_idle(self) -> bool | None:
        """Return idle only with fresh process, reader, and PTT evidence."""
        try:
            self.validate()
            observations = [(member, member.status()) for member in self._members]
            if any(not isinstance(status, Mapping) for _, status in observations):
                return None
            now = time.monotonic()
            # Observe every member even while a peer is busy. The row we may
            # publish is cluster-wide, so none of these readers grants idle.
            db_links = [self._connection_open(member.instance_number, status, now)
                        for member, status in observations]
            if any(db_links) or any(varac_connection_in_progress(status) or status.get("busy") is True
                                    or status.get("db_transfer_active") is True for _, status in observations):
                return False
            for member, status in observations:
                if status.get("busy") is not False:
                    return None
                ptt = member.rig_ptt()
                if ptt is True:
                    return False
                if ptt is not False:
                    return None
            now = time.monotonic()
            for _, status in observations:
                if (status.get("process_running") is not True
                        or status.get("reader_available") is not True
                        or not _fresh(status.get("process_checked_monotonic"), 30.0, now)
                        or not _fresh(status.get("reader_checked_monotonic"), 5.0, now)):
                    return None
        except Exception:
            return None
        return True
