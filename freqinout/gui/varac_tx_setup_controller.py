"""Worker-backed setup for a saved VarAC cluster."""

from dataclasses import asdict
import logging
from pathlib import Path
import platform
import socket
import time
from threading import local
from uuid import uuid4

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QDialog, QMessageBox, QVBoxLayout

from freqinout.core.launch_orchestrator import LaunchOrchestrator
from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.core.settings_manager import SettingsManager
from freqinout.core.software_status_service import SoftwareStatusService
from freqinout.core.tx_varac_connection import ConnectionState, VaracConnectionReader
from freqinout.core.varac_diagnostics import connection_reason
from freqinout.core.tx_varac_ini import apply_varac_port_ini, pending_varac_port_update
from freqinout.core.tx_varac_ptt_recovery import VaracPttRecovery, recovery_state_directory, unresolved_flrig_ports
from freqinout.core.tx_varac_setup import (
    PREFERENCE_KEY, VaracPortMember, VaracPortPlan, cluster_membership_identity, configured_ports, port_members,
)
from freqinout.core.varac_launch_recipe import legacy_varac_structured_launch
from freqinout.core.varac_native_preparation import _qualified_version, _resolve_varac_executable
from freqinout.gui.theme import resolve_theme
from freqinout.gui.varac_tx_setup import VaracTxMemberState, VaracTxSetupState, VaracTxSetupWidget


log = logging.getLogger(__name__)
_APPLIED_UNVERIFIED = "Settings applied · Connection verification pending"


class _SetupDialog(QDialog):
    busy = False

    def reject(self):
        if not self.busy:
            super().reject()


class VaracTxSetupController(QObject):
    saved = Signal()
    restore_status = Signal(int, str)
    recovery_status = Signal(object)
    recovery_issue = Signal(str)
    recovery_acknowledged = Signal(int, str)
    independent_routes_changed = Signal(object)
    _complete = Signal(object)

    def __init__(self, parent, settings_views, *, authority_until=None, launch_orchestrator=None,
                 stock_test_mode=False, stock_ptt_mode=False, persistent_stock_ptt=False,
                 net_active=None, renewal_until=None, authority_detail=None, net_deadline=None):
        super().__init__(parent)
        self._settings_views = settings_views
        self._authority_until = authority_until
        self._authority_detail = authority_detail
        self._stock_test_mode = stock_test_mode
        self._stock_ptt_mode = stock_ptt_mode
        self._persistent_stock_ptt = persistent_stock_ptt
        self._stock_forwarding = stock_test_mode or stock_ptt_mode or persistent_stock_ptt
        self._net_active = net_active
        self._net_deadline = net_deadline
        self._renewal_until = renewal_until
        self._stock_routes = {}
        self._launch_orchestrator = launch_orchestrator
        self._start_candidates = {}
        self._launch_details = {}
        self._launching = None
        if launch_orchestrator is not None:
            launch_orchestrator.sequence_finished.connect(self._launch_finished)
        self._executor = DaemonSerialExecutor(thread_name_prefix="cp-varac-hold-setup")
        self._plans = {}
        self._dialog = None
        self._cluster = None
        self._members = ()
        self._revision = 0
        self._stopping = False
        self._complete.connect(self._render_result)

    def independent_proxy(self, radio_id):
        """Cached route lookup for scheduler, station and SWR workers."""
        return self._stock_routes.get(radio_id)

    def _forwarding_requested(self, selection):
        return (self._stock_test_mode or self._stock_ptt_mode
                or self._persistent_stock_ptt and selection.get("stock_ptt_enabled") is True)

    def _publish_stock_routes(self, plan, ready=()):
        if not self._stock_forwarding or plan is None:
            return
        previous = self._stock_routes
        updated = {radio: proxy for radio, proxy in previous.items() if radio not in plan.proxies}
        updated.update((radio, plan.proxies[radio]) for radio in ready)
        if updated != previous:
            self._stock_routes = updated
            changed = tuple(radio for radio in sorted(previous.keys() | updated.keys())
                            if previous.get(radio) is not updated.get(radio))
            for member in plan.members:
                if member.radio_id in changed and member.radio_id in updated:
                    log.info("VarAC proxy %s: stock FLRig PTT route verified on port %d",
                             member.radio_name, plan.ports[str(member.radio_id)])
            self.independent_routes_changed.emit(changed)

    def _stock_connection_reader(self, member, cluster, port, target):
        process = SoftwareStatusService({})
        identity = reader = None
        diagnostic = local()

        def verify_route():
            diagnostic.code = 'route_unverified'
            member.verify_native(cluster["shared_db_path"], cluster_lock=False, host="127.0.0.1", port=port)
            diagnostic.code = 'process_unverified'
            state = process.cached_varac_process_state(target, member.ini)
            if state.get("running") is not False and (state.get("running") is not True or state.get("identity") is None):
                raise RuntimeError("VarAC process identity is unavailable; awaiting a fresh check")
            diagnostic.code = ''
            return state

        def session():
            nonlocal identity, reader
            state = verify_route()
            if state.get("running") is False:
                if reader is not None:
                    reader.close()
                identity = None
                return ""
            observed = state["identity"]
            if observed != identity:
                if reader is not None:
                    reader.close()
                reader = VaracConnectionReader(cluster["shared_db_path"], member.instance_number,
                                               reader.instance_guid if reader is not None else None, recover_history=True,
                                               process_started_at=observed[1])
                identity = observed
            evidence = reader.poll()
            if reader.protected_qso_guid:
                diagnostic.code = ''
                return reader.protected_qso_guid
            complete = reader.archive_complete
            diagnostic.code = connection_reason(evidence, archive_complete=complete)
            if not complete:
                raise RuntimeError("VarAC connection history read incomplete; awaiting bounded retry")
            if evidence.state is ConnectionState.CLOSED:
                diagnostic.code = ''
            return "" if evidence.state is ConnectionState.CLOSED else None

        def close_reader():
            if reader is not None:
                reader.close()

        session.diagnostic_code = lambda: getattr(diagnostic, 'code', 'status_unavailable')
        session.close = close_reader
        session.verify_route = verify_route
        return session

    def restore_listeners(self):
        self._executor.submit(self._scan_recovery)
        preferences = self._settings_views[0].get(PREFERENCE_KEY, {}) or {}
        for key, selection in preferences.items():
            if selection.get("ports"):
                self._executor.submit(self._restore_listener, int(key))

    def _scan_recovery(self):
        try:
            ports = unresolved_flrig_ports(recovery_state_directory())
        except (OSError, RuntimeError) as exc:
            log.warning("VarAC PTT recovery records could not be checked: %s", exc)
            self.recovery_issue.emit(str(exc))
            return
        self.recovery_issue.emit("")
        self.recovery_status.emit(ports)

    def acknowledge_recovery(self, member: VaracPortMember) -> None:
        if not self._stopping:
            self._executor.submit(self._acknowledge, member)

    def _acknowledge(self, member):
        error = ""
        port = member.port
        try:
            directory = recovery_state_directory()
            if port not in unresolved_flrig_ports(directory):
                raise ValueError("The recovery record is no longer pending")
            member.verify_flrig()
            helper = VaracPttRecovery(
                f"http://127.0.0.1:{port}", 0.8, authority_until=lambda: 0,
                state_directory=directory, acknowledge_recovery=True,
                radio_identity=member.recovery_identity,
            )
            if not helper.close():
                raise RuntimeError("The helper did not confirm acknowledgment")
        except Exception as exc:
            error = str(exc)
        self._scan_recovery()
        self.recovery_acknowledged.emit(port, error)

    def _restore_listener(self, cluster_id):
        settings = SettingsManager(runtime_worker=True)
        try:
            store = MultiRadioStore(settings.db_path)
            cluster = next((row for row in store.list_varac_clusters() if row["id"] == cluster_id), None)
            profiles = store.list_device_profiles()
            memberships = [row for row in store.list_varac_cluster_members(cluster_id=cluster_id) if row["enabled"]]
            if cluster is not None:
                self._work(-1, cluster, port_members(profiles, memberships),
                           cluster_membership_identity(memberships), "inspect")
            else:
                self.restore_status.emit(cluster_id, "Saved cluster is unavailable")
        except Exception:
            log.exception("Could not restore the VarAC proxy ports for cluster %s", cluster_id)
            self.restore_status.emit(cluster_id, "Could not load the saved cluster settings")
        finally:
            settings.close()

    def open(self, cluster, profiles, memberships):
        if self._stopping:
            return
        if self._dialog is not None:
            self._dialog.raise_()
            return
        self._cluster = dict(cluster)
        self._membership = cluster_membership_identity(memberships)
        try:
            self._members = port_members(profiles, memberships)
        except (KeyError, TypeError, ValueError):
            QMessageBox.information(self.parent(), "VarAC hold", "Refresh the cluster membership and radio settings, then retry.")
            return
        preferences = self._settings_views[0].get(PREFERENCE_KEY, {}) or {}
        self._selection = preferences.get(str(cluster["id"]), {})
        self._selected_radios = set(self._selection.get("ports", {}))
        self._dialog = dialog = _SetupDialog(self.parent())
        dialog.setWindowTitle("Set up VarAC hold")
        dialog.resize(690, 510)
        self._widget = VaracTxSetupWidget(dialog, theme=resolve_theme(self._settings_views[0]),
                                          stock_test_mode=self._stock_test_mode,
                                          stock_ptt_mode=self._stock_ptt_mode or self._persistent_stock_ptt)
        QVBoxLayout(dialog).addWidget(self._widget)
        dialog.finished.connect(self._closed)
        self._widget.scope_changed.connect(self._choose)
        self._widget.member_selection_changed.connect(self._select_member)
        self._widget.action_requested.connect(self._action)
        self._choose("radio" if self._selection.get("ports") else self._selection.get("scope", ""))
        dialog.open()

    def _closed(self):
        self._revision += 1
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.deleteLater()

    def _choose(self, scope):
        self._revision += 1
        self._scope = scope
        self._start_candidates.clear()
        self._launch_details.clear()
        self._render()
        if scope == "radio" and self._selection.get("ports"):
            self._action("inspect", "")

    def _select_member(self, member_id, checked):
        if self._scope != "radio" or self._selection.get("ports") or self._dialog.busy:
            return
        if checked:
            self._selected_radios.add(member_id)
        else:
            self._selected_radios.discard(member_id)
        self._render()

    def _render(self, *, ports=None, states=None, busy=False, detail="", prepare_failed=False,
                apply_blocked=False):
        ports, states = ports or {}, states or {}
        self._dialog.busy = busy
        self._visible_ports = ports
        self._visible_states = states
        direct = self._selection.get("direct", {})
        saved_members = tuple(VaracPortMember(**row) for row in self._selection.get("restore_members", ()))
        displayed = {member.radio_id: member for member in self._members}
        if self._scope == "radio":
            displayed.update((member.radio_id, member) for member in saved_members)
        members = tuple(VaracTxMemberState(
            str(member.radio_id), member.radio_name, "VarAC", member.instance_number,
            {"flrig": "FLRig", "rigctld": "rigctld"}.get(member.backend, member.backend or "Unknown"),
            proxy_host="127.0.0.1" if str(member.radio_id) in ports else "",
            proxy_port=ports.get(str(member.radio_id)),
            direct_host=direct.get(str(member.radio_id), [member.host, member.port])[0],
            direct_port=direct.get(str(member.radio_id), [member.host, member.port])[1] or None,
            status=states.get(
                member.radio_id,
                "Direct control" if self._scope == "radio" and str(member.radio_id) not in self._selected_radios
                else "Review rig control" if not member.port
                else "Waiting for VarAC" if str(member.radio_id) in ports else "Configured",
            ),
            detail=self._launch_details.get(str(member.radio_id), ""),
            action="start" if str(member.radio_id) in self._start_candidates else "",
            action_label="Start VarAC" if str(member.radio_id) in self._start_candidates else "",
            selected=str(member.radio_id) in self._selected_radios,
        ) for member in displayed.values())
        if self._scope == "radio":
            status = "Apply blocked" if apply_blocked else (
                "VarAC port setup stopped" if prepare_failed else "VarAC connection setup"
            )
            if not ports:
                action = "prepare"
                if self._selection.get("ports"):
                    label = "Retry saved VarAC ports"
                else:
                    label = "Retry VarAC port setup" if prepare_failed else "Set up VarAC ports"
            elif all(
                states.get(int(radio_id), "").startswith((
                    _APPLIED_UNVERIFIED, "Waiting for VarAC", "Port activity observed",
                ))
                for radio_id in ports
            ):
                if self._persistent_stock_ptt and not self._forwarding_requested(self._selection):
                    action, label = "apply", "Enable VarAC TX"
                else:
                    action, label = "verify", "Verify connections"
            else:
                action, label = "apply", "Apply in VarAC"
            if self._selection.get("ports"):
                message = "Restore direct control to change which radios are included."
            else:
                message = "Select the radios to include. The other radios keep their direct connections."
        elif self._scope == "cluster":
            status, action, label = "Cluster PTT Lock", "cluster", "Verify and save cluster hold"
            message = "Use the original rig-control endpoints and enable Cluster PTT Lock in each listed instance."
        else:
            status, action, label, message = "", "", "", ""
        self._widget.set_state(VaracTxSetupState(
            str(self._cluster["name"]), members, self._scope, status,
            "\n".join(filter(None, (detail, message))), busy=busy, ports_published=bool(ports),
            primary_action=action, primary_label=label, can_restore=bool(self._selection.get("ports")),
            can_select_members=self._scope == "radio" and not self._selection.get("ports"),
            primary_enabled=action != "prepare" or bool(self._selected_radios),
        ))

    def _action(self, action, _member_id):
        if self._stopping or self._dialog is None or self._dialog.busy:
            return
        start_request = None
        if action == "start":
            start_request = self._start_candidates.get(_member_id)
            if start_request is None:
                return
            if self._launch_orchestrator.is_active():
                self._render(ports=self._visible_ports, states=self._visible_states,
                             detail="Launch Control is busy. Choose Start VarAC when it finishes.")
                return
        if action == "later":
            self._dialog.reject()
            return
        if action == "cluster" and self._selection.get("ports"):
            answer = QMessageBox.question(
                self._dialog, "Switch to Cluster PTT Lock",
                "Restore the direct endpoints and turn on Cluster PTT Lock in each VarAC instance. "
                "Close the affected instances before closing the proxy ports. Verify the saved settings now?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if action == "prepare" and not self._selection.get("ports"):
            if not self._selected_radios:
                return
            answer = QMessageBox.question(
                self._dialog, "Set up VarAC ports",
                "CommsPlan will check the saved settings and reserve a local port for each selected radio. "
                "Your current VarAC settings stay in place until you choose Apply in VarAC.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if action == "restore":
            answer = QMessageBox.question(
                self._dialog, "Restore direct control",
                "Close the selected VarAC instances. CommsPlan will restore and verify their original "
                "rig settings before closing the proxy ports.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if action == "apply":
            action = "check_apply"
        self._queue_action(action, start_request)

    def _queue_action(self, action, start_request=None):
        if action not in {"verify", "start", "check_apply"}:
            self._start_candidates.clear()
            self._launch_details.clear()
        progress = (
            "Checking saved settings and reserving VarAC ports…"
            if action == "prepare" else "Checking saved settings and connections…"
        )
        if action == "start":
            progress = "Checking the selected VarAC instance, INI and proxy port…"
        elif action == "check_apply":
            progress = "Checking whether the selected VarAC instances are closed…"
        self._render(ports=self._visible_ports, states=self._visible_states, busy=True, detail=progress)
        try:
            self._executor.submit(
                self._work, self._revision, self._cluster, self._members, self._membership, action, start_request,
                frozenset(self._selected_radios),
            )
        except RuntimeError as exc:
            log.warning("VarAC %s could not start: %s", action, exc)
            self._render(ports=self._visible_ports, states=self._visible_states,
                         detail="Could not start the setup check. Reopen VarAC hold setup and retry.",
                         prepare_failed=action == "prepare")

    @staticmethod
    def _check_varac_stopped(settings, profiles, members):
        process_status = SoftwareStatusService(settings)
        process_status.pin_process_inventory(force=True)
        by_id = {int(profile["id"]): profile for profile in profiles}
        for member in members:
            profile = by_id.get(member.radio_id, {})
            target = str(profile.get("varac_install_path") or "").strip()
            try:
                executable = _resolve_varac_executable(target) if target else None
            except ValueError:
                executable = None
            if executable is None or executable.name.casefold() != "varac.exe":
                raise ValueError(f"{member.radio_name} · Select VarAC.exe for status in Software "
                                 "Administration so CommsPlan can verify that the instance is closed.")
            ini = str(Path(member.ini).expanduser().absolute()) if member.ini else ""
            observed = process_status.cached_varac_process_state(str(executable.absolute()), ini)
            if observed.get("running") is True or observed.get("pids"):
                raise ValueError(f"{member.radio_name} · Close VarAC and retry. "
                                 "The selected VarAC instance is running.")
            if observed.get("running") is not False:
                raise ValueError(f"{member.radio_name} · Close VarAC and retry. CommsPlan could not "
                                 "verify that the selected instance is closed.")

    @staticmethod
    def _check_selected_ini_ownership(members, unselected):
        for member in members:
            if not member.ini:
                continue  # The native settings check reports the missing path.
            selected_path = Path(member.ini).expanduser()
            for peer in unselected:
                if not peer.ini:
                    continue
                other_path = Path(peer.ini).expanduser()
                shared = selected_path.resolve() == other_path.resolve()
                if not shared:
                    try:
                        shared = selected_path.samefile(other_path)
                    except FileNotFoundError:
                        pass
                if shared:
                    raise ValueError(
                        f"{member.radio_name} and {peer.radio_name} share a VarAC INI. "
                        "Assign separate INIs in Software Administration before applying."
                    )

    @staticmethod
    def _start_candidate(settings, profile, member, executable):
        if not profile.get("runtime_active") or not profile.get("use_varac"):
            return None
        items = LaunchOrchestrator.read_status_recipe_items(
            settings.db_path, settings.all(), member.radio_id,
        )
        rows = [item for item in items if item["name"] == "VarAC"]
        if len(rows) != 1:
            return None
        item = rows[0]
        readiness = item["readiness_policy"]
        control = readiness.get("launch_control")
        if item["operator_starts"] or not (
                control == "cp" or not control and item["bundle_enabled"] and item["startup_included"]):
            return None

        command = item["effective_command"]
        expected = legacy_varac_structured_launch(
            {"install_path": executable, "ini_path": member.ini}, platform_name=platform.system(),
        )
        if expected is None or not command:
            raise ValueError("Start with your saved launcher. CommsPlan could not verify its INI selector.")
        env = item["environment"]
        if platform.system() == "Windows":
            same_launcher = Path(command[0]).resolve() == Path(executable).resolve()
        else:
            same_launcher = Path(command[0]).name.casefold() in {"wine", "wine64", "wine-stable"}
        if (not same_launcher or list(command[1:]) != expected["launch_arguments"]
                or env.get("WINEPREFIX") != expected["environment"].get("WINEPREFIX")
                or item["radio_ids"] != [member.radio_id]
                or item["configuration_paths"].get("ini_path") != member.ini):
            raise ValueError("Start with your saved launcher. CommsPlan could not verify its INI selector.")
        return {
            **item,
            "launch_path_override": command[0],
            "launch_command_override": "",
            "launch_arguments": command[1:],
            "readiness_policy": {
                **readiness, "process_executable": executable, "process_ini": member.ini,
                "wine_prefix": env.get("WINEPREFIX", ""),
                "launch_recipe": {"executable": command[0], "launch_arguments": command[1:]},
            },
        }

    def _work(self, revision, cluster, members, membership, action, start_request=None, selected=None):
        key = str(cluster["id"])
        ports, states, stored = {}, {}, None
        detail, issue = "", ""
        candidates, launch_details, start_item = {}, {}, None
        settings = None
        plan = None
        try:
            settings = SettingsManager(runtime_worker=True)
            store = MultiRadioStore(settings.db_path)
            profiles = store.list_device_profiles()
            by_id = {int(profile["id"]): profile for profile in profiles}
            live = [row for row in store.list_varac_cluster_members(cluster_id=cluster["id"])
                    if int(row["enabled"]) == 1]
            current = dict(settings.get(PREFERENCE_KEY, {}) or {})
            previous = current.get(key, {})
            plan = self._plans.get(key)
            journal_dir = Path(settings.db_path).parent / "backups" / "varac-port-setup"

            def update_inis(selected, *, restore):
                if restore and not previous.get("ini_plan_id"):
                    return False
                executables = resolve_executables(selected)
                if previous["ini_targets"] != executables:
                    raise ValueError("Restore the original VarAC installation paths before retrying this port plan.")
                return apply_varac_port_ini(
                    selected, previous["database"], previous["ports"],
                    original_lock=bool(previous.get("original_lock")), restore=restore,
                    journal_dir=journal_dir, cluster_id=previous["ini_plan_id"],
                    version=qualified_version(executables),
                    check_stopped=lambda: self._check_varac_stopped(settings, profiles, selected),
                    finalize=lambda: None,
                )

            def resolve_executables(selected):
                return {str(member.radio_id): str(_resolve_varac_executable(
                    by_id.get(member.radio_id, {}).get("varac_install_path"))) for member in selected}

            def qualified_version(executables):
                versions = {_qualified_version("", "", Path(path)) for path in set(executables.values())}
                if len(versions) != 1:
                    raise ValueError("Use the same supported VarAC version for every instance in this port plan.")
                return versions.pop()

            if action != "restore" and (
                    cluster_membership_identity(live) != membership or port_members(profiles, live) != members
                    or any(row["shared_db_path"] != cluster["shared_db_path"] for row in live)):
                raise ValueError("Cluster configuration changed. Close setup and open it again to review the saved settings.")
            if action in {"cluster", "restore"}:
                if action == "restore" and not previous.get("ports"):
                    raise ValueError("There is no saved port plan to restore")
                restore_members = tuple(VaracPortMember(**row) for row in previous.get("restore_members", ()))
                if previous.get("ports") and not restore_members:
                    raise ValueError("Original VarAC settings are unavailable")
                if action == "cluster" and any(member not in members for member in restore_members):
                    raise ValueError("Verify the original direct settings before applying a changed cluster scope.")
                if action == "cluster" and pending_varac_port_update(journal_dir, previous.get("ini_plan_id")):
                    raise ValueError("Choose Restore direct control to recover the interrupted VarAC INI update first.")
                if previous.get("ports"):
                    self._check_varac_stopped(settings, profiles, restore_members)
                restored = action == "restore" and update_inis(restore_members, restore=True)
                for member in restore_members if action == "restore" else members:
                    if action == "restore":
                        if not restored:
                            try:
                                member.verify_direct_restore(cluster_lock=bool(previous.get("original_lock")))
                            except ValueError as exc:
                                raise ValueError(f"This plan has no automatic backup. Restore the original "
                                                 f"settings in VarAC, close it, then retry. {exc}") from exc
                    else:
                        member.verify_native(cluster["shared_db_path"], cluster_lock=True,
                                             host=member.host, port=member.port)
                    states[member.radio_id] = "Saved direct settings verified · live connection not checked"
                if action == "cluster":
                    current[key] = {"scope": "cluster", "members": membership,
                                    "database": cluster["shared_db_path"]}
                else:
                    previous_scope = previous.get("original_scope")
                    if previous_scope == "cluster":
                        current[key] = {"scope": "cluster", "members": previous["members"],
                                        "database": previous["database"]}
                    else:
                        current.pop(key, None)
                settings.set(PREFERENCE_KEY, current)
                stored = current
                if plan is not None:
                    self._publish_stock_routes(plan)
                    plan.close()
                    del self._plans[key]
                if action == "cluster":
                    detail = "Cluster hold saved. Saved settings verified. Live verification pending."
                elif restored:
                    detail = "Direct settings restored and verified. Reopen VarAC to use direct control."
                else:
                    detail = "Direct settings verified. Reopen VarAC to use direct control."
            else:
                saved_ports = previous.get("ports", {})
                if saved_ports and selected is not None and set(saved_ports) != selected:
                    raise ValueError("The saved radio selection changed. Reopen VarAC hold setup.")
                scoped = saved_ports if saved_ports else selected or ()
                unselected = tuple(member for member in members if str(member.radio_id) not in scoped)
                members = tuple(member for member in members if str(member.radio_id) in scoped)
                if not members or len(members) != len(scoped):
                    raise ValueError("Review the radio selection. Restore direct control if a saved member is missing.")
                if action in {"prepare", "check_apply", "apply"}:
                    self._check_selected_ini_ownership(members, unselected)
                if plan is not None and plan.members != members:
                    raise ValueError("Restore the previous direct settings before preparing a changed port plan.")
                if previous.get("ports") and (previous.get("database") != cluster["shared_db_path"]
                        or previous.get("members") != membership or previous.get("direct") != {
                        str(m.radio_id): [m.host, m.port] for m in members}
                        or tuple(VaracPortMember(**row) for row in previous.get("restore_members", ())) != members):
                    raise ValueError("Restore the previous direct settings before preparing a changed port plan.")
                if action == "start" and plan is None:
                    raise ValueError("The assigned proxy port is unavailable. Choose Retry saved VarAC ports before starting.")
                if action in {"check_apply", "apply"} and not previous.get("ports"):
                    raise ValueError("Prepare and review the saved ports before applying them in VarAC.")
                prepared = False
                if plan is None:
                    saved = previous.get("ports") if previous.get("members") == membership else None
                    if not saved:
                        reviewed_cluster = (
                            previous.get("scope") == "cluster"
                            and previous.get("members") == membership
                            and previous.get("database") == cluster["shared_db_path"]
                        )
                        original_lock = bool(cluster["ptt_lock_enabled"] or reviewed_cluster)
                        for member in members:
                            member.verify_native(cluster["shared_db_path"], cluster_lock=original_lock,
                                                 host=member.host, port=member.port)
                    occupied = configured_ports(profiles, store.list_software_instance_manifests())
                    for other_key, other in current.items():
                        if other_key != key:
                            occupied.update(other.get("ports", {}).values())
                    options = {}
                    if self._stock_forwarding:
                        executables = resolve_executables(members)
                        readers = {}
                        stock_members = {member.radio_id: member for member in members}

                        def admit(radio, _method, _params):
                            if not route_enabled(radio):
                                return False
                            stock_members[radio].verify_flrig()
                            return True

                        def route_enabled(radio):
                            return self.independent_proxy(radio) is plan.proxies[radio]

                        options = {
                            "rf_disabled_stock": True,
                            "rf_disabled_net_active": self._net_active,
                            "net_deadline": self._net_deadline,
                            "connection_session": lambda radio: readers[radio](),
                            "connection_diagnostic": lambda radio: readers[radio].diagnostic_code(),
                            "verify_route": lambda radio: readers[radio].verify_route(),
                            "renewal_until": self._renewal_until,
                            "recovery_directory": recovery_state_directory(),
                            "authority_detail": self._authority_detail,
                        }
                        if self._persistent_stock_ptt:
                            options["forwarding_enabled"] = route_enabled
                    else:
                        admit = lambda *_: False
                    plan = VaracPortPlan(members, occupied=occupied, saved=saved, admit=admit,
                                         authority_until=self._authority_until, **options)
                    try:
                        if self._stock_forwarding:
                            for member in members:
                                radio = str(member.radio_id)
                                readers[member.radio_id] = self._stock_connection_reader(
                                    member, cluster, plan.ports[radio], executables[radio])
                        plan.start()
                        if not saved:
                            # Preparing listeners keeps a verified cluster hold in scope.
                            current[key] = {"scope": "cluster" if reviewed_cluster else "bench",
                                            "members": membership, "ports": plan.ports,
                                            "database": cluster["shared_db_path"],
                                            "original_scope": "cluster" if reviewed_cluster else None,
                                            "original_lock": original_lock,
                                            "restore_members": [asdict(member) for member in members],
                                            "direct": {str(m.radio_id): [m.host, m.port] for m in members}}
                            settings.set(PREFERENCE_KEY, current)
                    except Exception:
                        plan.close()
                        raise
                    self._plans[key] = plan
                    mode = "stock FLRig PTT" if self._forwarding_requested(previous) and not self._stock_test_mode else (
                        "RF-disabled stock FLRig test" if self._stock_test_mode else "read-only"
                    )
                    for member in members:
                        log.info("VarAC proxy %s: 127.0.0.1:%d -> %s:%d (%s)",
                                 member.radio_name, plan.ports[str(member.radio_id)],
                                 member.host, member.port, mode)
                    if not saved:
                        stored = current
                        prepared = True
                ports = plan.ports
                if action not in {"check_apply", "apply"} and pending_varac_port_update(
                    journal_dir, previous.get("ini_plan_id"),
                ):
                    raise ValueError("VarAC INI recovery pending. Close the affected instances and choose "
                                     "Apply in VarAC or Restore direct control.")
                if action in {"check_apply", "apply"}:
                    if previous["ports"] != ports:
                        raise ValueError("Prepare and review the saved ports before applying them in VarAC.")
                    if any(not proxy.status().listening for proxy in plan.proxies.values()):
                        raise ValueError("Start the saved proxy ports before applying the VarAC settings.")
                    self._check_varac_stopped(settings, profiles, members)
                if action == "apply":
                    if not previous.get("ini_plan_id"):
                        executables = resolve_executables(members)
                        qualified_version(executables)
                        previous = {**previous, "scope": "bench",
                                    "ini_plan_id": uuid4().hex, "ini_targets": executables}
                        current[key] = previous
                        settings.set(PREFERENCE_KEY, current)
                        stored = current
                    update_inis(members, restore=False)
                    detail = "VarAC settings saved. Reopen VarAC, then verify connections."
                if action == "start":
                    if not previous.get("ini_plan_id") or previous.get("scope") != "bench":
                        raise ValueError("Apply and verify the VarAC port settings before starting.")
                    radio_id = start_request["radio_ids"][0]
                    member = next(member for member in members if member.radio_id == radio_id)
                    profile = by_id[radio_id]
                    native_targets = {str(path) for blocker in store.varac_native_launch_blockers()
                                      for path in blocker.get("targets", ())}
                    if native_targets.intersection((member.ini, str(profile.get("varac_vara_ini_path") or ""))):
                        raise ValueError("Resolve the pending VarAC configuration recovery in Station Health.")
                    executable = str(_resolve_varac_executable(profile.get("varac_install_path")))
                    if previous["ini_targets"].get(str(radio_id)) != executable:
                        raise ValueError("The VarAC installation changed. Review the port setup before starting.")
                    candidate = self._start_candidate(settings, profile, member, executable)
                    if candidate != start_request:
                        raise ValueError("The saved VarAC launcher changed. Review the port setup before starting.")
                    attribution = LaunchOrchestrator.read_process_attribution_items(
                        settings.db_path, settings.all(), (candidate,),
                    )
                    test_port = ports[str(radio_id)]
                    if plan.proxies[radio_id].address != ("127.0.0.1", test_port) or not plan.proxies[radio_id].status().listening:
                        raise ValueError("The assigned proxy port is unavailable. Choose Retry saved VarAC ports before starting.")
                    with socket.create_connection(("127.0.0.1", test_port), timeout=0.8):
                        pass
                    if Path(member.ini).expanduser().is_symlink():
                        raise ValueError("The VarAC INI path changed. Review the port setup before starting.")
                    member.verify_native(cluster["shared_db_path"], cluster_lock=False,
                                         host="127.0.0.1", port=test_port)
                    member.verify_flrig()
                    self._check_varac_stopped(settings, profiles, (member,))
                    start_item = (candidate, time.monotonic(), attribution)
                elif action != "check_apply":
                    original_lock = bool(current[key].get("original_lock"))
                    verification_errors = []
                    needs_apply = False
                    ready_radios = []
                    ptt_results = []
                    for member in members:
                        try:
                            snapshot = plan.proxies[member.radio_id].status()
                            if not snapshot.listening:
                                raise ValueError(f"{member.radio_name} · Proxy port unavailable. Reopen setup to retry.")
                            if not prepared:
                                try:
                                    member.verify_native(cluster["shared_db_path"], cluster_lock=False,
                                                         host="127.0.0.1", port=ports[str(member.radio_id)])
                                except (OSError, RuntimeError, ValueError) as proxy_error:
                                    try:
                                        member.verify_native(cluster["shared_db_path"], cluster_lock=original_lock,
                                                             host=member.host, port=member.port)
                                    except (OSError, RuntimeError, ValueError):
                                        raise proxy_error from None
                                else:
                                    ready_radios.append(member.radio_id)
                                    states[member.radio_id] = _APPLIED_UNVERIFIED
                                    if action == "verify":
                                        try:
                                            member.verify_flrig()
                                        except (OSError, RuntimeError, ValueError) as exc:
                                            states[member.radio_id] += f" · {exc}"
                                            verification_errors.append(str(exc))
                                        else:
                                            fresh = (snapshot.last_read_at is not None
                                                     and time.monotonic() - snapshot.last_read_at < 10)
                                            states[member.radio_id] = (
                                                "Port activity observed · VarAC identity unverified" if fresh else "Waiting for VarAC"
                                            )
                                        if snapshot.last_ptt_block:
                                            ptt_results.append(
                                                f"{member.radio_name} · Last VarAC PTT blocked: {snapshot.last_ptt_block}"
                                            )
                                        elif self._forwarding_requested(previous):
                                            result = ("PTT-on request observed" if snapshot.ptt_on_seen
                                                      else "No VarAC PTT-on request seen on this port")
                                            ptt_results.append(f"{member.radio_name} · {result}")
                                    continue
                            states[member.radio_id] = "Proxy port ready · Original VarAC settings saved"
                            needs_apply = True
                        except (OSError, RuntimeError, ValueError) as exc:
                            states[member.radio_id] = str(exc)
                            verification_errors.append(str(exc))
                    if (action == "apply" and self._persistent_stock_ptt
                            and not previous.get("stock_ptt_enabled")
                            and len(ready_radios) == len(members)):
                        previous = {**previous, "stock_ptt_enabled": True}
                        current[key] = previous
                        settings.set(PREFERENCE_KEY, current)
                        stored = current
                    enable_pending = self._persistent_stock_ptt and not self._forwarding_requested(previous)
                    if verification_errors:
                        issue = "Review VarAC settings and connections\n" + "\n".join(verification_errors)
                        detail = "Review the VarAC status for each selected radio below."
                    elif needs_apply:
                        detail = "VarAC ports ready to review."
                    elif enable_pending:
                        detail = "The saved ports are read-only. Close the selected VarAC instances, then choose Enable VarAC TX."
                    elif action in {"apply", "inspect", "prepare"} and previous.get("ini_plan_id"):
                        for member in members:
                            try:
                                key_id = str(member.radio_id)
                                candidate = None
                                if self._launch_orchestrator is not None:
                                    candidate = self._start_candidate(
                                        settings, by_id[member.radio_id], member, previous["ini_targets"][key_id],
                                    )
                                if candidate is not None:
                                    candidates[key_id] = candidate
                                else:
                                    launch_details[key_id] = "Open this instance with its usual launcher."
                            except Exception as exc:
                                launch_details[str(member.radio_id)] = str(exc)
                        if candidates:
                            detail = "VarAC settings applied. Use Start VarAC on the updated radio, then verify connections."
                            if len(candidates) != len(members):
                                detail += " Open the other instances with their usual launchers."
                        elif self._launch_orchestrator is not None:
                            detail = "VarAC settings applied. Open the updated instances with their usual launchers, then verify connections."
                    if ptt_results:
                        detail = "\n".join(filter(None, (*ptt_results, detail)))
                    self._publish_stock_routes(plan, ready_radios if self._forwarding_requested(previous) else ())
        except Exception as exc:
            detail = issue = str(exc) or type(exc).__name__
            if plan is not None and self._plans.get(key) is plan:
                ports = plan.ports
                if action in {"inspect", "verify"}:
                    self._publish_stock_routes(plan)
        finally:
            if settings is not None:
                settings.close()
        if issue and (revision == -1 or action in {"prepare", "check_apply", "apply"}):
            log.warning("VarAC port setup for cluster %s stopped: %s", key, issue)
        elif action == "prepare":
            log.info("VarAC port setup for cluster %s prepared %d ports", key, len(ports))
        self._complete.emit((revision, ports, states, detail, issue, stored, key,
                             action, candidates, launch_details, start_item))

    @Slot(object)
    def _render_result(self, result):
        (revision, ports, states, detail, issue, stored, key,
         action, candidates, launch_details, start_item) = result
        if self._stopping:
            return
        if revision == -1:
            self.restore_status.emit(int(key), issue)
        if stored is not None:
            for view in self._settings_views:
                view.remember_committed_value(PREFERENCE_KEY, stored)
            self.saved.emit()
        if self._dialog is not None and revision == self._revision:
            if action == "check_apply":
                confirmed = not issue and self._confirm_test_port_apply()
                if not self._stopping and self._dialog is not None and revision == self._revision:
                    if confirmed:
                        self._queue_action("apply")
                    else:
                        self._render(ports=ports or self._visible_ports, states=self._visible_states,
                                     detail=detail, apply_blocked=bool(issue))
                return
            if action != "start":
                self.restore_status.emit(int(key), issue)
            if stored is not None:
                self._selection = stored.get(key, {})
                self._selected_radios = set(self._selection.get("ports", {}))
                if not self._selection.get("ports"):
                    self._scope = self._selection.get("scope", "")
            if action in {"apply", "inspect", "prepare"}:
                self._start_candidates = candidates
                self._launch_details = launch_details
            if start_item is not None and not issue:
                item, checked_at, attribution = start_item
                self._launching = str(item["radio_ids"][0])
                self._render(ports=ports, states=self._visible_states, busy=True,
                             detail="Starting the selected VarAC instance…")
                try:
                    if self._launch_orchestrator.start_verified_varac_test_instance(item, checked_at, attribution):
                        return
                    detail = "Launch Control is busy. Choose Start VarAC when it finishes."
                except Exception as exc:
                    detail = str(exc)
                self._launching = None
            self._render(ports=ports, states=states or (self._visible_states if action in {"apply", "start"} else {}),
                         detail=detail, prepare_failed=action == "prepare" and bool(issue),
                         apply_blocked=action == "apply" and bool(issue))

    def _confirm_test_port_apply(self):
        title = "Apply VarAC connection test settings?"
        if self._stock_ptt_mode or self._persistent_stock_ptt:
            title = "Apply VarAC TX coordination settings?"
            explanation = ("VarAC can transmit through CommsPlan outside a net. During a net, "
                           "the current link can finish before new transmit requests are held on that radio. "
                           "Keep CommsPlan running while VarAC uses these ports. During crash recovery, "
                           "keep other apps on the same radio idle.")
        elif self._stock_test_mode:
            explanation = ("Keep RF physically inhibited. These stock FLRig test ports can forward PTT and "
                           "frequency changes once ready. Keep other apps idle on the same radio during recovery.")
        else:
            explanation = ("Use these ports with RF disabled. VarAC can read the radio through them. "
                           "To transmit or change frequency again, choose Restore direct control.")
        answer = QMessageBox.question(
            self._dialog, title,
            explanation + "\n\n"
            "CommsPlan will back up the selected VarAC settings and turn off Cluster PTT Lock.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    @Slot(object)
    def _launch_finished(self, summary):
        if self._stopping or self._launching is None or summary.get("trigger") != "varac-test-port":
            return
        member_id, self._launching = self._launching, None
        result = next((row for row in summary["results"] if row.get("radio_ids") == [int(member_id)]), {})
        if result.get("status") in {"launched", "already_running"}:
            self._start_candidates.pop(member_id, None)
            self._launch_details[member_id] = (
                "VarAC is running. Verify connections to check the proxy port."
            )
            detail = "Verify connections after opening VarAC."
        else:
            detail = result.get("detail") or "VarAC was not started. Choose Start VarAC to retry."
            self._launch_details[member_id] = detail
        self._render(ports=self._visible_ports, states=self._visible_states, detail=detail)

    def stop(self):
        self._stopping = True
        if self._dialog is not None:
            self._dialog.busy = False
            self._dialog.reject()
        self._executor.submit(self._close_all)
        self._executor.shutdown(wait=False)

    def _close_all(self):
        self._stock_routes = {}
        for plan in self._plans.values():
            plan.close()
        self._plans.clear()

    def is_stopped(self):
        return self._stopping and not self._executor.thread_alive
