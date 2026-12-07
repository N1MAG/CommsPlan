"""Saved VarAC hold selection and a worker-only FLRig port preparation plan."""

from dataclasses import dataclass, field
from pathlib import Path
import socket

from freqinout.core.config_varac_managed import read_varac_ini_source
from freqinout.core.tx_varac_native import _database_path, _ini_value
from freqinout.core.tx_varac_proxy import VaracFlrigProxy
from freqinout.core.varac_bbs_config import parse_varac_bool
from freqinout.radio_interface.rigctl_client import FLRigClient


PREFERENCE_KEY = "varac_tx_hold_by_cluster"


def cluster_membership_identity(members):
    return sorted([int(row["device_profile_id"]), int(row["instance_number"])]
                  for row in members)


def port_members(profiles, memberships):
    by_id = {int(row["id"]): row for row in profiles}
    members = []
    for row in memberships:
        radio_id = int(row["device_profile_id"])
        profile = by_id[radio_id]
        backend = str(profile.get("control_backend") or "").casefold()
        host_key, port_key = ("rig_host", "rig_port") if backend == "rigctld" else ("flrig_host", "flrig_port")
        members.append(VaracPortMember(
            radio_id, str(profile["name"]), int(row["instance_number"]),
            str(profile.get("varac_ini_path") or ""), str(profile.get("radio_model") or ""),
            backend, str(profile.get(host_key) or "127.0.0.1"), int(profile.get(port_key) or 0),
        ))
    return tuple(members)


@dataclass(frozen=True)
class VaracPortMember:
    radio_id: int
    radio_name: str = field(compare=False)
    instance_number: int
    ini: str
    model: str
    backend: str
    host: str
    port: int

    @property
    def recovery_identity(self):
        return {"radio_id": self.radio_id, "model": self.model.strip().casefold(),
                "endpoint": f"flrig:127.0.0.1:{self.port}"}

    def verify_flrig(self) -> None:
        if self.backend != "flrig":
            raise ValueError(f"{self.radio_name} · Independent hold needs a qualified FLRig connection")
        endpoint = f"{self.host}:{self.port}"
        if not self.model.strip():
            raise ValueError(f"{self.radio_name} · Set the radio model in Radio Profile, then retry.")
        actual = FLRigClient(self.host, self.port).get_transceiver_name()
        if not actual:
            raise ValueError(
                f"{self.radio_name} · FLRig at {endpoint} did not report an online radio. "
                "Check FLRig and the Rig Control endpoint, then retry."
            )
        expected = "".join(char for char in self.model.casefold() if char.isalnum())
        observed = "".join(char for char in actual.casefold() if char.isalnum())
        if not expected or not observed.endswith(expected):
            raise ValueError(
                f"{self.radio_name} · FLRig at {endpoint} reported {actual}. "
                f"This profile expects {self.model}. Check Radio Profile and Rig Control, then retry."
            )

    def verify_native(self, database: str, *, cluster_lock: bool, port: int, host: str) -> None:
        if not self.ini:
            raise ValueError(f"{self.radio_name} · Configure the VarAC INI in Software")
        try:
            ini = Path(self.ini).expanduser().resolve(strict=True)
            values = read_varac_ini_source(ini).values
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(
                f"{self.radio_name} · Could not read the VarAC INI at {self.ini}. "
                f"Check its path in Software Administration. {exc}"
            ) from exc
        if (_ini_value(values, "VARAC_CLUSTER", "InstanceNumber") != str(self.instance_number)
                or not parse_varac_bool(_ini_value(values, "VARAC_CLUSTER", "ClusterEnabled"))):
            raise ValueError(f"{self.radio_name} · Check Cluster Mode and the VarAC instance number")
        db_path = _ini_value(values, "OTHER", "DBCustomFilePath") or "VarAC.db"
        if not database:
            raise ValueError(f"{self.radio_name} · Set the shared database in VarAC Clusters, then retry.")
        try:
            same_database = _database_path(db_path, ini).samefile(Path(database).expanduser())
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(
                f"{self.radio_name} · Could not read the shared VarAC database. "
                f"Check the database path in VarAC Clusters and in VarAC. {exc}"
            ) from exc
        if not same_database:
            raise ValueError(f"{self.radio_name} · The VarAC INI uses a different database. Check VarAC Clusters and VarAC.")
        lock = _ini_value(values, "VARAC_CLUSTER", "PTTLock").casefold()
        if lock != ("on" if cluster_lock else "off"):
            raise ValueError(f"{self.radio_name} · Turn Cluster PTT Lock {'on' if cluster_lock else 'off'}")
        if self.backend == "flrig":
            section, prefix, control = "RIG_FLRIG_CONFIG", "Flrig", "flrig"
        elif self.backend == "rigctld":
            section, prefix, control = "RIG_HAMLIB_CONFIG", "HamlibRigctld", "hamlib"
        else:
            raise ValueError(f"{self.radio_name} · Review its VarAC rig-control method")
        ptt_method = _ini_value(values, "RIG_CONTROL", "RigPTTControlType").casefold()
        frequency_method = _ini_value(values, "RIG_CONTROL", "RigFreqControlType").casefold()
        accepted = {control} if control == "flrig" else {"hamlib", "rigctld", "hamlibrigctld"}
        native_host = _ini_value(values, section, prefix + "Host").casefold()
        same_host = native_host == host.casefold() or {native_host, host.casefold()} <= {"localhost", "127.0.0.1"}
        if (ptt_method not in accepted or (frequency_method and frequency_method not in accepted) or not same_host
                or _ini_value(values, section, prefix + "Port") != str(port)):
            raise ValueError(f"{self.radio_name} · Set the VarAC rig-control endpoint to {host}:{port}")

    def verify_direct_restore(self, *, cluster_lock: bool) -> None:
        """Verify the original INI route even after CommsPlan membership changes."""
        if self.backend != "flrig" or not self.ini:
            raise ValueError(f"{self.radio_name} · Review the original VarAC INI")
        values = read_varac_ini_source(Path(self.ini).expanduser().resolve(strict=True)).values
        host = _ini_value(values, "RIG_FLRIG_CONFIG", "FlrigHost").casefold()
        expected = self.host.casefold()
        same_host = host == expected or {host, expected} <= {"localhost", "127.0.0.1"}
        if (not same_host
                or _ini_value(values, "RIG_CONTROL", "RigPTTControlType").casefold() != "flrig"
                or _ini_value(values, "RIG_FLRIG_CONFIG", "FlrigPort") != str(self.port)
                or _ini_value(values, "VARAC_CLUSTER", "PTTLock").casefold() != ("on" if cluster_lock else "off")):
            raise ValueError(f"{self.radio_name} · Restore {self.host}:{self.port} and the original Cluster PTT Lock")


class VaracPortPlan:
    """Own the exact bound sockets for one reviewed, RF-disabled proxy plan."""

    def __init__(
        self, members, *, occupied=(), saved=None, admit, authority_until=None,
        rf_disabled_net_active=None, connection_session=None, recovery_directory=None, renewal_until=None,
        rf_disabled_stock=False, forwarding_enabled=None, authority_detail=None,
        net_deadline=None, verify_route=None, connection_diagnostic=None,
    ):
        if renewal_until is not None and (rf_disabled_net_active is None or not callable(renewal_until)):
            raise ValueError("Separate renewal requires an RF-disabled plan and a per-radio callback")
        if rf_disabled_net_active is not None and (
            not callable(rf_disabled_net_active) or not callable(connection_session)
            or not callable(authority_until) or recovery_directory is None
        ):
            raise ValueError("The RF-disabled net test requires scoped net and connection state and a recovery directory.")
        net_test = rf_disabled_net_active is not None
        if rf_disabled_stock and not net_test:
            raise ValueError("Stock VarAC forwarding requires an isolated RF-disabled net test")
        if forwarding_enabled is not None and (not rf_disabled_stock or not callable(forwarding_enabled)):
            raise ValueError("A saved forwarding choice requires a stock FLRig proxy")
        self.members = tuple(members)
        self.proxies = {}
        if not self.members or len({member.radio_id for member in self.members}) != len(self.members):
            raise ValueError("Select at least one VarAC radio with a distinct assignment.")
        if len({member.instance_number for member in self.members}) != len(self.members):
            raise ValueError("VarAC instance numbers must be distinct")
        upstreams = set()
        for member in self.members:
            if member.backend != "flrig" or not 0 < member.port < 65536:
                raise ValueError(f"{member.radio_name} · Configure a supported FLRig endpoint")
            try:
                addresses = frozenset(address[4][0] for address in socket.getaddrinfo(
                    member.host, member.port, type=socket.SOCK_STREAM,
                ))
            except OSError as exc:
                raise ValueError(
                    f"{member.radio_name} · Could not resolve FLRig host {member.host}. Check Rig Control."
                ) from exc
            for address in addresses:
                if (address, member.port) in upstreams:
                    raise ValueError("VarAC radios share a rig-control endpoint")
                upstreams.add((address, member.port))
            if net_test and not rf_disabled_stock:
                member.verify_flrig()
        reserved = set(occupied) | {member.port for member in self.members}
        saved = saved or {}
        try:
            for member in self.members:
                port = saved.get(str(member.radio_id))
                candidates = (port,) if port is not None else range(12445, 12545)
                for candidate in candidates:
                    if not 0 < candidate < 65536 or candidate in reserved:
                        continue
                    host = f"[{member.host}]" if ":" in member.host else member.host
                    try:
                        proxy = VaracFlrigProxy(
                            f"http://{host}:{member.port}",
                            lambda method, params, radio=member.radio_id: admit(radio, method, params),
                            listen_port=candidate,
                            authority_until=(lambda member=member: authority_until(member)) if authority_until else None,
                            renewal_until=(lambda member=member: renewal_until(member)) if renewal_until else None,
                            recovery_identity=member.recovery_identity,
                            bench_ptt=net_test,
                            require_ptt_ownership=net_test and not rf_disabled_stock,
                            rf_disabled_stock=rf_disabled_stock,
                            recovery_directory=recovery_directory,
                            net_active=(lambda radio=member.radio_id: rf_disabled_net_active(radio)) if net_test else None,
                            net_deadline=(lambda radio=member.radio_id: net_deadline(radio)) if net_deadline is not None else None,
                            verify_route=(lambda radio=member.radio_id: verify_route(radio)) if verify_route is not None else None,
                            connection_session=(lambda radio=member.radio_id: connection_session(radio)) if net_test else None,
                            connection_diagnostic=(lambda radio=member.radio_id: connection_diagnostic(radio))
                            if connection_diagnostic is not None else None,
                            forwarding_enabled=(lambda radio=member.radio_id: forwarding_enabled(radio))
                            if forwarding_enabled is not None else None,
                            authority_detail=(lambda member=member: authority_detail(member))
                            if authority_detail is not None else None,
                        )
                    except OSError:
                        continue
                    self.proxies[member.radio_id] = proxy
                    reserved.add(candidate)
                    break
                else:
                    detail = f"port {port} is occupied" if port is not None else "no local port is available"
                    raise ValueError(f"{member.radio_name} · {detail}")
        except BaseException:
            self.close()
            raise

    @property
    def ports(self):
        return {str(radio): proxy.address[1] for radio, proxy in self.proxies.items()}

    def start(self):
        for proxy in self.proxies.values():
            proxy.start()

    def close(self):
        for proxy in self.proxies.values():
            proxy.close()


def configured_ports(profiles, manifests):
    """Include unstarted application claims as well as direct rig endpoints."""
    ports = set()
    for profile in profiles:
        for key in ("flrig_port", "rig_port", "fldigi_port", "js8_port", "sdr_port"):
            if profile.get(key):
                ports.add(int(profile[key]))
    for manifest in manifests:
        for endpoint in manifest.get("ports") or ():
            if isinstance(endpoint, dict) and endpoint.get("port"):
                ports.add(int(endpoint["port"]))
    return ports
