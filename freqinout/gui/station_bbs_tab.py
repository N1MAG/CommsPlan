from __future__ import annotations

"""Station-owned administration surface for the shared Managed BBS catalog.

This tab owns operator-facing BBS administration. It uses bounded catalog
interfaces and may update a configured radio's BBS adapter fields, but it does
not scan folders, reconcile sources, or publish a live directory on the UI
thread. Those operations remain owned by their background services.
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from html import escape
import datetime as dt
import json
import math
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Iterable, Mapping, Optional

from PySide6.QtCore import QEvent, QObject, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from freqinout.core.varac_bbs_location_creation import (
    location_operation_count, location_revision, observe_location_parent, pending_location_operations, save_location, suggested_folder_name,
)
from freqinout.core.settings_manager import SettingsManager
from freqinout.core.bbs_access_policy import access_policy_description, effective_callsigns, normalize_access_policy, validate_location_access
from freqinout.core.bbs_named_access_policy import POLICY_ID, POLICY_REV, POLICY_REFS, combine_policies, list_named_policies, policy_refs, project_policies, project_policy, sanitize_named_locations
from freqinout.gui.bbs_access_lookup import BbsAccessLookupEditor
from freqinout.gui.identity_collection import IdentityCollection
from freqinout.gui.callsign_list import CallsignList, GroupMembershipView
from freqinout.gui.bbs_access_summary import AccessSummaryController
from freqinout.gui.theme import ThemedItemCheckDelegate
from freqinout.gui.responsive_geometry import CompactActionRow, WrappingControlLayout
from freqinout.core import varac_bbs_library_store as bbs_library_store
from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name
from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.sqlite_utils import connect_sqlite
from freqinout.core.varac_bbs_library_store import (
    BbsArtifactAdminRow,
    BbsLocationRecord,
    bbs_library_db_path_from_settings,
    list_bbs_admin_rows,
    list_bbs_artifact_location_ids,
    list_bbs_locations,
    load_station_bbs_sweeper_rules,
    save_station_bbs_sweeper_rules,
    set_bbs_artifact_locations,
    upsert_bbs_location,
)
from freqinout.core.varac_bbs_sweeper import (
    BbsSweeperRule,
    bbs_sweeper_rules_to_data,
    load_bbs_sweeper_rules,
)
from freqinout.core.varac_bbs_initialization import (
    BbsInitializationResult,
    initialize_station_bbs_library,
)
from freqinout.core.varac_bbs_vault import DEFAULT_LOCATION_ID, hash_access_code, compute_default_managed_root
from freqinout.gui.help_registry import resolve_help_host
from freqinout.gui.theme import (
    ThemedCheckBox,
    button_height_for_font,
    button_style,
    control_width_for_text,
    fit_text_action_button,
    contrast_text_for_background,
    label_style,
    resolve_theme,
    style_splitter_handles,
    item_view_height_for_rows,
)


MAX_ARTIFACT_ROWS = 200
_LOCATION_ID_ROLE = Qt.UserRole
_ARTIFACT_ID_ROLE = Qt.UserRole + 1


@dataclass(frozen=True)
class _ArtifactDisplay:
    row: BbsArtifactAdminRow
    rows: tuple[BbsArtifactAdminRow, ...]
    location_names: tuple[str, ...]
    published_location_ids: tuple[str, ...]


@dataclass(frozen=True)
class _BbsCatalogSnapshot:
    profiles: tuple[dict[str, object], ...]
    locations: tuple[BbsLocationRecord, ...]
    artifact_rows: tuple[BbsArtifactAdminRow, ...]
    default_location_id: str
    allowed_callsigns: frozenset[str]
    limit_access_enabled: bool
    sweeper_rules: tuple[dict[str, object], ...]
    managed_root: str = ""
    station_catalog: object = None
    automation_status: str = ""
    automation_readiness: tuple[tuple[str, str], ...] = ()
    automation_editor_revision: int = 0
    pending_locations: tuple[dict, ...] = ()
    location_parent_observation: object = None
    location_operation_total: int = 0
    station_access_policy: object = None
    station_admission_known: bool = False
    varac_node_ids: frozenset[int] = frozenset()
    named_policies: tuple[dict, ...] = ()
    named_policies_error: str = ""
    named_policy_errors: tuple[tuple[str, str], ...] = ()
    helper_rows: tuple[BbsArtifactAdminRow, ...] = ()
    publication_fingerprints: tuple[tuple[str, str], ...] = ()
    automation_workspace: object = None
    current_helpers: tuple[dict, ...] = ()
    default_retention_days: int = 14
    library_total: int = 0


def _automation_folder_reason(location: BbsLocationRecord) -> str:
    if not location.enabled:
        return "Disabled"
    # Automation records catalogue links; it never writes to this folder.
    return ""


class _GuiRetiredWorker(QObject):
    """Return Python-owned QObjects to the GUI before their deferred deletion.

    Worker-thread destruction can invert Qt's connection mutex with the GIL
    while the GUI is constructing widgets or applying its shared stylesheet.
    Work and immutable result preparation remain on the background thread.
    """

    def __init__(self):
        super().__init__()
        self._return_thread = QApplication.instance().thread()

    def _publish(self, signal, *args):
        self.moveToThread(self._return_thread)
        signal.emit(*args)


class _BbsCatalogWorker(_GuiRetiredWorker):
    """Load one bounded immutable BBS snapshot away from the GUI thread."""

    finished = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, generation: int, db_path: Path, *, automation_editor_revision: int = 0, location_operation_offset: int = 0, library_query=None) -> None:
        super().__init__()
        self.generation = int(generation)
        self.db_path = Path(db_path)
        self.automation_editor_revision = int(automation_editor_revision)
        self.location_operation_offset = int(location_operation_offset)
        self.library_query = dict(library_query or {})

    @Slot()
    def run(self) -> None:
        try:
            try:
                store = MultiRadioStore(self.db_path)
                profiles = tuple(dict(row) for row in store.list_device_profiles())
            except Exception:
                # A catalog-only/upgrade database may not have radio tables
                # yet. That must not suppress otherwise valid BBS content.
                profiles = tuple()
            try:
                varac_node_ids = frozenset(int(row['id']) for row in store.list_varac_nodes())
            except Exception:
                varac_node_ids = frozenset()
            with connect_sqlite(self.db_path) as conn:
                bbs_library_store.ensure_bbs_library_schema(conn)
                if not conn.in_transaction:
                    conn.execute('BEGIN')
                locations = tuple(list_bbs_locations(conn, include_disabled=True))
                try:
                    named_policies = tuple(list_named_policies(conn))
                    named_policies_error = ''
                except Exception as exc:
                    named_policies, named_policies_error = (), str(exc)
                named_checks = sanitize_named_locations(conn, [dict(loc.metadata or {}, id=loc.location_id, open_rule=loc.access_rule, enabled=loc.enabled) for loc in locations])
                named_policy_errors = tuple((row['id'], row['bbs_access_policy_error']) for row in named_checks if row.get('bbs_access_policy_error'))
                from freqinout.core.station_bbs_state import load_station_bbs_catalog
                station_catalog = load_station_bbs_catalog(conn)
                default_row = conn.execute(
                    "SELECT value FROM bbs_library_meta WHERE key='station_default_location_id' LIMIT 1"
                ).fetchone()
                root_row = conn.execute("SELECT value FROM bbs_library_meta WHERE key='station_managed_root' LIMIT 1").fetchone()
                default_retention_days = bbs_library_store._global_retention_days(conn)
                permission_rows = dict(
                    conn.execute(
                        "SELECT key, value FROM bbs_library_meta "
                        "WHERE key IN ('station_allowed_callsigns', 'station_limit_access_enabled', 'station_access_policy_v1')"
                    ).fetchall()
                )
                from freqinout.core.bbs_catalog_query import catalog_page
                query = dict(self.library_query)
                group = query.pop('group_key', None)
                if group is not None:
                    from freqinout.gui.bbs_library_filters import _groups
                    query['group_location_ids'] = tuple(loc.location_id for loc in locations if tuple(group) in _groups(loc))
                page = catalog_page(conn, **query)
                artifact_rows = tuple(page['rows'])
                library_total = page['total']
                helper_rows = tuple(list_bbs_admin_rows(conn, location_id="", limit=MAX_ARTIFACT_ROWS, helper_files=True))
                publication_fingerprints = tuple((key, bbs_library_store.bbs_publication_fingerprint(conn, key))
                    for key in sorted({row.artifact_id for row in (*artifact_rows, *helper_rows)}))
                station_rules = load_station_bbs_sweeper_rules(conn)
                from freqinout.core.bbs_rule_workspace import load_rule_workspace
                rule_workspace = load_rule_workspace(self.db_path)
                if station_rules is None:
                    station_rules = rule_workspace['legacy_rules']
                sweeper_rules = tuple(station_rules)
                from freqinout.core.varac_bbs_automation import automation_status
                automation_summary = automation_status(conn)
                pending_locations = pending_location_operations(conn, offset=self.location_operation_offset)
                operation_total = location_operation_count(conn)
                if isinstance(station_catalog, Mapping) and not station_catalog.get("enabled", True):
                    automation_summary = "Automatic placement paused: station BBS is disabled. " + automation_summary
            allowed = frozenset(
                value.strip().upper()
                for value in re.split(
                    r"[,;\s]+",
                    str(permission_rows.get("station_allowed_callsigns", "") or ""),
                )
                if value.strip()
            )
            root = str(root_row[0] or "") if root_row else ""
            default_id = str(default_row[0] or "") if default_row else DEFAULT_LOCATION_ID
            default = next((location for location in locations if location.location_id == default_id), None)
            parent = str(Path(root) / "locations") if root else ""
            parent_observation = observe_location_parent(parent)
            from freqinout.core.bbs_helper_status import prepare_helper_status
            helper_profiles = tuple(dict(profile, varac_bbs_vault_managed_root=root or compute_default_managed_root(profile.get('varac_bbs_dir'))) for profile in profiles)
            current_helpers = prepare_helper_status(helper_profiles)
            self._publish(self.finished,
                self.generation,
                _BbsCatalogSnapshot(
                    station_catalog=station_catalog,
                    varac_node_ids=varac_node_ids,
                    named_policies=named_policies, named_policies_error=named_policies_error, named_policy_errors=named_policy_errors,
                    station_access_policy=permission_rows.get('station_access_policy_v1'),
                    station_admission_known=('station_limit_access_enabled' in permission_rows and
                        (str(permission_rows['station_limit_access_enabled']) != '1' or bool(allowed))),
                    profiles=profiles,
                    locations=locations,
                    artifact_rows=artifact_rows,
                    library_total=library_total,
                    helper_rows=helper_rows,
                    current_helpers=current_helpers,
                    default_retention_days=default_retention_days,
                    publication_fingerprints=publication_fingerprints,
                    default_location_id=str(default_row[0] or "").strip() if default_row else "",
                    allowed_callsigns=allowed,
                    limit_access_enabled=(
                        str(permission_rows.get("station_limit_access_enabled", "0") or "0") == "1"
                    ),
                    sweeper_rules=sweeper_rules,
                    automation_workspace=rule_workspace,
                    managed_root=str(root_row[0] or "") if root_row else "",
                    automation_status=str(automation_summary or ""),
                    automation_readiness=tuple((location.location_id, _automation_folder_reason(location)) for location in locations),
                    automation_editor_revision=self.automation_editor_revision,
                    pending_locations=pending_locations,
                    location_parent_observation=parent_observation,
                    location_operation_total=operation_total,
                ),
            )
        except Exception as exc:
            self._publish(self.failed, self.generation, str(exc))


class _BbsInitializationWorker(_GuiRetiredWorker):
    """Prepare/import one Managed BBS library away from the GUI thread."""

    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, db_path: Path, live_dir: Path, import_existing: bool) -> None:
        super().__init__()
        self.db_path = Path(db_path)
        self.live_dir = Path(live_dir)
        self.import_existing = bool(import_existing)

    @Slot()
    def run(self) -> None:
        try:
            self._publish(self.finished,
                initialize_station_bbs_library(
                    self.db_path,
                    self.live_dir,
                    import_existing_files=self.import_existing,
                )
            )
        except Exception as exc:
            self._publish(self.failed, str(exc))


class _BbsLocationSaveWorker(_GuiRetiredWorker):
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, db_path, request):
        super().__init__()
        self.db_path = db_path
        self.request = request

    @Slot()
    def run(self):
        try:
            if self.request.get('preview_duration'):
                from freqinout.core.bbs_retention import prepare_duration_review
                with connect_sqlite(self.db_path) as conn:
                    bbs_library_store.ensure_bbs_library_schema(conn)
                    result = prepare_duration_review(conn, self.request['values'], apply_existing=self.request.get('apply_existing_duration', False))
                self._publish(self.finished, dict(duration_preview=result, request=self.request))
            else:
                self._publish(self.finished, save_location(self.db_path, self.request))
        except Exception as exc:
            self._publish(self.failed, str(exc))


class _BbsAutomationRetryWorker(_GuiRetiredWorker):
    finished = Signal(int)
    failed = Signal(str)

    def __init__(self, db_path: Path) -> None:
        super().__init__()
        self.db_path = Path(db_path)

    @Slot()
    def run(self) -> None:
        try:
            from freqinout.core.varac_bbs_automation import request_automation_retry
            self._publish(self.finished, int(request_automation_retry(self.db_path)))
        except Exception as exc:
            self._publish(self.failed, str(exc))


class _BbsPublicationWorker(_GuiRetiredWorker):
    """One explicit publication transaction; no widget/settings owner crosses threads."""
    finished = Signal()
    failed = Signal(str)

    def __init__(self, db_path, operation, artifact_id="", location_id="", keep=True, changes=(), expected=None, publication_baselines=None):
        super().__init__()
        self.db_path = Path(db_path)
        self.operation = str(operation)
        self.artifact_id = str(artifact_id)
        self.location_id = str(location_id)
        self.keep = bool(keep)
        self.changes = tuple(changes)
        self.expected = tuple(expected) if expected is not None else None
        self.publication_baselines = dict(publication_baselines) if publication_baselines is not None else None

    @staticmethod
    def _validate_original(conn, artifact_id):
        row = conn.execute('SELECT source_path,size,mtime_ns,source_state,deleted FROM bbs_artifacts WHERE artifact_id=?', (artifact_id,)).fetchone()
        if row is None or row[3] != 'present' or row[4]:
            raise ValueError('The original is unavailable. Locate it and refresh before republishing.')
        try:
            info = Path(row[0]).lstat()
        except OSError as exc:
            raise ValueError('The original is unavailable. Locate it and refresh before republishing.') from exc
        if not stat.S_ISREG(info.st_mode) or (info.st_size, info.st_mtime_ns) != (row[1], row[2]):
            raise ValueError('The original changed. Refresh and review it before republishing.')

    @Slot()
    def run(self):
        try:
            with connect_sqlite(self.db_path) as conn:
                bbs_library_store.ensure_bbs_library_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                with conn:
                    if self.operation == "apply":
                        if self.publication_baselines is not None:
                            for key in {change[0] for change in self.changes}:
                                if self.publication_baselines.get(key) != bbs_library_store.bbs_publication_fingerprint(conn, key):
                                    raise ValueError('BBS publication changed since these choices were staged. Refresh, review the checkboxes again, or Revert. Your staged work is retained.')
                        by_artifact = defaultdict(dict)
                        for artifact_id, location_id, enabled in self.changes:
                            by_artifact[artifact_id][location_id] = enabled
                        for artifact_id, changes in by_artifact.items():
                            if any(changes.values()):
                                self._validate_original(conn, artifact_id)
                            current = set(list_bbs_artifact_location_ids(conn, artifact_id))
                            for location_id, enabled in changes.items():
                                current.add(location_id) if enabled else current.discard(location_id)
                            set_bbs_artifact_locations(conn, artifact_id=artifact_id, location_ids=current)
                    elif self.operation in {"remove", "remove_helper"}:
                        if self.operation == "remove_helper":
                            row = conn.execute("SELECT source_path,size,mtime_ns FROM bbs_artifacts WHERE artifact_id=?", (self.artifact_id,)).fetchone()
                            current = bbs_library_store.list_bbs_admin_rows(conn, artifact_id=self.artifact_id, limit=MAX_ARTIFACT_ROWS + 1)
                            locations = tuple(sorted((item.location_id, item.publication_state) for item in current))
                            if row is None or self.expected != (*row, locations):
                                raise ValueError("This copy or its locations changed. Refresh and review it before removing it.")
                        bbs_library_store.remove_bbs_artifact_from_all_locations(conn, artifact_id=self.artifact_id)
                    elif self.operation == "republish":
                        self._validate_original(conn, self.artifact_id)
                        if self.expected is not None:
                            location = next((loc for loc in list_bbs_locations(conn, include_disabled=True) if loc.location_id == self.location_id), None)
                            terms = conn.execute('SELECT retention_class,expires_utc FROM bbs_location_artifacts WHERE artifact_id=? AND location_id=?', (self.artifact_id, self.location_id)).fetchone()
                            source = conn.execute('SELECT source_path,size,mtime_ns FROM bbs_artifacts WHERE artifact_id=?', (self.artifact_id,)).fetchone()
                            current = (bbs_library_store.bbs_publication_fingerprint(conn, self.artifact_id), location_revision(location), (terms[0], terms[1] or '') if terms else None, tuple(source) if source else None)
                            if current != self.expected:
                                raise ValueError('Publication or location changed. Refresh and review republication again.')
                        bbs_library_store.republish_bbs_artifact(conn, artifact_id=self.artifact_id, location_id=self.location_id)
                    elif self.operation == "keep":
                        bbs_library_store.set_bbs_artifact_keep(conn, artifact_id=self.artifact_id, location_id=self.location_id, keep=self.keep)
                    else:
                        raise ValueError("Unknown BBS publication action")
            self._publish(self.finished, )
        except Exception as exc:
            self._publish(self.failed, str(exc))


_DETACHED_BBS_CATALOG_JOBS: dict[int, tuple[QThread, QObject]] = {}


def _release_detached_bbs_catalog_job(job_id: int) -> None:
    job = _DETACHED_BBS_CATALOG_JOBS.get(int(job_id))
    if job is None:
        return
    if not job[0].wait(0):
        QTimer.singleShot(50, QApplication.instance(), lambda ident=job_id: _release_detached_bbs_catalog_job(ident))
        return
    job[0].deleteLater()
    _DETACHED_BBS_CATALOG_JOBS.pop(int(job_id), None)


def _access_text(value: object) -> str:
    text = str(value or "public").strip().replace("_", " ")
    return text.title() if text else "Public"


def _retention_text(mode: object, days: object) -> str:
    normalized = str(mode or "global_default").strip().lower()
    try:
        day_count = int(days or 0)
    except (TypeError, ValueError):
        day_count = 0
    if normalized == "expire_after_days":
        return f"Expires after {day_count} day{'s' if day_count != 1 else ''}"
    if normalized == "manual":
        return "Keep until manually removed"
    return "Station default retention"


def _health_text(row: BbsArtifactAdminRow) -> str:
    state = str(row.publication_state or "").strip().lower()
    if state == "published":
        return "Published"
    if state == "source_missing":
        return "Missing source"
    if state == "deleted":
        return "Deleted source"
    if state == "retention_expired":
        return "Retention expired"
    if state == "operator_disabled":
        return "Operator disabled"
    return state.replace("_", " ").title() or "Not published"


def _byte_text(value: object) -> str:
    try:
        size = max(0, int(value or 0))
    except (TypeError, ValueError):
        return "Unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:g} {unit}" if unit == "B" else f"{size / 1:g} {unit}"
        size /= 1024
    return f"{size:g} GB"


def _modified_detail(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "modified time unknown"
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        utc_value = parsed.astimezone(dt.timezone.utc)
        local_value = parsed.astimezone()
        return f"Local {local_value.strftime('%Y-%m-%d %H:%M:%S %Z')}; UTC {utc_value.strftime('%Y-%m-%d %H:%M:%S Z')}"
    except ValueError:
        return f"modified {raw}"


def _expires_text(row: BbsArtifactAdminRow, *, now_utc: dt.datetime | None = None) -> str:
    """Return a short operator-facing expiry without changing persisted state."""

    state = str(row.publication_state or "").strip().lower()
    if state == "operator_disabled":
        return "Removed"
    if state == "retention_expired":
        return "Expired"
    if str(getattr(row, "retention_class", "") or "").strip().lower() == "keep":
        return "Never"
    raw = str(row.expires_utc or "").strip()
    if not raw:
        return "No expiry"
    try:
        expires = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return "Unknown"
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.timezone.utc)
    now = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    remaining = (expires.astimezone(dt.timezone.utc) - now).total_seconds()
    if remaining <= 0:
        return "Expired"
    if remaining <= 86400:
        return "Today"
    return f"{int(math.ceil(remaining / 86400.0))}d"


class StationBbsTab(QWidget):
    """A bounded, database-backed catalog view for station Managed BBS work."""

    catalog_published = Signal(object)
    automation_scan_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None, *, settings: object | None = None) -> None:
        super().__init__(parent)
        self.settings = settings if settings is not None else SettingsManager()
        self._selected_location_id = ""
        self._publishing_location_id = ""
        self._visitor_location_id = ""
        self._locations_by_id: dict[str, BbsLocationRecord] = {}
        self._display_rows: dict[str, _ArtifactDisplay] = {}
        self._loading = False
        self._pending_publication: dict[tuple[str, str], bool] = {}
        self._publication_review_conflicts: set[tuple[str, str]] = set()
        self._publication_fingerprints: dict[str, str] = {}
        self._staged_publication_baselines: dict[str, str] = {}
        self._artifact_filter = "all"
        self._library_offset = 0
        self._library_total = 0
        self._library_snapshot_query = None
        self._library_query_timer = QTimer(self)
        self._library_query_timer.setSingleShot(True)
        self._library_query_timer.setInterval(180)
        self._library_query_timer.timeout.connect(self.refresh_catalog)
        self._artifact_selection_initialized = False
        self._compact_layout = False
        self._responsive_signature: tuple[int, int, int] | None = None
        self._editing_location_id = ""
        self._location_editor_dirty = False
        self._location_save_thread = None
        self._location_save_worker = None
        self._location_operation_id = ""
        self._location_resume_request = None
        self._location_child_auto = True
        self._pending_location_operations = ()
        self._location_operation_offset = 0
        self._location_operation_total = 0
        self._location_form_revision = 0
        self._location_attempt_revision = -1
        self._location_attempt_request = None
        self._location_editor_loading = False
        self._station_retention_days = 14
        self._station_allowed_callsigns: set[str] = set()
        self._station_limit_access_enabled = False
        self._station_access_policy = None
        self._station_admission_known = False
        self._varac_node_ids = frozenset()
        self._named_policies = {}
        self._named_policies_error = ""
        self._named_policy_errors = {}
        self._location_policy_revision = ""
        self._location_policy_references = []
        self._location_policy_reference_error = ''
        self._inline_policy_editor = None
        self._central_policy_editor = None
        self._policy_mutation_active = False
        self._policy_reveal_target = None
        self._policy_reveal_timer = QTimer(self)
        self._policy_reveal_timer.setSingleShot(True)
        self._policy_reveal_timer.timeout.connect(self._reveal_policy_content)
        self._catalog_rows: tuple[BbsArtifactAdminRow, ...] = ()
        self._helper_catalog_rows: tuple[BbsArtifactAdminRow, ...] = ()
        self._catalog_generation = 0
        self._catalog_refresh_pending = False
        self._catalog_thread: QThread | None = None
        self._catalog_worker: _BbsCatalogWorker | None = None
        self._initialization_thread: QThread | None = None
        self._initialization_worker: _BbsInitializationWorker | None = None
        self._automation_retry_thread: QThread | None = None
        self._automation_retry_worker: _BbsAutomationRetryWorker | None = None
        self._publication_thread: QThread | None = None
        self._publication_worker: _BbsPublicationWorker | None = None
        self._publication_request = None
        self._publication_refresh_pending = False
        self._publication_refresh_for_helper = False
        self._automation_scan_busy = False
        self._automation_station_enabled = True
        self._initialization_profile_id = 0
        self._initialization_live_dir = ""
        self._catalog_shutdown = False
        self._pending_location_status = ""
        self._pending_publication_status = ""
        self._pending_radio_status = ""
        self._automation_rules: list[dict[str, object]] = []
        self._automation_saved_rules: list[dict[str, object]] = []
        self._automation_selected_rule_id = ""
        self._automation_dirty = False
        self._automation_loading = False
        self._automation_editor_revision = 0
        self._automation_readiness: dict[str, str] = {}
        self._automation_rule_drafts = {}
        self._pending_rule_draft_ids = set()
        self._rule_form_generation = 0
        self._automation_form_id = ''
        self._automation_store_workspace = {}
        self._automation_repair_choices = {}
        from freqinout.gui.bbs_rule_preparation import RuleWorkspaceQueue
        self._rule_queue = RuleWorkspaceQueue(bbs_library_db_path_from_settings(self.settings))
        self._rule_queue.result.connect(self._rule_workspace_ready)
        self._rule_draft_timer = QTimer(self)
        self._rule_draft_timer.setSingleShot(True)
        self._rule_draft_timer.setInterval(250)
        self._rule_draft_timer.timeout.connect(self._flush_rule_drafts)
        self._build_ui()
        for edit in (self.automation_name_edit, self.automation_from_calls_edit, self.automation_subject_contains_edit):
            edit.textChanged.connect(self._mark_rule_form_draft)
        for box in (self.automation_enabled_chk, self.automation_source_varac_chk, self.automation_source_flmsg_chk, self.automation_source_flamp_chk):
            box.toggled.connect(self._mark_rule_form_draft)
        self.automation_copy_mode_combo.currentIndexChanged.connect(self._mark_rule_form_draft)
        self.automation_targets_list.itemChanged.connect(self._mark_rule_form_draft)
        self.refresh_catalog()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        self.bbs_title = QLabel("CommsPlan BBS")
        self.bbs_title.setObjectName("stationBbsTitle")
        self.bbs_title.setAccessibleName("CommsPlan BBS")
        title_row.addWidget(self.bbs_title)
        self.summary_label = QLabel("Loading catalog…")
        self.summary_label.setWordWrap(True)
        title_row.addWidget(self.summary_label, 1)
        self.help_btn = QPushButton("Help")
        self.help_btn.setToolTip("Open the Managed BBS workflow help.")
        self.help_btn.setAccessibleName("Managed BBS help")
        self.help_btn.clicked.connect(self._open_context_help)
        title_row.addWidget(self.help_btn)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.setToolTip("Refresh the bounded Managed BBS catalog view.")
        self.refresh_btn.setAccessibleName("Refresh Managed BBS catalog")
        self.refresh_btn.clicked.connect(self.refresh_catalog)
        title_row.addWidget(self.refresh_btn)
        layout.addLayout(title_row)

        self.why_label = QLabel("One shared file library for your station’s BBS radios.")
        self.why_label.setWordWrap(True)
        self.why_label.setToolTip("Configure serving radios, locations and access, then publish files. Catalog changes preserve original source files.")
        layout.addWidget(self.why_label)

        self.service_tabs = QTabWidget(self)
        self.service_tabs.setObjectName("stationBbsServiceTabs")
        self.service_tabs.setAccessibleName("BBS service workspace")
        self.service_tabs.setUsesScrollButtons(True)
        self.service_tabs.setDocumentMode(True)
        layout.addWidget(self.service_tabs, 1)

        self.radio_service_page = QWidget(self.service_tabs)
        radio_layout = QVBoxLayout(self.radio_service_page)
        radio_layout.setContentsMargins(10, 10, 10, 10)
        radio_layout.setSpacing(8)
        self.radio_title = QLabel("Radio Service")
        radio_layout.addWidget(self.radio_title)
        radio_copy = QLabel(
            "Choose the radio service to review. Radios share one station library; live serving follows saved access rules. "
            "VarAC application paths remain in Radio Settings."
        )
        radio_copy.setWordWrap(True)
        radio_copy.setAccessibleName("Radio Service summary")
        radio_layout.addWidget(radio_copy)
        radio_selection_row = QHBoxLayout()
        radio_selection_row.setContentsMargins(0, 0, 0, 0)
        radio_selection_row.addWidget(QLabel("Serving radio"))
        self.radio_service_selector = QComboBox(self.radio_service_page)
        self.radio_service_selector.setAccessibleName("BBS radio selector")
        self.radio_service_selector.setToolTip("Choose a configured radio to review its BBS service state and settings.")
        self.radio_service_selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.radio_service_selector.setMinimumContentsLength(28)
        self.radio_service_selector.currentIndexChanged.connect(self._on_radio_selector_changed)
        radio_selection_row.addWidget(self.radio_service_selector, 1)
        radio_layout.addLayout(radio_selection_row)
        self.radio_selector_summary = QLabel("Select a configured radio to review its service state.")
        self.radio_selector_summary.setWordWrap(True)
        self.radio_selector_summary.setAccessibleName("Selected radio service summary")
        radio_layout.addWidget(self.radio_selector_summary)
        radio_editor = QGroupBox("Selected radio BBS service", self.radio_service_page)
        radio_editor_layout = QGridLayout(radio_editor)
        radio_editor_layout.setContentsMargins(8, 8, 8, 8)
        radio_editor_layout.setHorizontalSpacing(8)
        radio_editor_layout.setVerticalSpacing(6)
        service_options = QGroupBox("Service options", radio_editor)
        service_options.setAccessibleName("Selected radio BBS service options")
        service_options_layout = QVBoxLayout(service_options)
        service_options_layout.setContentsMargins(8, 6, 8, 6)
        service_options_layout.setSpacing(4)
        self.radio_service_enabled_chk = QCheckBox("Enable VarAC BBS")
        self.radio_publish_enabled_chk = QCheckBox("Publish the CommsPlan catalog")
        self.radio_announce_enabled_chk = QCheckBox("Announce BBS")
        service_options_layout.addWidget(self.radio_service_enabled_chk)
        service_options_layout.addWidget(self.radio_publish_enabled_chk)
        service_options_layout.addWidget(self.radio_announce_enabled_chk)
        radio_editor_layout.addWidget(service_options, 0, 0, 1, 3)
        radio_editor_layout.addWidget(QLabel("Live BBS folder"), 1, 0)
        self.radio_live_dir_edit = QLineEdit()
        self.radio_live_dir_edit.setPlaceholderText("VarAC live BBS folder for the selected radio")
        self.radio_live_dir_edit.setAccessibleName("Selected radio live BBS folder")
        radio_editor_layout.addWidget(self.radio_live_dir_edit, 1, 1)
        self.radio_live_dir_browse_btn = QPushButton("Browse")
        self.radio_live_dir_browse_btn.clicked.connect(self._browse_radio_live_dir)
        radio_editor_layout.addWidget(self.radio_live_dir_browse_btn, 1, 2)
        self.radio_native_paths_toggle = QToolButton(radio_editor)
        self.radio_native_paths_toggle.setText("Managed in Radio Settings")
        self.radio_native_paths_toggle.setCheckable(True)
        self.radio_native_paths_toggle.setToolTip("Show the selected radio's managed VarAC install and outbox paths.")
        self.radio_native_paths_toggle.setAccessibleName("Show managed VarAC paths")
        radio_editor_layout.addWidget(self.radio_native_paths_toggle, 2, 0, 1, 3)
        self.radio_native_paths_label = QLabel("Select a configured radio.")
        self.radio_native_paths_label.setWordWrap(True)
        self.radio_native_paths_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.radio_native_paths_label.setAccessibleName("Selected radio native VarAC path summary")
        self.radio_native_paths_label.setVisible(False)
        self.radio_native_paths_toggle.toggled.connect(self.radio_native_paths_label.setVisible)
        radio_editor_layout.addWidget(self.radio_native_paths_label, 3, 0, 1, 3)
        self.radio_service_save_btn = QPushButton("Save Radio Service")
        self.radio_service_save_btn.clicked.connect(self._save_selected_radio_service)
        self.radio_initialize_btn = QPushButton("Set up BBS files…")
        self.radio_initialize_btn.setToolTip(
            "Choose the existing VarAC live BBS folder, then choose whether to reuse its current files."
        )
        self.radio_initialize_btn.setAccessibleName("Set up station BBS files")
        self.radio_initialize_btn.clicked.connect(self._initialize_selected_radio_bbs)
        self.radio_settings_btn = QPushButton("VarAC settings…")
        self.radio_settings_btn.clicked.connect(self._open_varac_settings)
        radio_action_row = QHBoxLayout()
        radio_action_row.setContentsMargins(0, 0, 0, 0)
        radio_action_row.addWidget(self.radio_service_save_btn)
        radio_action_row.addWidget(self.radio_initialize_btn)
        radio_action_row.addWidget(self.radio_settings_btn)
        self._access_return_btn = QToolButton()
        self._access_return_btn.setText("Back to location")
        self._access_return_btn.clicked.connect(self._return_to_location_access)
        self._access_return_btn.setVisible(False)
        radio_action_row.addWidget(self._access_return_btn)
        radio_action_row.addStretch(1)
        radio_editor_layout.addLayout(radio_action_row, 4, 0, 1, 3)
        self.radio_service_status = QLabel("Select a configured VarAC radio to review its BBS service.")
        self.radio_service_status.setWordWrap(True)
        self.radio_service_status.setAccessibleName("Radio Service status")
        radio_editor_layout.addWidget(self.radio_service_status, 5, 0, 1, 3)
        from freqinout.gui.bbs_varac_sync_panel import BbsVaracSyncPanel
        self.varac_sync_panel = BbsVaracSyncPanel(
            self, db_path=bbs_library_db_path_from_settings(self.settings),
            radio_id=self._selected_radio_service_id, radio_dirty=self._radio_service_is_dirty,
        )
        self.varac_sync_panel.saved.connect(self.refresh_catalog)
        radio_editor_layout.addWidget(self.varac_sync_panel, 6, 0, 1, 3)
        radio_editor_layout.setColumnStretch(1, 1)
        radio_editor_layout.setRowStretch(7, 1)
        self.radio_editor_scroll = QScrollArea(self.radio_service_page)
        self.radio_editor_scroll.setWidgetResizable(True)
        self.radio_editor_scroll.setFrameShape(QFrame.NoFrame)
        self.radio_editor_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.radio_editor_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.radio_editor_scroll.setWidget(radio_editor)
        radio_layout.addWidget(self.radio_editor_scroll, 1)
        self._radio_profiles_by_id: dict[int, dict[str, object]] = {}
        self._radio_service_loading = False

        self.locations_page = QWidget(self.service_tabs)
        locations_layout = QVBoxLayout(self.locations_page)
        locations_layout.setContentsMargins(0, 0, 0, 0)
        self.publishing_page = QWidget(self.service_tabs)
        publishing_layout = QVBoxLayout(self.publishing_page)
        publishing_layout.setContentsMargins(0, 0, 0, 0)
        publishing_scope_row = QHBoxLayout()
        publishing_scope_row.setContentsMargins(8, 8, 8, 0)
        publishing_scope_row.addWidget(QLabel("Publish in"))
        self.publishing_chips_layout = self._add_chip_strip(publishing_scope_row, self.publishing_page, "Publishing location")
        self.manage_locations_btn = QPushButton("Manage Locations")
        self.manage_locations_btn.clicked.connect(
            lambda: self.service_tabs.setCurrentWidget(self.locations_page)
        )
        publishing_scope_row.addWidget(self.manage_locations_btn)
        self.review_files_btn = QPushButton("Review files…")
        self.review_files_btn.setToolTip("Read-only comparison of the BBS catalogue, location folders and serving copies")
        self.review_files_btn.clicked.connect(self._open_file_review)
        publishing_scope_row.addWidget(self.review_files_btn)
        publishing_layout.addLayout(publishing_scope_row)
        publishing_filter_row = QHBoxLayout()
        publishing_filter_row.setContentsMargins(8, 0, 8, 0)
        publishing_filter_row.addWidget(QLabel("Show"))
        self.artifact_filter_combo = QComboBox(self.publishing_page)
        self.artifact_filter_combo.setAccessibleName("Publishing file filter")
        self.artifact_filter_combo.addItem("In BBS", "in_bbs")
        self.artifact_filter_combo.addItem("Expired", "expired")
        self.artifact_filter_combo.addItem("Removed", "removed")
        self.artifact_filter_combo.addItem("All", "all")
        self.artifact_filter_combo.setCurrentIndex(self.artifact_filter_combo.findData(self._artifact_filter))
        self.artifact_filter_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.artifact_filter_combo.currentIndexChanged.connect(self._on_artifact_filter_changed)
        publishing_filter_row.addWidget(self.artifact_filter_combo)
        publishing_filter_row.addStretch(1)
        self.publication_status_label = QLabel("No pending changes.")
        self.publication_status_label.setAccessibleName("Publishing change status")
        publishing_filter_row.addWidget(self.publication_status_label)
        publishing_layout.addLayout(publishing_filter_row)
        from freqinout.gui.bbs_library_filters import BbsLibraryFilters
        self.library_filters = BbsLibraryFilters(self.publishing_page)
        self.library_filters.changed.connect(self._schedule_library_query)
        publishing_layout.addWidget(self.library_filters)
        self.publishing_scope_label = QLabel('Choose a location to review linked files.')
        self.publishing_scope_label.setWordWrap(True)
        publishing_layout.addWidget(self.publishing_scope_label)
        paging = QHBoxLayout()
        self.library_newer_btn = QPushButton('Newer files')
        self.library_newer_btn.clicked.connect(lambda: self._change_library_page(-1))
        self.library_older_btn = QPushButton('Older files')
        self.library_older_btn.clicked.connect(lambda: self._change_library_page(1))
        self.library_page_label = QLabel('')
        self.library_page_label.setWordWrap(True)
        paging.addWidget(self.library_newer_btn)
        paging.addWidget(self.library_older_btn)
        paging.addWidget(self.library_page_label, 1)
        publishing_layout.addLayout(paging)

        self.visitor_preview_page = QWidget(self.service_tabs)
        visitor_layout = QVBoxLayout(self.visitor_preview_page)
        visitor_layout.setContentsMargins(10, 10, 10, 10)
        visitor_layout.setSpacing(7)
        self.visitor_title = QLabel("Visitor Preview")
        visitor_layout.addWidget(self.visitor_title)
        visitor_copy = QLabel(
            "Saved-policy preview. Directory listing and permission to open are separate; live VarAC serving and access codes are not verified."
        )
        visitor_copy.setWordWrap(True)
        visitor_copy.setAccessibleName("Visitor Preview explanation")
        visitor_layout.addWidget(visitor_copy)
        visitor_row = QHBoxLayout()
        visitor_row.setContentsMargins(0, 0, 0, 0)
        visitor_row.addWidget(QLabel("Visitor callsign"))
        self.visitor_callsign_edit = QLineEdit()
        self.visitor_callsign_edit.setPlaceholderText("Optional visitor callsign")
        self.visitor_callsign_edit.setAccessibleName("Visitor preview callsign")
        self.visitor_callsign_edit.setMaximumWidth(240)
        self.visitor_callsign_edit.textChanged.connect(self._refresh_visitor_preview)
        visitor_row.addWidget(self.visitor_callsign_edit)
        visitor_row.addStretch(1)
        visitor_layout.addLayout(visitor_row)
        self.visitor_preview_status = QLabel("Loading visitor preview…")
        self.visitor_preview_status.setWordWrap(True)
        self.visitor_preview_status.setAccessibleName("Visitor Preview status")
        visitor_layout.addWidget(self.visitor_preview_status)
        self.visitor_admission_label = QLabel('Enter a visitor callsign to check entry permission.')
        self.visitor_admission_label.setWordWrap(True)
        visitor_layout.addWidget(self.visitor_admission_label)
        self.visitor_show_direct = QCheckBox('Show unlisted locations · Operator diagnostics')
        self.visitor_show_direct.toggled.connect(self._refresh_visitor_preview)
        visitor_layout.addWidget(self.visitor_show_direct)
        self.visitor_access_table = QTableWidget(0, 4)
        self.visitor_access_table.setHorizontalHeaderLabels(['Location','Directory listing','Permission to open','Contents'])
        self.visitor_access_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.visitor_access_table.verticalHeader().hide()
        self.visitor_access_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.visitor_access_table.setMaximumHeight(item_view_height_for_rows(self.visitor_access_table, visible_rows=5))
        visitor_layout.addWidget(self.visitor_access_table)
        visitor_chip_row = QHBoxLayout()
        visitor_chip_row.addWidget(QLabel("Location"))
        self.visitor_chips_layout = self._add_chip_strip(visitor_chip_row, self.visitor_preview_page, "Visitor preview location")
        visitor_layout.addLayout(visitor_chip_row)
        self.visitor_policy_label = QLabel("Select a visible location to review its access policy.")
        self.visitor_policy_label.setWordWrap(True)
        self.visitor_policy_label.setAccessibleName("Visitor selected location policy")
        visitor_layout.addWidget(self.visitor_policy_label)
        self.visitor_artifact_table = QTableWidget(0, 4, self.visitor_preview_page)
        self.visitor_artifact_table.setHorizontalHeaderLabels(["File", "Location", "Access", "Health"])
        self.visitor_artifact_table.setAccessibleName("Visitor visible BBS artifacts")
        self.visitor_artifact_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.visitor_artifact_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.visitor_artifact_table.verticalHeader().setVisible(False)
        visitor_header = self.visitor_artifact_table.horizontalHeader()
        visitor_header.setStretchLastSection(False)
        visitor_header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in (1, 2, 3):
            visitor_header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        visitor_layout.addWidget(self.visitor_artifact_table, 1)

        self.helpers_page = QWidget(self.service_tabs)
        helper_page_layout = QVBoxLayout(self.helpers_page)
        helper_page_layout.setContentsMargins(0, 0, 0, 0)
        self.helpers_scroll = QScrollArea(self.helpers_page)
        self.helpers_scroll.setWidgetResizable(True)
        self.helpers_scroll.setFrameShape(QFrame.NoFrame)
        self.helpers_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        helper_body = QWidget()
        helpers_layout = QVBoxLayout(helper_body)
        helper_page_layout.addWidget(self.helpers_scroll)
        self.helpers_scroll.setWidget(helper_body)
        helpers_layout.setContentsMargins(10, 10, 10, 10)
        helpers_layout.setSpacing(7)
        self._helper_displays: dict[str, _ArtifactDisplay] = {}
        self._helper_selected_id = ""
        self._helper_snapshot_at_limit = False
        self.current_helpers_title = QLabel('Current visitor instructions')
        helpers_layout.addWidget(self.current_helpers_title)
        current_row = QHBoxLayout()
        current_row.addWidget(QLabel('Radio view'))
        self.current_helpers_radio = QComboBox()
        self.current_helpers_radio.setAccessibleName('Visitor instructions radio')
        self.current_helpers_radio.currentIndexChanged.connect(self._render_current_helpers)
        current_row.addWidget(self.current_helpers_radio, 1)
        self.current_helpers_check = QPushButton('Check helper status')
        self.current_helpers_check.clicked.connect(self.refresh_catalog)
        current_row.addWidget(self.current_helpers_check)
        self.current_helpers_scope_btn = QPushButton('Review serving scope…')
        self.current_helpers_scope_btn.clicked.connect(lambda: self.service_tabs.setCurrentWidget(self.radio_service_page))
        current_row.addWidget(self.current_helpers_scope_btn)
        helpers_layout.addLayout(current_row)
        self.current_helpers_status = QLabel('Reading current serving evidence…')
        self.current_helpers_status.setWordWrap(True)
        self.current_helpers_status.setTextFormat(Qt.PlainText)
        helpers_layout.addWidget(self.current_helpers_status)
        self.current_helpers_table = QTableWidget(0, 2)
        self.current_helpers_table.setHorizontalHeaderLabels(['Instruction', 'Observed status'])
        self.current_helpers_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.current_helpers_table.verticalHeader().hide()
        self.current_helpers_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.current_helpers_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.current_helpers_table.setMaximumHeight(item_view_height_for_rows(self.current_helpers_table, visible_rows=5))
        helpers_layout.addWidget(self.current_helpers_table)
        recovery_copy = QLabel('Current instructions follow saved locations and policies. The background service checks for missing instructions and refreshes after a matching QSO ends. Native VarAC access is verified separately.')
        recovery_copy.setWordWrap(True)
        helpers_layout.addWidget(recovery_copy)
        self._current_helpers = ()
        self.helpers_title = QLabel("Stored helper history")
        helpers_layout.addWidget(self.helpers_title)
        helpers_copy = QLabel(
            "These are stored catalog copies. Current visitor instructions are generated separately."
        )
        helpers_copy.setWordWrap(True)
        helpers_copy.setAccessibleName("Visitor Helpers explanation")
        helpers_layout.addWidget(helpers_copy)
        helper_filter_row = QHBoxLayout()
        self.helpers_status = QLabel("Loading helper copies…")
        self.helpers_status.setWordWrap(True)
        self.helpers_status.setAccessibleName("Visitor Helpers status")
        helper_filter_row.addWidget(self.helpers_status, 1)
        self.helpers_show_inactive = QCheckBox("Show inactive copies (0)")
        self.helpers_show_inactive.setAccessibleName("Show inactive visitor helper copies")
        self.helpers_show_inactive.toggled.connect(self._render_helpers)
        helper_filter_row.addWidget(self.helpers_show_inactive)
        helpers_layout.addLayout(helper_filter_row)
        self.helper_empty_hint = QLabel("No active copies in this snapshot. Use Show inactive copies to review inactive copies.")
        self.helper_empty_hint.setWordWrap(True)
        self.helper_empty_hint.hide()
        helpers_layout.addWidget(self.helper_empty_hint)
        self.helpers_table = QTableWidget(0, 5, self.helpers_page)
        self.helpers_table.setHorizontalHeaderLabels(
            ["Helper", "Purpose", "Locations", "Age", "Publication status"]
        )
        self.helpers_table.setAccessibleName("Visitor helper copies")
        self.helpers_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.helpers_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.helpers_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.helpers_table.verticalHeader().setVisible(False)
        helper_header = self.helpers_table.horizontalHeader()
        helper_header.setStretchLastSection(False)
        helper_header.setSectionResizeMode(0, QHeaderView.Stretch)
        helper_fm = self.helpers_table.fontMetrics()
        for column, sample in enumerate(("Visitor navigation", "2 locations", "000d", "Inactive · expired"), start=1):
            helper_header.setSectionResizeMode(column, QHeaderView.Interactive)
            helper_header.resizeSection(column, helper_fm.horizontalAdvance(sample) + helper_fm.height())
        self.helpers_table.itemSelectionChanged.connect(self._helper_selection_changed)
        self.helpers_table.setMaximumHeight(item_view_height_for_rows(self.helpers_table, visible_rows=7))
        helpers_layout.addWidget(self.helpers_table, 1)
        self.helper_selected_label = QLabel("No copy selected")
        self.helper_selected_label.setWordWrap(True)
        self.helper_selected_label.setTextFormat(Qt.PlainText)
        helpers_layout.addWidget(self.helper_selected_label)
        self.helper_source_label = QLabel("Source: —")
        self.helper_source_label.setWordWrap(True)
        self.helper_source_label.setTextFormat(Qt.PlainText)
        self.helper_source_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        helpers_layout.addWidget(self.helper_source_label)
        self.helper_memberships_label = QLabel("Membership: —")
        self.helper_memberships_label.setWordWrap(True)
        self.helper_memberships_label.setTextFormat(Qt.PlainText)
        self.helper_memberships_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.helper_memberships_scroll = helper_memberships_scroll = QScrollArea(self.helpers_page)
        helper_memberships_scroll.setFrameShape(QFrame.NoFrame)
        helper_memberships_scroll.setWidgetResizable(True)
        helper_memberships_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        helper_memberships_scroll.setWidget(self.helper_memberships_label)
        helper_memberships_scroll.setFixedHeight(self.fontMetrics().lineSpacing() * 3)
        helper_memberships_scroll.setAccessibleName("Selected helper loaded memberships")
        helpers_layout.addWidget(helper_memberships_scroll)
        self.helper_action_status = QLabel("")
        self.helper_action_status.setWordWrap(True)
        self.helper_action_status.setTextFormat(Qt.PlainText)
        self.helper_action_status.setAccessibleName("Visitor helper publication result")
        helpers_layout.addWidget(self.helper_action_status)
        helper_action_row = QHBoxLayout()
        self.helper_action_reason = QLabel("Select an active copy to remove it from BBS.")
        self.helper_action_reason.setWordWrap(True)
        helper_action_row.addWidget(self.helper_action_reason, 1)
        self.helper_remove_btn = QPushButton("Unlink from all BBS locations")
        self.helper_remove_btn.setEnabled(False)
        self.helper_remove_btn.clicked.connect(lambda: self._remove_selected_helper_from_bbs())
        helper_action_row.addWidget(self.helper_remove_btn)
        self.helper_review_btn = QPushButton('Review stored helper…')
        self.helper_review_btn.setEnabled(False)
        self.helper_review_btn.clicked.connect(self._review_selected_helper)
        helper_action_row.addWidget(self.helper_review_btn)
        helpers_layout.addLayout(helper_action_row)

        self.automation_page = QWidget(self.service_tabs)
        automation_layout = QVBoxLayout(self.automation_page)
        automation_layout.setContentsMargins(0, 0, 0, 0)
        self.automation_scroll = QScrollArea(self.automation_page)
        self.automation_scroll.setWidgetResizable(True)
        self.automation_scroll.setFrameShape(QFrame.NoFrame)
        self.automation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        automation_layout.addWidget(self.automation_scroll, 1)
        automation_body = QWidget(self.automation_scroll)
        automation_body_layout = QVBoxLayout(automation_body)
        automation_body_layout.setContentsMargins(10, 10, 10, 10)
        automation_body_layout.setSpacing(8)
        self.automation_title = QLabel("BBS Automation Rules")
        automation_body_layout.addWidget(self.automation_title)
        automation_copy = QLabel(
            "Link matching received VarAC, FLMsg, or FLAmp originals to selected BBS locations. Originals stay in place; serving copies are prepared for VarAC. "
            "Changed rules also evaluate existing received files in background batches. "
            "A rule runs only when it is enabled, has a destination, and includes a sender or text match."
        )
        automation_copy.setWordWrap(True)
        automation_copy.setAccessibleName("BBS automation explanation")
        automation_body_layout.addWidget(automation_copy)
        self.automation_status_label = QLabel("Loading BBS automation rules…")
        self.automation_status_label.setWordWrap(True)
        self.automation_status_label.setAccessibleName("BBS automation status")
        automation_body_layout.addWidget(self.automation_status_label)
        self.automation_observation_label = QLabel("Loading placement status…")
        self.automation_observation_label.setTextFormat(Qt.PlainText)
        self.automation_observation_label.setWordWrap(True)
        self.automation_observation_label.setAccessibleName("BBS automatic placement status")
        automation_body_layout.addWidget(self.automation_observation_label)
        self.automation_retry_btn = QPushButton("Recheck received files")
        self.automation_retry_btn.clicked.connect(self._retry_automation_copies)
        automation_body_layout.addWidget(self.automation_retry_btn, 0, Qt.AlignLeft)

        automation_editor = QGroupBox("Rule editor", automation_body)
        editor_grid = QGridLayout(automation_editor)
        editor_grid.setContentsMargins(8, 8, 8, 8)
        editor_grid.setHorizontalSpacing(8)
        editor_grid.setVerticalSpacing(6)
        self.automation_enabled_chk = QCheckBox("Use this rule")
        editor_grid.addWidget(self.automation_enabled_chk, 0, 0)
        self.automation_name_edit = QLineEdit()
        self.automation_name_edit.setPlaceholderText("Rule name")
        self.automation_name_edit.setAccessibleName("BBS automation rule name")
        editor_grid.addWidget(self.automation_name_edit, 0, 1, 1, 3)
        editor_grid.addWidget(QLabel("Sources"), 1, 0)
        source_row = QHBoxLayout()
        self.automation_source_varac_chk = QCheckBox("VarAC incoming")
        self.automation_source_flmsg_chk = QCheckBox("FLMsg")
        self.automation_source_flamp_chk = QCheckBox("FLAmp")
        for checkbox in (
            self.automation_source_varac_chk,
            self.automation_source_flmsg_chk,
            self.automation_source_flamp_chk,
        ):
            source_row.addWidget(checkbox)
        source_row.addStretch(1)
        editor_grid.addLayout(source_row, 1, 1, 1, 3)
        editor_grid.addWidget(QLabel("From"), 2, 0)
        self.automation_from_calls_edit = QLineEdit()
        self.automation_from_calls_edit.setPlaceholderText("Optional callsigns, comma-separated")
        self.automation_from_calls_edit.setAccessibleName("BBS automation sender callsigns")
        editor_grid.addWidget(self.automation_from_calls_edit, 2, 1, 1, 3)
        editor_grid.addWidget(QLabel("Text contains"), 3, 0)
        self.automation_subject_contains_edit = QLineEdit()
        self.automation_subject_contains_edit.setPlaceholderText("Optional filename, subject, or message terms")
        self.automation_subject_contains_edit.setAccessibleName("BBS automation text terms")
        editor_grid.addWidget(self.automation_subject_contains_edit, 3, 1, 1, 3)
        editor_grid.addWidget(QLabel("Link to locations"), 4, 0, Qt.AlignTop)
        self.automation_targets_list = QListWidget(automation_editor)
        self.automation_targets_list.setAccessibleName("BBS automation destination locations")
        self.automation_targets_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.automation_targets_list.setMaximumHeight(
            max(90, self.fontMetrics().lineSpacing() * 5 + 12)
        )
        editor_grid.addWidget(self.automation_targets_list, 4, 1, 1, 2)
        self.automation_copy_mode_combo = QComboBox()
        self.automation_copy_mode_combo.addItem("Link each new arrival", "copy")
        self.automation_copy_mode_combo.addItem("One active report per filename", "copy_once")
        self.automation_copy_mode_combo.setToolTip("Each new arrival permits independent originals. Filename mode permits one active original per case-insensitive filename in each location; changed content is rechecked. Removed originals stay removed.")
        self.automation_copy_mode_combo.setAccessibleName("BBS automation link behavior")
        editor_grid.addWidget(self.automation_copy_mode_combo, 4, 3, Qt.AlignTop)
        editor_grid.setColumnStretch(1, 1)
        editor_grid.setColumnStretch(2, 1)
        self.automation_repairs = QWidget()
        self.automation_repairs_layout = QVBoxLayout(self.automation_repairs)
        self.automation_repairs_layout.setContentsMargins(0, 0, 0, 0)
        editor_grid.addWidget(self.automation_repairs, 5, 0, 1, 4)
        automation_body_layout.addWidget(automation_editor)

        edit_actions = QHBoxLayout()
        self.automation_draft_selector = QComboBox()
        self.automation_draft_selector.setAccessibleName('Resume automation draft')
        self.automation_draft_selector.currentIndexChanged.connect(self._resume_rule_draft)
        edit_actions.addWidget(self.automation_draft_selector)
        self.automation_new_btn = QPushButton("New Rule")
        self.automation_new_btn.clicked.connect(self._new_automation_rule)
        edit_actions.addWidget(self.automation_new_btn)
        self.automation_add_update_btn = QPushButton("Review and save rule…")
        self.automation_add_update_btn.clicked.connect(self._save_automation_rules)
        edit_actions.addWidget(self.automation_add_update_btn)
        self.automation_stage_btn = QPushButton("Stage for batch")
        self.automation_stage_btn.clicked.connect(self._add_or_update_automation_rule)
        edit_actions.addWidget(self.automation_stage_btn)
        self.automation_delete_btn = QPushButton("Delete Rule")
        self.automation_delete_btn.clicked.connect(self._delete_automation_rule)
        edit_actions.addWidget(self.automation_delete_btn)
        edit_actions.addStretch(1)
        automation_body_layout.addLayout(edit_actions)

        self.automation_rules_table = QTableWidget(0, 6, automation_body)
        self.automation_rules_table.setHorizontalHeaderLabels(
            ["Saved / staged", "Rule", "Sources", "Match", "Link to locations", "Behavior"]
        )
        self.automation_rules_table.setAccessibleName("BBS automation rules")
        self.automation_rules_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.automation_rules_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.automation_rules_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.automation_rules_table.verticalHeader().setVisible(False)
        automation_header = self.automation_rules_table.horizontalHeader()
        automation_header.setStretchLastSection(False)
        automation_header.setSectionResizeMode(1, QHeaderView.Stretch)
        for column in (0, 2, 3, 4, 5):
            automation_header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.automation_rules_table.setMinimumHeight(
            max(120, self.fontMetrics().lineSpacing() * 5 + 28)
        )
        self.automation_rules_table.itemSelectionChanged.connect(self._load_selected_automation_rule)
        automation_body_layout.addWidget(self.automation_rules_table, 1)
        automation_save_row = QHBoxLayout()
        self.automation_save_btn = QPushButton("Review staged rules…")
        self.automation_save_btn.clicked.connect(self._save_staged_automation_rules)
        automation_save_row.addWidget(self.automation_save_btn)
        self.automation_revert_btn = QPushButton("Revert")
        self.automation_revert_btn.clicked.connect(self._revert_automation_rules)
        automation_save_row.addWidget(self.automation_revert_btn)
        self.automation_discard_btn = QPushButton("Discard current draft")
        self.automation_discard_btn.clicked.connect(self._discard_current_rule_draft)
        automation_save_row.addWidget(self.automation_discard_btn)
        automation_save_row.addStretch(1)
        automation_body_layout.addLayout(automation_save_row)
        self.automation_review_panel = QGroupBox('Review rule changes')
        review_layout = QVBoxLayout(self.automation_review_panel)
        self.automation_review_text = QLabel()
        self.automation_review_text.setWordWrap(True)
        self.automation_review_text.setTextFormat(Qt.PlainText)
        review_layout.addWidget(self.automation_review_text)
        review_actions = QHBoxLayout()
        self.automation_confirm_btn = QPushButton('Save reviewed rule')
        self.automation_confirm_btn.clicked.connect(self._confirm_rule_review)
        self.automation_review_back = QPushButton('Back to editing')
        self.automation_review_back.clicked.connect(self._cancel_rule_review)
        review_actions.addWidget(self.automation_confirm_btn)
        review_actions.addWidget(self.automation_review_back)
        review_actions.addStretch(1)
        review_layout.addLayout(review_actions)
        self.automation_review_panel.hide()
        self._rule_review_request = None
        self._rule_commit_pending = False
        self.automation_compare_btn = QPushButton('Compare saved rule…')
        self.automation_compare_btn.hide()
        self.automation_compare_btn.clicked.connect(self._compare_saved_rule)
        edit_actions.addWidget(self.automation_compare_btn)
        automation_body_layout.addWidget(self.automation_review_panel)
        # Keep the selected rule's editor dominant. Batch operations retain a
        # separate owner, rather than competing with the single-rule Save.
        for widget in (automation_editor, self.automation_rules_table, self.automation_retry_btn, self.automation_review_panel):
            automation_body_layout.removeWidget(widget)
        automation_body_layout.removeItem(edit_actions)
        automation_body_layout.removeItem(automation_save_row)
        for widget in (self.automation_new_btn, self.automation_draft_selector, self.automation_stage_btn):
            edit_actions.removeWidget(widget)
        for widget in (self.automation_save_btn, self.automation_revert_btn, self.automation_discard_btn):
            automation_save_row.removeWidget(widget)
        edit_actions.removeWidget(self.automation_delete_btn)
        edit_actions.insertWidget(1, self.automation_discard_btn)
        edit_actions.addWidget(self.automation_delete_btn)
        workspace = QWidget()
        self.automation_workspace_layout = QBoxLayout(QBoxLayout.LeftToRight, workspace)
        self.automation_workspace_layout.setContentsMargins(0, 0, 0, 0)
        rule_list = QWidget()
        rule_list_layout = QVBoxLayout(rule_list)
        rule_list_layout.setContentsMargins(0, 0, 0, 0)
        list_top = QHBoxLayout()
        list_top.addWidget(QLabel('Rules'), 1)
        list_top.addWidget(self.automation_new_btn)
        rule_list_layout.addLayout(list_top)
        rule_list_layout.addWidget(self.automation_draft_selector)
        rule_list_layout.addWidget(self.automation_rules_table, 1)
        self.automation_details_chk = QCheckBox('Show rule details')
        for column in (2, 3, 4, 5):
            self.automation_rules_table.setColumnHidden(column, True)
        self.automation_details_chk.toggled.connect(lambda checked: [self.automation_rules_table.setColumnHidden(column, not checked) for column in (2,3,4,5)])
        rule_list_layout.addWidget(self.automation_details_chk)
        rule_list_layout.addWidget(self.automation_retry_btn)
        self.automation_batch_toggle = QToolButton()
        self.automation_batch_toggle.setText('Staged rule collection ▸')
        self.automation_batch_toggle.setCheckable(True)
        batch = QWidget()
        batch_layout = QVBoxLayout(batch)
        batch_layout.setContentsMargins(0, 0, 0, 0)
        for button in (self.automation_stage_btn, self.automation_save_btn, self.automation_revert_btn):
            batch_layout.addWidget(button)
        batch.hide()
        self.automation_batch_toggle.toggled.connect(batch.setVisible)
        rule_list_layout.addWidget(self.automation_batch_toggle)
        rule_list_layout.addWidget(batch)
        rule_editor = QWidget()
        rule_editor_layout = QVBoxLayout(rule_editor)
        rule_editor_layout.setContentsMargins(0, 0, 0, 0)
        rule_editor_layout.addWidget(automation_editor)
        rule_editor_layout.addLayout(edit_actions)
        rule_editor_layout.addWidget(self.automation_review_panel)
        rule_editor_layout.addStretch(1)
        self.automation_workspace_layout.addWidget(rule_list, 2)
        self.automation_workspace_layout.addWidget(rule_editor, 4)
        automation_body_layout.addWidget(workspace, 1)
        self.automation_scroll.setWidget(automation_body)
        self._clear_automation_editor()

        self.splitter = QSplitter(Qt.Horizontal, self.locations_page)
        self.splitter.setObjectName("stationBbsCatalogSplitter")
        self.splitter.setChildrenCollapsible(False)
        style_splitter_handles(self.splitter, resolve_theme(self.settings), width=12)
        locations_layout.addWidget(self.splitter, 1)

        tree_panel = QWidget(self.splitter)
        self.location_tree_panel = tree_panel
        tree_layout = QVBoxLayout(tree_panel)
        tree_layout.setContentsMargins(0, 0, 0, 0)
        tree_layout.setSpacing(5)
        tree_layout.setAlignment(Qt.AlignTop)
        tree_title_row = QHBoxLayout()
        tree_title = QLabel("Locations")
        self.location_tree_title = tree_title
        tree_title.setStyleSheet(label_style("text", resolve_theme(self.settings), weight=700))
        tree_title_row.addWidget(tree_title)
        tree_title_row.addStretch(1)
        self.location_add_btn = QPushButton("Add location…")
        self.location_add_btn.setToolTip("Choose a name, folder and access for a new BBS location. Nothing is created until Save.")
        self.location_add_btn.setAccessibleName("Add Managed BBS location")
        self.location_add_btn.clicked.connect(self._begin_new_location)
        tree_title_row.addWidget(self.location_add_btn)
        self.location_edit_btn = QToolButton(tree_panel)
        self.location_edit_btn.setText("Edit")
        self.location_edit_btn.setCheckable(True)
        self.location_edit_btn.setToolTip("Show or hide the selected location editor.")
        self.location_edit_btn.setAccessibleName("Show location editor")
        self.location_edit_btn.toggled.connect(self._set_location_editor_visible)
        tree_layout.addLayout(tree_title_row)
        self.location_resume_combo = QComboBox()
        self.location_resume_combo.setAccessibleName("Recent and unfinished location saves")
        self.location_resume_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.location_resume_combo.setMinimumContentsLength(18)
        self.location_resume_btn = QPushButton("Review / resume location save…")
        self.location_resume_btn.clicked.connect(self._resume_location_operation)
        tree_layout.addWidget(self.location_resume_combo)
        tree_layout.addWidget(self.location_resume_btn)
        self.location_more_btn = QPushButton("Older saves")
        self.location_more_btn.clicked.connect(self._more_location_operations)
        self.location_more_btn.setToolTip("Review the next page of location saves. Unfinished saves are listed first.")
        tree_layout.addWidget(self.location_more_btn)
        self.location_more_btn.hide()
        self.location_resume_combo.hide()
        self.location_resume_btn.hide()
        self.location_compact_selector = QComboBox(tree_panel)
        self.location_compact_selector.setAccessibleName("Managed BBS location selector")
        self.location_compact_selector.setToolTip("Choose a location to review its policy.")
        self.location_compact_selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.location_compact_selector.setMinimumContentsLength(24)
        self.location_compact_selector.currentIndexChanged.connect(self._on_location_compact_selector_changed)
        self.location_compact_selector.setVisible(False)
        tree_layout.addWidget(self.location_compact_selector)
        self.location_tree = QTreeWidget(tree_panel)
        self.location_tree.setObjectName("stationBbsLocationTree")
        self.location_tree.setHeaderHidden(True)
        self.location_tree.setAccessibleName("Managed BBS locations")
        self.location_tree.setToolTip("Select a location to review and change its artifact memberships.")
        self.location_tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.location_tree.setTextElideMode(Qt.ElideRight)
        self.location_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.location_tree.itemSelectionChanged.connect(self._on_location_selection_changed)
        tree_layout.addWidget(self.location_tree, 1)

        self.location_editor = QFrame(tree_panel)
        self.location_editor.setObjectName("stationBbsLocationEditor")
        self.location_editor.setVisible(False)
        editor_layout = QVBoxLayout(self.location_editor)
        editor_layout.setContentsMargins(8, 8, 8, 8)
        editor_layout.setSpacing(5)
        editor_layout.setAlignment(Qt.AlignTop)
        editor_title = QLabel("Location editor")
        self.location_editor_title = editor_title
        editor_title.setStyleSheet(label_style("text", resolve_theme(self.settings), weight=700))
        editor_layout.addWidget(editor_title)
        editor_grid = QGridLayout()
        editor_grid.setContentsMargins(0, 0, 0, 0)
        editor_grid.setHorizontalSpacing(6)
        editor_grid.setVerticalSpacing(4)
        editor_grid.addWidget(QLabel("Name"), 0, 0)
        self.location_name_edit = QLineEdit()
        self.location_name_edit.setAccessibleName("Location name")
        self.location_name_edit.setPlaceholderText("Example: Logistics")
        editor_grid.addWidget(self.location_name_edit, 0, 1)
        editor_grid.addWidget(QLabel("Folder"), 1, 0, Qt.AlignTop)
        folder_panel = QWidget()
        folder_layout = QVBoxLayout(folder_panel)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        self.location_folder_mode = QComboBox()
        self.location_folder_mode.addItem("Create folder", "create")
        self.location_folder_mode.addItem("Use existing folder", "existing")
        self.location_folder_mode.setAccessibleName("New location folder choice")
        folder_layout.addWidget(self.location_folder_mode)
        self.location_create_panel = QWidget()
        create_layout = QVBoxLayout(self.location_create_panel)
        create_layout.setContentsMargins(0, 0, 0, 0)
        create_layout.addWidget(QLabel("Parent folder on disk"))
        parent_row = QHBoxLayout()
        self.location_folder_parent_edit = QLineEdit()
        self.location_folder_parent_edit.setAccessibleName("Parent folder on disk")
        self.location_folder_parent_edit.setPlaceholderText("Choose an existing parent folder")
        self.location_folder_parent_browse = QPushButton("Browse…")
        self.location_folder_parent_browse.clicked.connect(self._browse_location_parent)
        parent_row.addWidget(self.location_folder_parent_edit, 1)
        parent_row.addWidget(self.location_folder_parent_browse)
        create_layout.addLayout(parent_row)
        create_layout.addWidget(QLabel("New folder name"))
        self.location_folder_child_edit = QLineEdit()
        self.location_folder_child_edit.setAccessibleName("New folder name")
        self.location_folder_child_edit.textEdited.connect(self._location_child_edited)
        create_layout.addWidget(self.location_folder_child_edit)
        folder_layout.addWidget(self.location_create_panel)
        self.location_path_label = QLabel("Folder to create on Save")
        folder_layout.addWidget(self.location_path_label)
        source_row = QHBoxLayout()
        self.location_source_edit = QLineEdit()
        self.location_source_edit.setAccessibleName("Location source folder")
        self.location_source_edit.setPlaceholderText("Select a folder")
        self.location_source_browse = QPushButton("Browse…")
        self.location_source_browse.clicked.connect(self._browse_location_source)
        source_row.addWidget(self.location_source_edit, 1)
        source_row.addWidget(self.location_source_browse)
        folder_layout.addLayout(source_row)
        self.location_folder_hint = QLabel("Only Save location creates the folder. Browsing and Cancel do not change it.")
        self.location_folder_hint.setWordWrap(True)
        folder_layout.addWidget(self.location_folder_hint)
        editor_grid.addWidget(folder_panel, 1, 1)
        editor_grid.addWidget(QLabel("Parent location"), 2, 0)
        self.location_parent_combo = QComboBox()
        self.location_parent_combo.setAccessibleName("Optional parent location in BBS")
        self.location_parent_combo.setToolTip("Optional grouping inside BBS; this does not choose a folder on disk.")
        editor_grid.addWidget(self.location_parent_combo, 2, 1)
        editor_grid.addWidget(QLabel("Access"), 3, 0)
        self.location_policy_combo = QComboBox()
        self.location_policy_combo.setAccessibleName("Named BBS access policy")
        self.location_policy_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.location_policy_combo.setMinimumContentsLength(18)
        self.location_policy_combo.addItem("Location-specific access (existing)", "")
        self.location_policy_combo.currentIndexChanged.connect(self._location_named_policy_changed)
        self.location_policy_combo.activated.connect(self._location_named_policy_changed)
        self.location_policy_combo.hide()  # Retained single-selection API; UI uses explicit multi-selection.
        self.location_policy_choices = IdentityCollection('Selected policies', preview_limit=6, empty_text='Location-specific access')
        self.location_policy_choose = QToolButton()
        self.location_policy_choose.setText('Assign policies…')
        self.location_policy_choose.clicked.connect(self._choose_location_policies)
        self.location_policy_code = ThemedCheckBox("Require this location’s access code")
        self.location_policy_code.toggled.connect(self._location_named_policy_changed)
        self.location_policy_manage = QToolButton()
        self.location_policy_manage.setText("Manage policies…")
        self.location_policy_manage.clicked.connect(self._manage_named_policies)
        policy_layout = QVBoxLayout()
        policy_layout.addWidget(self.location_policy_choices)
        policy_layout.addWidget(self.location_policy_choose, 0, Qt.AlignLeft)
        self.location_policy_picker = QWidget()
        self.location_policy_picker_layout = QVBoxLayout(self.location_policy_picker)
        self.location_policy_picker.hide()
        policy_layout.addWidget(self.location_policy_picker)
        policy_layout.addWidget(self.location_policy_code)
        policy_layout.addWidget(self.location_policy_manage, 0, Qt.AlignLeft)
        editor_layout.addLayout(policy_layout)
        self.location_access_combo = QComboBox()
        self.location_access_combo.setAccessibleName("Location access rule")
        self.location_access_combo.addItem("Public", "Public")
        self.location_access_combo.addItem("Allowed callsigns", "Allowed callsigns only")
        self.location_access_combo.addItem("Access code", "Access code required")
        self.location_access_combo.addItem("Allowed callsigns + code", "Allowed callsigns + access code")
        self.location_access_combo.currentIndexChanged.connect(self._update_location_access_state)
        editor_grid.addWidget(self.location_access_combo, 3, 1)
        self.location_callsigns_label = QLabel("Allowed callsigns")
        editor_grid.addWidget(self.location_callsigns_label, 4, 0)
        settings_db_path = getattr(self.settings, "db_path", None)
        self.location_access_editor = BbsAccessLookupEditor(
            self,
            operator_db_path=Path(settings_db_path).with_name("freqinout_nets.db") if settings_db_path else None,
        )
        self.location_access_editor.pending_changed.connect(lambda _pending: self._update_location_edit_controls())
        self.location_callsigns_edit = self.location_access_editor.manual_edit
        self.location_callsigns_edit.setAccessibleName("Location allowed callsigns")
        self.location_callsigns_edit.setPlaceholderText("Callsign; add more with commas")
        location_access_layout = QVBoxLayout()
        self.location_inherit_access = ThemedCheckBox("Use BBS access list")
        self.location_inherit_access.setToolTip("Keep this location's saved list, but use the station list for access checks.")
        self.location_inherit_access.toggled.connect(self._mark_location_dirty)
        self.location_inherit_access.toggled.connect(self._update_location_access_state)
        location_access_layout.addWidget(self.location_inherit_access)
        location_access_layout.addWidget(self.location_access_editor)
        editor_grid.addLayout(location_access_layout, 4, 1)
        self.location_code_label = QLabel("Access code")
        editor_grid.addWidget(self.location_code_label, 5, 0)
        code_row = QHBoxLayout()
        code_row.setContentsMargins(0, 0, 0, 0)
        self.location_code_edit = QLineEdit()
        self.location_code_edit.setEchoMode(QLineEdit.Password)
        self.location_code_edit.setAccessibleName("New location access code")
        self.location_code_edit.setPlaceholderText("Leave blank to keep the saved code")
        code_row.addWidget(self.location_code_edit, 1)
        self.location_code_confirm_edit = QLineEdit()
        self.location_code_confirm_edit.setEchoMode(QLineEdit.Password)
        self.location_code_confirm_edit.setAccessibleName("Confirm new location access code")
        self.location_code_confirm_edit.setPlaceholderText("Confirm new code")
        code_row.addWidget(self.location_code_confirm_edit, 1)
        editor_grid.addLayout(code_row, 5, 1)
        editor_grid.addWidget(QLabel("Retention"), 6, 0)
        retention_row = QHBoxLayout()
        retention_row.setContentsMargins(0, 0, 0, 0)
        self.location_retention_combo = QComboBox()
        self.location_retention_combo.setAccessibleName("Location retention mode")
        self.location_retention_combo.addItem("Station default", "global_default")
        self.location_retention_combo.addItem("Keep until removed", "manual")
        self.location_retention_combo.addItem("Expire after days", "expire_after_days")
        self.location_retention_combo.currentIndexChanged.connect(self._update_location_retention_days_state)
        retention_row.addWidget(self.location_retention_combo, 1)
        self.location_retention_days_spin = QSpinBox()
        self.location_retention_days_spin.setRange(1, 3650)
        self.location_retention_days_spin.setValue(14)
        self.location_retention_days_spin.setSuffix(" days")
        self.location_retention_days_spin.setAccessibleName("Retention days")
        retention_row.addWidget(self.location_retention_days_spin)
        editor_grid.addLayout(retention_row, 6, 1)
        self.location_enabled_chk = QCheckBox("Enabled")
        self.location_enabled_chk.setAccessibleName("Location enabled")
        editor_grid.addWidget(self.location_enabled_chk, 7, 1)
        editor_layout.addLayout(editor_grid)
        self.location_duration_existing = QCheckBox('Also review changes to current publications')
        self.location_duration_existing.setToolTip('By default, a duration edit affects future publications and republications only. Originals and Keep overrides stay in place.')
        self.location_duration_existing.toggled.connect(self._mark_location_dirty)
        editor_layout.addWidget(self.location_duration_existing)
        self.location_duration_review = QGroupBox('Review expiration duration')
        duration_layout = QVBoxLayout(self.location_duration_review)
        self.location_duration_effects = QLabel()
        self.location_duration_effects.setWordWrap(True)
        self.location_duration_effects.setTextFormat(Qt.PlainText)
        duration_layout.addWidget(self.location_duration_effects)
        duration_actions = QHBoxLayout()
        self.location_duration_confirm = QPushButton('Save reviewed location')
        self.location_duration_confirm.clicked.connect(self._confirm_location_duration)
        duration_actions.addWidget(self.location_duration_confirm)
        duration_back = QPushButton('Back to editing')
        duration_back.clicked.connect(self._cancel_location_duration)
        duration_actions.addWidget(duration_back)
        duration_actions.addStretch(1)
        duration_layout.addLayout(duration_actions)
        editor_layout.addWidget(self.location_duration_review)
        self.location_duration_review.hide()
        self._duration_review_request = None
        editor_actions = QHBoxLayout()
        editor_actions.setContentsMargins(0, 0, 0, 0)
        self.location_save_btn = QPushButton("Save Location")
        self.location_save_btn.setToolTip("Save this location; a new folder is created only when Create folder is selected.")
        self.location_save_btn.clicked.connect(self._save_location)
        editor_actions.addWidget(self.location_save_btn)
        self.location_disable_btn = QPushButton("Disable")
        self.location_disable_btn.setToolTip("Safely disable this location without deleting its catalog history or source files.")
        self.location_disable_btn.clicked.connect(self._disable_location)
        editor_actions.addWidget(self.location_disable_btn)
        self.location_cancel_btn = QPushButton("Cancel")
        self.location_cancel_btn.setToolTip("Close the location editor without saving changes.")
        self.location_cancel_btn.setAccessibleName("Cancel location editing")
        self.location_cancel_btn.clicked.connect(self._cancel_location_edit)
        editor_actions.addWidget(self.location_cancel_btn)
        editor_actions.addStretch(1)
        editor_layout.addLayout(editor_actions)
        self.location_editor_status = QLabel("")
        self.location_editor_status.setWordWrap(True)
        self.location_editor_status.setAccessibleName("Location editor status")
        editor_layout.addWidget(self.location_editor_status)
        self.location_folder_mode.currentIndexChanged.connect(self._update_location_folder_preview)
        self.location_folder_parent_edit.textChanged.connect(self._update_location_folder_preview)
        self.location_folder_child_edit.textChanged.connect(self._update_location_folder_preview)
        self.location_name_edit.textChanged.connect(self._location_name_changed)
        for edit in (self.location_name_edit, self.location_source_edit, self.location_folder_parent_edit,
                     self.location_folder_child_edit, self.location_code_edit, self.location_code_confirm_edit,
                     self.location_callsigns_edit):
            edit.textChanged.connect(self._mark_location_dirty)
        for combo in (self.location_folder_mode, self.location_parent_combo,
                      self.location_access_combo, self.location_retention_combo):
            combo.currentIndexChanged.connect(self._mark_location_dirty)
        self.location_access_editor.changed.connect(self._mark_location_dirty)
        self.location_enabled_chk.toggled.connect(self._mark_location_dirty)
        self.location_retention_days_spin.valueChanged.connect(self._mark_location_dirty)
        self.splitter.addWidget(tree_panel)

        self.location_context_scroll = QScrollArea(self.splitter)
        self.location_context_scroll.setWidgetResizable(True)
        self.location_context_scroll.setFrameShape(QFrame.NoFrame)
        location_context_panel = QWidget(self.location_context_scroll)
        location_context_layout = QVBoxLayout(location_context_panel)
        location_context_layout.setContentsMargins(10, 10, 10, 10)
        location_context_layout.setSpacing(8)
        location_context_layout.setAlignment(Qt.AlignTop)
        self.location_context_title = QLabel("Select a location")
        self.location_context_title.setWordWrap(True)
        self.location_context_title.setTextFormat(Qt.PlainText)
        location_header = QHBoxLayout()
        location_header.addWidget(self.location_context_title, 1)
        self.location_edit_btn.setText('Edit location')
        location_header.addWidget(self.location_edit_btn)
        location_context_layout.addLayout(location_header)
        self._location_read_summary = QWidget()
        read_layout = QVBoxLayout(self._location_read_summary)
        read_layout.setContentsMargins(0, 0, 0, 0)
        read_layout.setAlignment(Qt.AlignTop)
        location_context_layout.addWidget(self._location_read_summary)
        self.location_policy_name = QLabel()
        self.location_policy_name.setWordWrap(True)
        self.location_policy_name.setTextFormat(Qt.PlainText)
        read_layout.addWidget(self.location_policy_name)
        self.location_assigned_policies = IdentityCollection('Assigned policies · Any may allow access', preview_limit=6)
        self.location_assigned_policies.hide()
        read_layout.addWidget(self.location_assigned_policies)
        self.location_permission_label = QLabel()
        self.location_permission_label.setWordWrap(True)
        self.location_permission_label.setTextFormat(Qt.PlainText)
        read_layout.addWidget(self.location_permission_label)
        self.location_members_label = QLabel()
        self.location_members_label.setWordWrap(True)
        self.location_members_label.setTextFormat(Qt.PlainText)
        self.location_members_label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        # Compatibility projection is retained for callers; identities have
        # separate, bounded review surfaces rather than a paragraph.
        self.location_members_label.hide()
        self.location_groups = GroupMembershipView(removable=False)
        self.location_callsigns = CallsignList('Permitted callsigns')
        self.location_groups.setToolTip('Policy source groups. BBS service access may further restrict their members.')
        read_layout.addWidget(self.location_groups)
        read_layout.addWidget(self.location_callsigns)
        self._access_summary_controller = AccessSummaryController(self._location_read_summary, self.location_groups, self.location_callsigns, self.location_access_editor._operator_db_path)
        self.location_notes_label = QLabel()
        self.location_notes_label.setWordWrap(True)
        self.location_notes_label.setTextFormat(Qt.PlainText)
        read_layout.addWidget(self.location_notes_label)
        policy_actions_host = QWidget()
        policy_actions = WrappingControlLayout(policy_actions_host, alignment=Qt.AlignLeft, constrain_width=True)
        self.location_named_manage_btn = QToolButton()
        self.location_named_manage_btn.setText("Manage policies…")
        self.location_named_manage_btn.setToolTip("Create or edit reusable Location Policies; review changes before saving.")
        self.location_named_manage_btn.clicked.connect(self._manage_named_policies)
        self.location_assign_policies_btn = QToolButton()
        self.location_assign_policies_btn.setText("Assign policies…")
        self.location_assign_policies_btn.setToolTip("Select reusable policies for this location, then Save location to apply.")
        self.location_assign_policies_btn.clicked.connect(self._choose_location_policies)
        policy_actions.addWidget(self.location_assign_policies_btn)
        policy_actions.addWidget(self.location_named_manage_btn)
        self.location_manage_access_btn = QToolButton()
        self.location_manage_access_btn.setText("BBS access…")
        self.location_manage_access_btn.setToolTip("Review who may use this BBS. Location Policies do not bypass BBS service access.")
        self.location_manage_access_btn.clicked.connect(self._manage_access_policy)
        policy_actions.addWidget(self.location_manage_access_btn)
        self.location_serving_radio_label = QLabel()
        self.location_serving_radio_label.setWordWrap(True)
        self.location_varac_settings_btn = QToolButton()
        self.location_varac_settings_btn.setText("VarAC settings…")
        self.location_varac_settings_btn.clicked.connect(self._open_varac_settings)
        policy_actions.addWidget(self.location_varac_settings_btn)
        read_layout.addWidget(policy_actions_host)
        read_layout.addWidget(self.location_serving_radio_label)
        self.location_details_toggle = QToolButton()
        self.location_details_toggle.setText("Location & policy details")
        self.location_details_toggle.setCheckable(True)
        self.location_details_toggle.setArrowType(Qt.RightArrow)
        self.location_details_toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        read_layout.addWidget(self.location_details_toggle, 0, Qt.AlignLeft)
        details = QWidget()
        detail_layout = QVBoxLayout(details)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.location_context_label = QLabel()
        self.location_context_label.setWordWrap(True)
        self.location_context_label.setTextFormat(Qt.PlainText)
        self.location_context_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        detail_layout.addWidget(self.location_context_label)
        self.location_access_summary = QLabel()
        self.location_access_summary.setWordWrap(True)
        self.location_access_summary.setTextFormat(Qt.PlainText)
        self.location_access_summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        detail_layout.addWidget(self.location_access_summary)
        details.hide()
        self.location_details_toggle.toggled.connect(details.setVisible)
        self.location_details_toggle.toggled.connect(lambda checked: self.location_details_toggle.setArrowType(Qt.DownArrow if checked else Qt.RightArrow))
        read_layout.addWidget(details)
        self._retained_location_draft = QLabel('Unsaved location changes are retained while you edit the shared policy.')
        self._retained_location_draft.setWordWrap(True)
        self._retained_location_draft.hide()
        location_context_layout.addWidget(self._retained_location_draft)
        self._inline_policy_host = QWidget()
        self._inline_policy_layout = QVBoxLayout(self._inline_policy_host)
        self._inline_policy_layout.setContentsMargins(0, 0, 0, 0)
        self._inline_policy_host.hide()
        location_context_layout.addWidget(self._inline_policy_host)
        location_context_layout.addWidget(self.location_editor, 0)
        location_context_layout.addStretch(1)
        self.location_context_scroll.setWidget(location_context_panel)
        self.splitter.addWidget(self.location_context_scroll)

        content_panel = QWidget(self.publishing_page)
        content_layout = QVBoxLayout(content_panel)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(6)
        artifact_title_row = QHBoxLayout()
        artifact_title_row.setContentsMargins(0, 0, 0, 0)
        self.artifact_heading = QLabel("Artifacts")
        self.artifact_heading.setStyleSheet(label_style("text", resolve_theme(self.settings), weight=700))
        artifact_title_row.addWidget(self.artifact_heading)
        artifact_title_row.addStretch(1)
        self.detail_toggle_btn = QToolButton(content_panel)
        self.detail_toggle_btn.setText("Details")
        self.detail_toggle_btn.setCheckable(True)
        self.detail_toggle_btn.setChecked(False)
        self.detail_toggle_btn.setToolTip("Show or hide details for the selected artifact.")
        self.detail_toggle_btn.setAccessibleName("Show artifact details")
        self.detail_toggle_btn.toggled.connect(self._update_detail_visibility)
        self.detail_toggle_btn.setVisible(False)
        artifact_title_row.addWidget(self.detail_toggle_btn)
        content_layout.addLayout(artifact_title_row)
        self.artifact_table = QTableWidget(0, 5, content_panel)
        self.artifact_table.setObjectName("stationBbsArtifactTable")
        self.artifact_table.setAccessibleName("Managed BBS artifacts")
        self.artifact_table.setToolTip("Published is a managed catalog membership, not a live-folder copy.")
        self.artifact_table.setHorizontalHeaderLabels(["Published", "File", "Age", "Expires", "Health"])
        self.artifact_table.verticalHeader().setVisible(False)
        self.artifact_table.setAlternatingRowColors(True)
        self.artifact_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.artifact_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.artifact_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.artifact_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.artifact_table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        header = self.artifact_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        for column in (0, 2, 3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.artifact_table.setColumnWidth(0, 84)
        self.artifact_table.setColumnWidth(1, 230)
        self.artifact_table.setColumnWidth(2, 64)
        self.artifact_table.setColumnWidth(3, 130)
        self.artifact_table.itemSelectionChanged.connect(self._refresh_detail_panel)
        self.artifact_table.itemChanged.connect(self._on_publication_item_changed)
        content_layout.addWidget(self.artifact_table, 1)

        self.publication_actions = QGridLayout()
        publication_actions = self.publication_actions
        publication_actions.setContentsMargins(0, 0, 0, 0)
        self.apply_changes_btn = QPushButton("Apply Changes")
        self.apply_changes_btn.setAccessibleName("Apply staged BBS membership changes")
        self.apply_changes_btn.clicked.connect(self._apply_publication_changes)
        publication_actions.addWidget(self.apply_changes_btn, 0, 0)
        self.revert_changes_btn = QPushButton("Revert")
        self.revert_changes_btn.setAccessibleName("Revert staged BBS membership changes")
        self.revert_changes_btn.clicked.connect(self._revert_publication_changes)
        publication_actions.addWidget(self.revert_changes_btn, 0, 1)
        publication_actions.setColumnStretch(2, 1)
        self.remove_from_bbs_btn = QPushButton("Remove from BBS")
        self.remove_from_bbs_btn.setToolTip("Remove the selected file from every BBS location. The catalog and source are preserved.")
        self.remove_from_bbs_btn.clicked.connect(self._remove_selected_from_bbs)
        publication_actions.addWidget(self.remove_from_bbs_btn, 0, 3)
        self.keep_in_bbs_btn = QPushButton("Keep in BBS")
        self.keep_in_bbs_btn.setToolTip("Keep the selected file in the selected BBS location.")
        self.keep_in_bbs_btn.clicked.connect(self._keep_selected_in_bbs)
        publication_actions.addWidget(self.keep_in_bbs_btn, 0, 4)
        self.republish_btn = QPushButton("Republish…")
        self.republish_btn.setToolTip("Request republication of the selected file in the selected BBS location.")
        self.republish_btn.clicked.connect(self._republish_selected_in_bbs)
        publication_actions.addWidget(self.republish_btn, 0, 5, alignment=Qt.AlignLeft)
        content_layout.addLayout(publication_actions)
        self.republish_review = QGroupBox('Review republication')
        republish_layout = QVBoxLayout(self.republish_review)
        self.republish_effects = QLabel()
        self.republish_effects.setWordWrap(True)
        self.republish_effects.setTextFormat(Qt.PlainText)
        republish_layout.addWidget(self.republish_effects)
        republish_actions = QHBoxLayout()
        self.republish_confirm = QPushButton('Republish reviewed file')
        self.republish_confirm.clicked.connect(self._confirm_republish)
        republish_actions.addWidget(self.republish_confirm)
        republish_back = QPushButton('Back')
        republish_back.clicked.connect(self._cancel_republish_review)
        republish_actions.addWidget(republish_back)
        republish_actions.addStretch(1)
        republish_layout.addLayout(republish_actions)
        self.republish_review.hide()
        self._republish_plan = None
        content_layout.addWidget(self.republish_review)

        self.detail_group = QGroupBox("Artifact details", content_panel)
        self.detail_group.setObjectName("stationBbsArtifactDetails")
        self.detail_group.setAccessibleName("Selected Managed BBS artifact details")
        details = QGridLayout(self.detail_group)
        details.setContentsMargins(8, 8, 8, 8)
        details.setHorizontalSpacing(10)
        details.setVerticalSpacing(4)
        self.detail_labels: dict[str, QLabel] = {}
        for index, (key, label) in enumerate(
            (
                ("origin", "Origin"),
                ("path", "Path"),
                ("size", "Size"),
                ("age", "Age / modified"),
                ("access", "Access"),
                ("retention", "Retention / expiry"),
                ("health", "Publication health"),
            )
        ):
            left = QLabel(f"{label}:")
            left.setStyleSheet(label_style("text", resolve_theme(self.settings), weight=600))
            value = QLabel("Select an artifact.")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setAccessibleName(label)
            details.addWidget(left, index, 0, Qt.AlignTop)
            details.addWidget(value, index, 1)
            self.detail_labels[key] = value
        content_layout.addWidget(self.detail_group, 0)
        publishing_layout.addWidget(content_panel, 1)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([280, 760])

        # One retained central policy workspace; the outer area owns scrolling.
        # Merely visiting this page never copies or assigns a location's policy.
        self.access_policies_page = QWidget(self.service_tabs)
        policy_page_layout = QVBoxLayout(self.access_policies_page)
        self._policy_return_btn = QToolButton()
        self._policy_return_btn.setText('Back to Locations & Access')
        self._policy_return_btn.clicked.connect(self._return_from_policy_manager)
        policy_page_layout.addWidget(self._policy_return_btn, 0, Qt.AlignLeft)
        self.policy_manager_scroll = QScrollArea()
        self.policy_manager_scroll.setWidgetResizable(True)
        self.policy_manager_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._central_policy_host = QWidget()
        self._central_policy_layout = QVBoxLayout(self._central_policy_host)
        self._central_policy_layout.setAlignment(Qt.AlignTop)
        self._central_policy_layout.setContentsMargins(0, 0, 0, 0)
        self.policy_manager_scroll.setWidget(self._central_policy_host)
        policy_page_layout.addWidget(self.policy_manager_scroll, 1)
        self.service_tabs.addTab(self.radio_service_page, "Radio Service")
        self.service_tabs.addTab(self.locations_page, "Locations && Access")
        self.service_tabs.setTabToolTip(1, "Locations & Access")
        self.service_tabs.addTab(self.access_policies_page, "Location Policies")
        self.service_tabs.currentChanged.connect(self._policy_workspace_changed)
        self.service_tabs.addTab(self.publishing_page, "Publishing")
        self.service_tabs.addTab(self.automation_page, "Automation")
        self.service_tabs.addTab(self.visitor_preview_page, "Visitor Preview")
        self.service_tabs.addTab(self.helpers_page, "Visitor Helpers")
        self._apply_responsive_layout(force=True)
        self.apply_theme()
        self._set_publication_status()

    def apply_theme(self) -> None:
        theme = resolve_theme(self.settings)
        for title in (
            self.bbs_title,
            self.radio_title,
            self.automation_title,
            self.visitor_title,
            self.helpers_title,
            self.location_tree_title,
            self.location_editor_title,
            self.location_context_title,
        ):
            title.setStyleSheet(label_style("text", theme, weight=700))
        self.location_policy_name.setStyleSheet(label_style("text", theme, weight=700))
        self.location_groups.apply_theme()
        self.location_callsigns.apply_theme()
        self.location_assigned_policies.apply_theme()
        self.location_policy_choices.apply_theme()
        if hasattr(self, 'location_policy_picker_tree'):
            self.location_policy_picker_tree.setMinimumHeight(item_view_height_for_rows(self.location_policy_picker_tree, visible_rows=4))
            self.location_policy_picker_tree.setMaximumHeight(item_view_height_for_rows(self.location_policy_picker_tree, visible_rows=6))
        self.location_serving_radio_label.setStyleSheet(label_style("text_muted", theme))
        self.location_notes_label.setStyleSheet(label_style("text_muted", theme))
        self.summary_label.setStyleSheet(label_style("text_muted", theme))
        self.help_btn.setStyleSheet(button_style("muted", theme))
        self.refresh_btn.setStyleSheet(button_style("muted", theme))
        self.radio_service_save_btn.setStyleSheet(button_style("primary", theme))
        self.radio_initialize_btn.setStyleSheet(button_style("muted", theme))
        self.radio_live_dir_browse_btn.setStyleSheet(button_style("muted", theme))
        self.radio_settings_btn.setStyleSheet(button_style("muted", theme))
        self.location_add_btn.setStyleSheet(button_style("muted", theme))
        self.location_save_btn.setStyleSheet(button_style("primary", theme))
        self.location_disable_btn.setStyleSheet(button_style("warning", theme))
        self.location_cancel_btn.setStyleSheet(button_style("muted", theme))
        for button in (self.location_resume_btn, self.location_more_btn, self.location_source_browse, self.location_folder_parent_browse):
            button.setStyleSheet(button_style("muted", theme))
            button.setMinimumHeight(button_height_for_font(button))
        self.manage_locations_btn.setStyleSheet(button_style("muted", theme))
        self.apply_changes_btn.setStyleSheet(button_style("primary", theme))
        self.revert_changes_btn.setStyleSheet(button_style("muted", theme))
        self.remove_from_bbs_btn.setStyleSheet(button_style("warning", theme))
        self.helper_remove_btn.setStyleSheet(button_style("warning", theme))
        self._fit_helper_geometry()
        self.keep_in_bbs_btn.setStyleSheet(button_style("muted", theme))
        self.republish_btn.setStyleSheet(button_style("muted", theme))
        for button in (self.republish_confirm, self.location_duration_confirm):
            button.setStyleSheet(button_style('primary', theme))
        for button in (self.current_helpers_check, self.current_helpers_scope_btn):
            button.setStyleSheet(button_style('muted', theme))
        self.current_helpers_title.setStyleSheet(label_style('text', theme, weight=700))
        self.current_helpers_table.setMaximumHeight(item_view_height_for_rows(self.current_helpers_table, visible_rows=5))
        self.helpers_table.setMaximumHeight(item_view_height_for_rows(self.helpers_table, visible_rows=7))
        self.automation_new_btn.setStyleSheet(button_style("muted", theme))
        self.automation_add_update_btn.setStyleSheet(button_style("primary", theme))
        self.automation_delete_btn.setStyleSheet(button_style("warning", theme))
        self.automation_save_btn.setStyleSheet(button_style("primary", theme))
        self.automation_revert_btn.setStyleSheet(button_style("muted", theme))
        self.automation_retry_btn.setStyleSheet(button_style("muted", theme))
        self.detail_group.setStyleSheet(
            f"QGroupBox {{ border: 1px solid {theme.get('border', '#d0d7de')}; border-radius: 4px; margin-top: 8px; }} "
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; }"
        )
        self.location_editor.setStyleSheet(
            f"QFrame#stationBbsLocationEditor {{ border: 1px solid {theme.get('border', '#d0d7de')}; border-radius: 4px; }}"
        )
        style_splitter_handles(self.splitter, theme, width=12)
        for button in (
            self.help_btn,
            self.refresh_btn,
            self.radio_live_dir_browse_btn,
            self.radio_service_save_btn,
            self.radio_initialize_btn,
            self.radio_settings_btn,
            self.location_add_btn,
            self.location_save_btn,
            self.location_disable_btn,
            self.location_cancel_btn,
            self.automation_new_btn,
            self.automation_add_update_btn,
            self.automation_delete_btn,
            self.automation_save_btn,
            self.automation_revert_btn,
            self.automation_retry_btn,
        ):
            button.setMinimumHeight(button_height_for_font(button))
        for chip_layout in (
            getattr(self, "publishing_chips_layout", None),
            getattr(self, "visitor_chips_layout", None),
        ):
            if chip_layout is not None:
                self._fit_chip_strip(chip_layout)
        self._apply_responsive_layout(force=True)
        self._fit_access_and_filter_controls()

    def _open_context_help(self) -> None:
        host = resolve_help_host(self)
        if host is not None and hasattr(host, "open_context_help"):
            try:
                host.open_context_help("tab.bbs")
            except Exception:
                pass

    @staticmethod
    def _clear_chip_layout(layout: QHBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _add_chip_strip(self, row: QHBoxLayout, parent: QWidget, accessible_name: str) -> QHBoxLayout:
        scroll = QScrollArea(parent)
        scroll.setWidgetResizable(False)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget(scroll)
        chips = QHBoxLayout(body)
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(5)
        chips.setAlignment(Qt.AlignLeft)
        scroll.setWidget(body)
        scroll.setAccessibleName(accessible_name)
        row.addWidget(scroll, 1)
        return chips

    @staticmethod
    def _fit_chip_strip(layout: QHBoxLayout) -> None:
        """Size a horizontal chip strip from the active chip font/content."""

        body = layout.parentWidget()
        scroll = body.parentWidget() if body is not None else None
        while scroll is not None and not isinstance(scroll, QScrollArea):
            scroll = scroll.parentWidget()
        if body is None or not isinstance(scroll, QScrollArea):
            return
        layout.activate()
        body.adjustSize()
        chip_heights = [
            max(widget.minimumHeight(), widget.sizeHint().height())
            for widget in body.findChildren(QToolButton, options=Qt.FindDirectChildrenOnly)
            if widget.isVisible()
        ]
        body_height = max(chip_heights or [body.sizeHint().height(), 1])
        # Keep the viewport exactly tall enough for one text-bearing chip row;
        # horizontal overflow remains local to this bounded strip.
        scroll.setMinimumHeight(body_height)
        scroll.setMaximumHeight(body_height)

    def _add_location_chips(
        self,
        layout: QHBoxLayout,
        locations: Iterable[BbsLocationRecord],
        *,
        selected_id: str,
        on_select,
        include_all: bool,
        accessible_prefix: str,
    ) -> None:
        if include_all:
            rows: list[tuple[str, str]] = [("", "All locations" if accessible_prefix.startswith('Publishing') else "All visible")]
        else:
            rows = []
        rows.extend((location.location_id, location.name) for location in locations if location.enabled)
        group_attribute = "_publishing_chip_group" if accessible_prefix.startswith("Publishing") else "_visitor_chip_group"
        group = getattr(self, group_attribute, None)
        buttons = group.buttons() if group is not None else []
        # Selection is a cached projection, not a new set of controls. Keep
        # focus and geometry stable while the available locations are unchanged.
        if group is None or [(button.property("bbsLocationId"), button.text()) for button in buttons] != rows:
            self._clear_chip_layout(layout)
            if group is not None:
                group.deleteLater()
            group = QButtonGroup(self)
            buttons = []
            for location_id, label in rows:
                chip = QToolButton()
                chip.setProperty("bbsLocationId", location_id)
                chip.setText(label)
                chip.setCheckable(True)
                chip.setToolButtonStyle(Qt.ToolButtonTextOnly)
                chip.setAccessibleName(f"{accessible_prefix}: {label}")
                chip.setToolTip(label)
                chip.clicked.connect(lambda _checked=False, value=location_id: on_select(value))
                group.addButton(chip)
                layout.addWidget(chip)
                # Adding to an already visible layout can defer showing until
                # after sizing. The non-resizable scroll body needs it now.
                chip.show()
                buttons.append(chip)
            layout.addStretch(1)
            setattr(self, group_attribute, group)
        group.setExclusive(False)
        theme = resolve_theme(self.settings)
        accent = theme.get("accent", "#2E6F9E")
        accent_text = contrast_text_for_background(accent, theme)
        for chip, (location_id, label) in zip(buttons, rows):
            chip.setStyleSheet(
                "QToolButton {"
                f"background: {theme.get('surface_alt', '#DDE1E6')}; color: {theme.get('text', '#1C1F21')}; "
                f"border: 1px solid {theme.get('border', '#D3D7DD')}; border-radius: 10px; padding: 3px 10px;"
                "} QToolButton:checked {"
                f"background: {accent}; color: {accent_text}; "
                f"border-color: {theme.get('accent_active', '#1F5A83')};"
                "}"
            )
            chip_height = button_height_for_font(chip, vertical_padding=8, floor=30)
            chip.setMinimumHeight(chip_height)
            chip.setMaximumHeight(chip_height)
            chip.setChecked(location_id == selected_id or (include_all and not selected_id and not location_id))
        group.setExclusive(True)
        # Non-resizable scroll-area contents do not automatically adopt a new
        # layout size after the chip set is rebuilt. Without this hint Qt can
        # leave the strip at zero width until the window is resized.
        chip_body = layout.parentWidget()
        if chip_body is not None:
            layout.activate()
            chip_body.setMinimumWidth(max(1, layout.sizeHint().width()))
            chip_body.adjustSize()
        self._fit_chip_strip(layout)

    def _radio_store(self) -> MultiRadioStore:
        host_store = getattr(self.window(), "multi_radio_store", None)
        if callable(getattr(host_store, "list_device_profiles", None)) and callable(
            getattr(host_store, "save_device_profile", None)
        ):
            return host_store
        db_path = str(getattr(self.settings, "db_path", "") or "").strip()
        return MultiRadioStore(Path(db_path)) if db_path else MultiRadioStore()

    @staticmethod
    def _radio_service_state(profile: dict[str, object]) -> tuple[str, str, str]:
        """Return concise, non-colour-only state for the serving-radio selector."""

        use_varac = bool(profile.get("use_varac", False))
        enabled = bool(profile.get("varac_bbs_enabled", False))
        published = bool(profile.get("varac_bbs_vault_enabled", False))
        live_dir = str(profile.get("varac_bbs_dir", "") or "").strip()
        serving = "BBS enabled in settings" if use_varac and enabled else "BBS disabled in settings"
        publication = "Catalogue enabled" if published else "Catalogue paused"
        if not use_varac:
            health = "VarAC not configured"
        elif not live_dir:
            health = "Live folder needed"
        elif published and not enabled:
            health = "Enable VarAC BBS"
        elif enabled:
            health = "Live serving not checked"
        else:
            health = "Service paused"
        return serving, publication, health

    @classmethod
    def _radio_selector_text(cls, profile: dict[str, object]) -> str:
        profile_id = int(profile.get("id", 0) or 0)
        name = str(profile.get("name", "") or f"Radio {profile_id}")
        serving, publication, health = cls._radio_service_state(profile)
        return f"{name} · {serving} · {publication} · {health}"

    def _refresh_radio_services(self, profiles: Iterable[dict[str, object]] | None = None) -> None:
        selected_id = self._selected_radio_service_id()
        draft = self._radio_service_draft() if selected_id and self._radio_service_is_dirty() else None
        if profiles is None:
            profiles = self._radio_profiles_by_id.values()
        profiles = [dict(profile) for profile in profiles]
        self._radio_profiles_by_id = {
            int(profile.get("id", 0) or 0): dict(profile)
            for profile in profiles
            if int(profile.get("id", 0) or 0) > 0
        }
        self._radio_service_loading = True
        try:
            self.radio_service_selector.blockSignals(True)
            self.radio_service_selector.clear()
            selected_index = -1
            for profile_index, profile in enumerate(profiles):
                profile_id = int(profile.get("id", 0) or 0)
                selector_text = self._radio_selector_text(dict(profile))
                self.radio_service_selector.addItem(selector_text, profile_id)
                self.radio_service_selector.setItemData(
                    self.radio_service_selector.count() - 1,
                    selector_text,
                    Qt.ToolTipRole,
                )
                if profile_id == selected_id:
                    selected_index = profile_index
            if profiles:
                self.radio_service_selector.setCurrentIndex(selected_index if selected_index >= 0 else 0)
        finally:
            self.radio_service_selector.blockSignals(False)
            self._radio_service_loading = False
        self._load_selected_radio_service()
        if draft is not None and self._selected_radio_service_id() == selected_id:
            self._radio_service_loading = True
            try:
                self.radio_service_enabled_chk.setChecked(draft[0])
                self.radio_publish_enabled_chk.setChecked(draft[1])
                self.radio_announce_enabled_chk.setChecked(draft[2])
                self.radio_live_dir_edit.setText(draft[3])
            finally:
                self._radio_service_loading = False
            self.radio_service_status.setText("Unsaved BBS service changes retained. Save this section to apply them.")

    def _on_radio_selector_changed(self, index: int) -> None:
        if self._radio_service_loading:
            return
        self._load_selected_radio_service()
        self.varac_sync_panel.radio_changed()

    def _radio_service_is_dirty(self) -> bool:
        profile = self._radio_profiles_by_id.get(self._selected_radio_service_id(), {})
        return any((
            self.radio_service_enabled_chk.isChecked() != bool(profile.get("varac_bbs_enabled")),
            self.radio_publish_enabled_chk.isChecked() != bool(profile.get("varac_bbs_vault_enabled")),
            self.radio_announce_enabled_chk.isChecked() != bool(profile.get("varac_bbs_announce_enabled")),
            self.radio_live_dir_edit.text().strip() != str(profile.get("varac_bbs_dir") or ""),
        ))

    def _radio_service_draft(self):
        return (self.radio_service_enabled_chk.isChecked(), self.radio_publish_enabled_chk.isChecked(),
                self.radio_announce_enabled_chk.isChecked(), self.radio_live_dir_edit.text())

    def _manage_access_policy(self) -> None:
        self._access_route_generation = getattr(self, '_access_route_generation', 0) + 1
        generation = self._access_route_generation
        self._access_return_to_policy = self.service_tabs.currentWidget() is self.access_policies_page
        if self._access_return_to_policy:
            self._access_return_scroll = self.policy_manager_scroll.verticalScrollBar().value()
            self._access_return_btn.setText("Back to Location Policies")
        else:
            self._access_return_scroll = self.location_context_scroll.verticalScrollBar().value()
            self._access_return_btn.setText("Back to location")
        self.service_tabs.setCurrentWidget(self.radio_service_page)
        self.varac_sync_panel.access_toggle.setChecked(True)
        self._access_return_btn.setVisible(True)
        def reveal():
            if (self.isVisible() and getattr(self, '_access_route_generation', 0) == generation
                    and self.service_tabs.currentWidget() is self.radio_service_page):
                self.radio_editor_scroll.ensureWidgetVisible(self.varac_sync_panel.access_toggle,
                    0, self.fontMetrics().height() * 4)
        QTimer.singleShot(0, self, reveal)

    def _return_to_location_access(self) -> None:
        self._access_route_generation = getattr(self, '_access_route_generation', 0) + 1
        if getattr(self, '_access_return_to_policy', False):
            self.service_tabs.setCurrentWidget(self.access_policies_page)
            self.policy_manager_scroll.verticalScrollBar().setValue(getattr(self, '_access_return_scroll', 0))
            if self._central_policy_editor is not None:
                self._central_policy_editor.refresh_saved_bbs_access()
        else:
            self.service_tabs.setCurrentWidget(self.locations_page)
            self.location_context_scroll.verticalScrollBar().setValue(getattr(self, '_access_return_scroll', 0))
        self._access_return_btn.setVisible(False)

    def _open_varac_settings(self) -> bool:
        if (self._location_save_thread is not None or self._initialization_thread is not None
                or self._automation_retry_thread is not None or self.varac_sync_panel._mutation_active):
            self.location_context_label.setText("BBS changes are being saved. Wait for completion before opening VarAC settings.")
            self.radio_service_status.setText("BBS changes are being saved. Wait for completion before opening VarAC settings.")
            return False
        radio_id = self._selected_radio_service_id()
        profile = self._radio_profiles_by_id.get(radio_id, {})
        try:
            node_id = int(profile.get('varac_node_id') or 0)
            use_varac = int(profile.get('use_varac') or 0) != 0
        except (TypeError, ValueError):
            node_id = 0
            use_varac = False
        if not radio_id or not use_varac or node_id <= 0 or node_id not in self._varac_node_ids:
            detail = "Select a serving radio with an assigned VarAC instance. Configure its assignment in Settings → Radios."
            self.location_context_label.setText(detail)
            self.radio_service_status.setText(detail)
            return False
        settings = getattr(self.window(), 'settings_tab', None)
        opener = getattr(settings, 'open_software_administration', None)
        if callable(opener) and opener(family_key='varac', radio_id=radio_id, task_key='runtime_paths', expected_instance_id=node_id):
            return True
        detail = "VarAC settings could not open in this context. Finish the active software task, or refresh Settings inventory, then retry. Your BBS edits are retained."
        self.location_context_label.setText(detail)
        self.radio_service_status.setText(detail)
        return False

    def _selected_radio_service_id(self) -> int:
        if hasattr(self, "radio_service_selector"):
            try:
                selected = int(self.radio_service_selector.currentData() or 0)
            except (TypeError, ValueError):
                selected = 0
            if selected:
                return selected
        return 0

    def _set_radio_service_editor_enabled(self, enabled: bool) -> None:
        for widget in (
            self.radio_service_enabled_chk,
            self.radio_publish_enabled_chk,
            self.radio_announce_enabled_chk,
            self.radio_live_dir_edit,
            self.radio_live_dir_browse_btn,
            self.radio_service_save_btn,
            self.radio_initialize_btn,
        ):
            widget.setEnabled(bool(enabled))

    def _load_selected_radio_service(self) -> None:
        if self._radio_service_loading:
            return
        profile = self._radio_profiles_by_id.get(self._selected_radio_service_id())
        if hasattr(self, 'location_serving_radio_label'):
            self.location_serving_radio_label.setText("Serving radio · " +
                (str(profile.get('name') or "Selected radio") if profile else "No serving radio selected"))
        self._radio_service_loading = True
        try:
            if profile is None:
                self.radio_service_enabled_chk.setChecked(False)
                self.radio_publish_enabled_chk.setChecked(False)
                self.radio_announce_enabled_chk.setChecked(False)
                self.radio_live_dir_edit.clear()
                self.radio_native_paths_label.setText("Select a configured radio.")
                self.radio_native_paths_label.setToolTip("")
                self.radio_selector_summary.setText("No configured radio is selected.")
                self.radio_service_status.setText("No configured radio is selected.")
                self._set_radio_service_editor_enabled(False)
                return
            selector_index = self.radio_service_selector.findData(int(profile.get("id", 0) or 0))
            if selector_index >= 0 and self.radio_service_selector.currentIndex() != selector_index:
                self.radio_service_selector.blockSignals(True)
                self.radio_service_selector.setCurrentIndex(selector_index)
                self.radio_service_selector.blockSignals(False)
            use_varac = bool(profile.get("use_varac", False))
            self.radio_service_enabled_chk.setChecked(bool(profile.get("varac_bbs_enabled", False)))
            self.radio_publish_enabled_chk.setChecked(bool(profile.get("varac_bbs_vault_enabled", False)))
            self.radio_announce_enabled_chk.setChecked(bool(profile.get("varac_bbs_announce_enabled", False)))
            self.radio_live_dir_edit.setText(str(profile.get("varac_bbs_dir", "") or ""))
            self.radio_live_dir_edit.setCursorPosition(0)
            install = str(profile.get("varac_install_path", "") or "Not configured")
            outbox = str(profile.get("varac_outbox_dir", "") or "Not configured")
            self.radio_native_paths_label.setText(
                f"Native VarAC paths (managed in VarAC settings) · Install: {install} · Outbox: {outbox}"
            )
            self.radio_native_paths_label.setToolTip(
                f"Install path: {install}\nOutbox path: {outbox}\nSelect this text to copy it."
            )
            serving, publication, health = self._radio_service_state(profile)
            radio_name = str(profile.get("name", "") or f"Radio {profile.get('id', '')}")
            self.radio_selector_summary.setText(
                f"{radio_name}: {serving}; {publication}; {health}."
            )
            self._set_radio_service_editor_enabled(use_varac)
            self.radio_initialize_btn.setText("Serve station BBS" if getattr(self, "_station_managed_root", "") else "Set up BBS files…")
            self.radio_settings_btn.setEnabled(True)
            self.radio_service_status.setText(
                ""
                if use_varac
                else "VarAC is not enabled for this radio. Open Radio Settings first."
            )
        finally:
            self._radio_service_loading = False

    def _browse_radio_live_dir(self) -> None:
        start = self.radio_live_dir_edit.text().strip()
        selected = QFileDialog.getExistingDirectory(self, "Select VarAC Live BBS Folder", start)
        if selected:
            self.radio_live_dir_edit.setText(selected)

    def _save_selected_radio_service(self) -> None:
        profile_id = self._selected_radio_service_id()
        profile = self._radio_profiles_by_id.get(profile_id)
        if profile is None:
            self.radio_service_status.setText("Select a configured VarAC radio before saving.")
            return
        if not bool(profile.get("use_varac", False)):
            self.radio_service_status.setText("Enable VarAC for this radio in Radio Settings before configuring its BBS service.")
            return
        live_dir = self.radio_live_dir_edit.text().strip()
        if self.radio_publish_enabled_chk.isChecked() and not self.radio_service_enabled_chk.isChecked():
            self.radio_service_status.setText("Enable VarAC BBS before publishing the CommsPlan catalog on this radio.")
            return
        if (self.radio_service_enabled_chk.isChecked() or self.radio_publish_enabled_chk.isChecked()) and not live_dir:
            self.radio_service_status.setText("Choose the selected radio's live BBS folder before enabling service or publication.")
            self.radio_live_dir_edit.setFocus(Qt.OtherFocusReason)
            return
        payload = dict(profile)
        payload.update(
            {
                "varac_bbs_dir": live_dir,
                "varac_bbs_enabled": bool(self.radio_service_enabled_chk.isChecked()),
                "varac_bbs_vault_enabled": bool(self.radio_publish_enabled_chk.isChecked()),
                "varac_bbs_announce_enabled": bool(self.radio_announce_enabled_chk.isChecked()),
            }
        )
        try:
            saved = self._radio_store().save_device_profile(payload)
        except Exception as exc:
            self.radio_service_status.setText(f"Radio BBS service was not saved: {exc}")
            return
        self._radio_profiles_by_id[profile_id] = dict(saved)
        radio_name = str(saved.get("name", "") or f"Radio {profile_id}")
        self._refresh_radio_services(self._radio_profiles_by_id.values())
        self.radio_service_status.setText(f"Saved the BBS service for {radio_name}. No source files were copied or deleted.")

    def _open_radio_settings(self) -> None:
        host = self.window()
        opener = getattr(host, "open_settings_section", None)
        if callable(opener):
            opener(
                "radio_profiles",
                radio_id=self._selected_radio_service_id() or None,
                settings_nav_context="radios",
            )
            return
        self.radio_service_status.setText(
            "Open Configuration → Radios to configure the selected radio's native VarAC paths."
        )

    def _initialize_selected_radio_bbs(self) -> None:
        if isinstance(self._initialization_thread, QThread) and self._initialization_thread.isRunning():
            self.radio_service_status.setText("Managed BBS initialization is already running.")
            return
        profile = self._radio_profiles_by_id.get(self._selected_radio_service_id())
        if profile is None or not bool(profile.get("use_varac", False)):
            self.radio_service_status.setText("Select a configured VarAC radio before initializing its BBS.")
            return
        live_dir = Path(self.radio_live_dir_edit.text().strip()).expanduser()
        if not live_dir.exists() or not live_dir.is_dir():
            self.radio_service_status.setText("Choose an existing VarAC live BBS folder before initializing.")
            self.radio_live_dir_edit.setFocus(Qt.OtherFocusReason)
            return
        if getattr(self, "_station_managed_root", ""):
            default = self._locations_by_id.get(getattr(self, "_station_default_location_id", ""))
            if default is None or not str(default.source_dir or "").strip():
                self.radio_service_status.setText("Repair the station BBS Default location before attaching another radio.")
                return
            self.radio_service_enabled_chk.setChecked(True)
            self.radio_publish_enabled_chk.setChecked(True)
            self._save_selected_radio_service()
            return
        answer = QMessageBox.question(
            self,
            "Set up station BBS files",
            "Use this existing VarAC live BBS folder for the station's BBS files?\n\n"
            f"Live BBS: {live_dir}\n\n"
            "The live folder remains in place. The next choice controls whether its current files are reused in the managed Default location. "
            "If setup completes, this radio's BBS service and CommsPlan catalog publication will be enabled. "
            "Cancel leaves files and settings unchanged.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self.radio_service_status.setText("BBS initialization cancelled. No files or settings were changed.")
            return
        import_answer = QMessageBox.question(
            self,
            "Reuse current live BBS files?",
            "Copy the files currently in this live BBS folder into the managed Default location?\n\n"
            "Yes reuses the current files as the starting catalog. No starts an empty managed location. "
            "Existing live files remain untouched either way. Cancel leaves files and settings unchanged.",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if import_answer == QMessageBox.Cancel:
            self.radio_service_status.setText("BBS initialization cancelled. No files or settings were changed.")
            return
        self._initialization_profile_id = int(profile.get("id", 0) or 0)
        self._initialization_live_dir = str(live_dir)
        self.radio_initialize_btn.setEnabled(False)
        self.radio_service_status.setText("Initializing the Managed BBS in the background…")
        thread = QThread(self)
        worker = _BbsInitializationWorker(
            bbs_library_db_path_from_settings(self.settings),
            live_dir,
            import_answer == QMessageBox.Yes,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_bbs_initialization_finished)
        worker.failed.connect(self._on_bbs_initialization_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_bbs_initialization_thread_finished)
        self._initialization_thread = thread
        self._initialization_worker = worker
        thread.start()

    def _on_bbs_initialization_finished(self, result: object) -> None:
        if self._catalog_shutdown or not isinstance(result, BbsInitializationResult):
            return
        profile_id = self._initialization_profile_id
        profile = self._radio_profiles_by_id.get(profile_id)
        if profile is None:
            self.radio_service_status.setText(
                "Managed BBS folders were initialized, but the selected radio is no longer available. "
                "Refresh and save its Radio Service."
            )
            return
        payload = dict(profile)
        payload.update(
            {
                "varac_bbs_dir": self._initialization_live_dir,
                "varac_bbs_enabled": True,
                "varac_bbs_vault_enabled": True,
            }
        )
        try:
            saved = self._radio_store().save_device_profile(payload)
        except Exception as exc:
            self.radio_service_status.setText(
                f"Managed BBS folders were initialized, but the radio service was not enabled: {exc}"
            )
            return
        self._radio_profiles_by_id[profile_id] = dict(saved)
        self._refresh_radio_services(self._radio_profiles_by_id.values())
        self._pending_radio_status = (
            f"Station BBS reused; this radio now serves the existing locations and access rules. "
            "BBS files and this radio's service settings were saved. "
            if result.reused else
            f"Managed BBS initialized. {result.imported_files} existing file(s) copied; "
            f"{result.cataloged_files} file(s) cataloged in {result.default_location_dir}. "
            "BBS files and this radio's service settings were saved."
        )
        self.radio_service_status.setText(self._pending_radio_status)
        self.refresh_catalog()

    def _on_bbs_initialization_failed(self, detail: str) -> None:
        if not self._catalog_shutdown:
            self.radio_service_status.setText(f"Managed BBS initialization failed: {detail}")

    @Slot()
    def _on_bbs_initialization_thread_finished(self) -> None:
        if not self._bbs_thread_ready_to_release("_initialization_thread", self._on_bbs_initialization_thread_finished):
            return
        self._initialization_thread = None
        self._initialization_worker = None
        self._initialization_profile_id = 0
        self._initialization_live_dir = ""
        if not self._catalog_shutdown:
            profile = self._radio_profiles_by_id.get(self._selected_radio_service_id())
            self.radio_initialize_btn.setEnabled(bool(profile and profile.get("use_varac", False)))

    def _retry_automation_copies(self) -> None:
        if self._catalog_shutdown or self._automation_retry_thread is not None or self._automation_scan_busy:
            return
        self.automation_retry_btn.setEnabled(False)
        self.automation_observation_label.setText("Requesting retry in the background…")
        thread = QThread(self)
        worker = _BbsAutomationRetryWorker(bbs_library_db_path_from_settings(self.settings))
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_automation_retry_finished)
        worker.failed.connect(self._on_automation_retry_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_automation_retry_thread_finished)
        self._automation_retry_thread = thread
        self._automation_retry_worker = worker
        thread.start()

    def _on_automation_retry_finished(self, count: int) -> None:
        if self._catalog_shutdown:
            return
        self.automation_status_label.setText(f"Received-file recheck requested · {count} failed or missing links in history.")
        if self._saved_automation_ready(self._automation_saved_rules):
            self.automation_observation_label.setText("Checking automatic placement…")
            self.automation_scan_requested.emit()
        else:
            self.automation_observation_label.setText("Rules are disabled or no destination is ready. Your saved rules are unchanged.")

    def _on_automation_retry_failed(self, detail: str) -> None:
        if not self._catalog_shutdown:
            self.automation_observation_label.setText(f"Retry request failed: {detail}")

    @Slot()
    def _on_automation_retry_thread_finished(self) -> None:
        if not self._bbs_thread_ready_to_release("_automation_retry_thread", self._on_automation_retry_thread_finished):
            return
        self._automation_retry_thread = None
        self._automation_retry_worker = None

        if not self._catalog_shutdown:
            self.automation_retry_btn.setEnabled(not self._automation_scan_busy)

    def set_automation_scan_progress(self, payload: object) -> None:
        if self._catalog_shutdown or not isinstance(payload, Mapping):
            return
        self._automation_scan_busy = bool(payload.get("running", False))
        error = str(payload.get("error") or "").strip()
        status = str(payload.get("status") or "").strip()
        if self._automation_scan_busy and status and not status.lower().startswith(("checking", "scanning", "updating")):
            status = f"Checking received files… {status}"
        self.automation_observation_label.setText(
            f"Automatic placement scan failed: {error}" if error else
            status or ("Checking automatic placement…" if self._automation_scan_busy else "Automatic placement check finished.")
        )
        self.automation_retry_btn.setEnabled(
            not self._automation_scan_busy and self._automation_retry_thread is None
        )

    @staticmethod
    def _automation_rule_id(name: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-") or "rule"

    def _refresh_automation_targets(self, selected_ids: Iterable[str] = ()) -> None:
        selected = {str(value or "").strip() for value in selected_ids}
        self._automation_repair_choices = {}
        while self.automation_repairs_layout.count():
            child = self.automation_repairs_layout.takeAt(0).widget()
            if child is not None:
                child.deleteLater()
        self.automation_targets_list.blockSignals(True)
        try:
            self.automation_targets_list.clear()
            for location in sorted(
                self._locations_by_id.values(),
                key=lambda row: (row.name.lower(), row.location_id),
            ):
                item = QListWidgetItem(location.name)
                item.setData(Qt.UserRole, location.location_id)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if location.location_id in selected else Qt.Unchecked)
                if not location.enabled:
                    item.setText(f"{location.name} · Disabled")
                elif self._automation_readiness.get(location.location_id, "Folder readiness unavailable"):
                    item.setText(f"{location.name} · {self._automation_readiness.get(location.location_id, 'Folder readiness unavailable')}")
                self.automation_targets_list.addItem(item)
            for location_id in sorted(selected - self._locations_by_id.keys()):
                item = QListWidgetItem(f"Needs reassignment: {location_id}")
                item.setData(Qt.UserRole, location_id)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                self.automation_targets_list.addItem(item)
                row = QWidget()
                layout = QHBoxLayout(row)
                layout.setContentsMargins(0, 0, 0, 0)
                label = QLabel('Old reference: ' + location_id)
                combo = QComboBox()
                combo.setAccessibleName('Reassign destination ' + location_id)
                combo.addItem('Keep unresolved reference', '')
                for loc in sorted(self._locations_by_id.values(), key=lambda value: (value.name.casefold(), value.location_id)):
                    combo.addItem(loc.name + (' · Disabled' if not loc.enabled else ''), loc.location_id)
                combo.addItem('Remove this destination', '__remove__')
                self._automation_repair_choices[location_id] = combo
                combo.currentIndexChanged.connect(self._mark_rule_form_draft)
                layout.addWidget(label)
                layout.addWidget(combo, 1)
                self.automation_repairs_layout.addWidget(row)
        finally:
            self.automation_targets_list.blockSignals(False)

    def _clear_automation_editor(self) -> None:
        self._automation_form_id = ""
        self._cancel_rule_review()
        self._automation_loading = True
        try:
            self._automation_selected_rule_id = ""
            if hasattr(self, "automation_rules_table"):
                self.automation_rules_table.clearSelection()
            self.automation_enabled_chk.setChecked(True)
            self.automation_name_edit.clear()
            self.automation_source_varac_chk.setChecked(True)
            self.automation_source_flmsg_chk.setChecked(True)
            self.automation_source_flamp_chk.setChecked(True)
            self.automation_from_calls_edit.clear()
            self.automation_subject_contains_edit.clear()
            self._refresh_automation_targets()
            self.automation_copy_mode_combo.setCurrentIndex(0)
            self.automation_add_update_btn.setText("Review and save rule…")
            self.automation_delete_btn.setEnabled(False)
        finally:
            self._automation_loading = False

    def _new_automation_rule(self) -> None:
        self._flush_rule_drafts()
        self._clear_automation_editor()
        self._automation_form_id = uuid.uuid4().hex
        self.automation_status_label.setText("New rule draft · Choose sources, conditions and destinations, then Review & save rule.")
        self.automation_name_edit.setFocus(Qt.OtherFocusReason)

    def _automation_editor_rule(self) -> BbsSweeperRule | None:
        name = self.automation_name_edit.text().strip()
        if not name:
            self.automation_status_label.setText("Enter a rule name.")
            self.automation_name_edit.setFocus(Qt.OtherFocusReason)
            return None
        sources = []
        if self.automation_source_varac_chk.isChecked():
            sources.append("varac_bbs")
        if self.automation_source_flmsg_chk.isChecked():
            sources.append("flmsg")
        if self.automation_source_flamp_chk.isChecked():
            sources.append("flamp")
        if not sources:
            self.automation_status_label.setText("Choose at least one incoming message source.")
            return None
        targets = [
            str(self.automation_targets_list.item(index).data(Qt.UserRole) or "")
            for index in range(self.automation_targets_list.count())
            if self.automation_targets_list.item(index).checkState() == Qt.Checked
        ]
        from_calls = [value for value in re.split(r"[,;\s]+", self.automation_from_calls_edit.text()) if value]
        terms = [
            value.strip()
            for value in re.split(r"[,;\n]+", self.automation_subject_contains_edit.text())
            if value.strip()
        ]
        raw = {
            "id": self._automation_form_id or self._automation_selected_rule_id or self._automation_rule_id(name),
            "name": name,
            "enabled": self.automation_enabled_chk.isChecked(),
            "source_families": sources,
            "from_calls": from_calls,
            "subject_contains": terms,
            "target_location_ids": self._raw_rule_form()['target_location_ids'],
            "copy_mode": str(self.automation_copy_mode_combo.currentData() or "copy"),
        }
        normalized = load_bbs_sweeper_rules([raw])
        if not normalized:
            self.automation_status_label.setText("The rule could not be normalized.")
            return None
        rule = normalized[0]
        if rule.enabled and not rule.target_location_ids:
            self.automation_status_label.setText("Choose at least one BBS location for an enabled rule.")
            return None
        if rule.enabled and not (rule.from_calls or rule.subject_contains):
            self.automation_status_label.setText(
                "Add a sender callsign or message/filename term. "
                "Enabled rules never copy all incoming traffic implicitly."
            )
            return None
        return rule

    def _add_or_update_automation_rule(self) -> None:
        rule = self._automation_editor_rule()
        if rule is None:
            return
        existing = load_bbs_sweeper_rules(self._automation_rules)
        selected_id = self._automation_selected_rule_id
        if not selected_id and any(item.id == rule.id for item in existing):
            self.automation_status_label.setText("A rule with this name already exists. Select it to update it.")
            return
        if not self._automation_dirty:
            self._automation_batch_baseline = [dict(row) for row in self._automation_saved_rules]
        proposed = bbs_sweeper_rules_to_data([rule])[0]
        updated = []
        found = False
        for row in self._automation_rules:
            if row.get('id') == selected_id:
                updated.append(dict(row, **proposed))
                found = True
            else:
                updated.append(dict(row))
        if not found:
            updated.append(proposed)
        self._automation_rules = updated
        self._automation_selected_rule_id = rule.id
        self._automation_dirty = True
        self._populate_automation_rules(select_rule_id=rule.id)
        self.automation_status_label.setText("Rule staged for batch review. Choose Review staged rules to apply that collection, or Review & save rule for this rule only.")

    def _delete_automation_rule(self) -> None:
        ident = self._automation_form_id
        saved = next((row for row in self._automation_saved_rules if row['id'] == ident), None)
        if saved is None:
            self.automation_status_label.setText('This rule has not been saved. Use Discard current draft to remove its draft.')
            return
        raw = self._raw_rule_form()
        self._rule_review_request = ('delete_rule', dict(rule_id=ident, expected=raw.get('_baseline'), bootstrap=self._rule_bootstrap(), draft_snapshot=raw))
        self.automation_review_text.setText('Delete saved rule “' + str(saved.get('name') or ident) + '”? Future automatic links from this rule stop. Existing publications, source files and other rules remain unchanged. The current draft is removed only if you do not make newer edits.')
        self.automation_confirm_btn.setText('Delete reviewed rule')
        self.automation_review_panel.show()

    def _populate_automation_rules(self, *, select_rule_id: str = "") -> None:
        rules = load_bbs_sweeper_rules(self._automation_rules)
        self._automation_loading = True
        try:
            self.automation_rules_table.setRowCount(len(rules))
            selected_row = -1
            for row, rule in enumerate(rules):
                locations = []
                for target in rule.target_location_ids:
                    location = self._locations_by_id.get(target)
                    reason = self._automation_readiness.get(target, "Folder readiness unavailable")
                    locations.append((location.name + (f" · {reason}" if reason else "")) if location else f"Needs reassignment: {target}")
                match = ('Sender: ' + ', '.join(rule.from_calls) if rule.from_calls else 'Any sender')
                if rule.subject_contains:
                    match += ' AND text matches any: ' + ', '.join(rule.subject_contains)
                missing_target = any(
                    target not in self._locations_by_id or bool(self._automation_readiness.get(target, "Folder readiness unavailable"))
                    for target in rule.target_location_ids
                )
                rule_state = "No · Disabled" if not rule.enabled else (
                    f"Enabled · {sum(target in self._locations_by_id and not self._automation_readiness.get(target, 'Unavailable') for target in rule.target_location_ids)}/{len(rule.target_location_ids)} destinations ready" if missing_target or not rule.ready_to_apply else "Enabled"
                )
                values = (
                    rule_state,
                    rule.name,
                    ", ".join(rule.source_families),
                    match or "Not ready",
                    ", ".join(locations) or "None",
                    "One active report per filename" if rule.copy_mode == "copy_once" else "Each new arrival",
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    item.setData(Qt.UserRole, rule.id)
                    self.automation_rules_table.setItem(row, column, item)
                if rule.id == select_rule_id:
                    selected_row = row
            if selected_row >= 0:
                self.automation_rules_table.selectRow(selected_row)
        finally:
            self._automation_loading = False

    def _load_selected_automation_rule(self) -> None:
        if self._automation_loading:
            return
        row = self.automation_rules_table.currentRow()
        if row < 0:
            return
        item = self.automation_rules_table.item(row, 0)
        rule_id = str(item.data(Qt.UserRole) or "") if item is not None else ""
        rule = next((value for value in load_bbs_sweeper_rules(self._automation_rules) if value.id == rule_id), None)
        if rule is None:
            return
        self._cancel_rule_review()
        self._flush_rule_drafts()
        self._automation_form_id = rule.id
        raw = self._automation_rule_drafts.get(rule.id)
        if raw is not None:
            self._apply_rule_form(raw)
            return
        self._automation_loading = True
        try:
            self._automation_selected_rule_id = rule.id
            self.automation_enabled_chk.setChecked(rule.enabled)
            self.automation_name_edit.setText(rule.name)
            self.automation_source_varac_chk.setChecked("varac_bbs" in rule.source_families)
            self.automation_source_flmsg_chk.setChecked("flmsg" in rule.source_families)
            self.automation_source_flamp_chk.setChecked("flamp" in rule.source_families)
            self.automation_from_calls_edit.setText(", ".join(rule.from_calls))
            self.automation_subject_contains_edit.setText(", ".join(rule.subject_contains))
            self._refresh_automation_targets(rule.target_location_ids)
            index = self.automation_copy_mode_combo.findData(rule.copy_mode)
            self.automation_copy_mode_combo.setCurrentIndex(index if index >= 0 else 0)
            self.automation_add_update_btn.setText("Review and save rule…")
            self.automation_delete_btn.setEnabled(True)
        finally:
            self._automation_loading = False

    def _raw_rule_form(self):
        ident = self._automation_form_id or self._automation_selected_rule_id or uuid.uuid4().hex
        self._automation_form_id = ident
        targets, original_targets, replacements = [], [], {}
        for index in range(self.automation_targets_list.count()):
            item = self.automation_targets_list.item(index)
            if item.checkState() != Qt.Checked:
                continue
            target = str(item.data(Qt.UserRole) or '')
            original_targets.append(target)
            repair = self._automation_repair_choices.get(target)
            if repair is not None and repair.currentData():
                replacements[target] = str(repair.currentData())
                target = str(repair.currentData())
            if target and target != '__remove__' and target not in targets:
                targets.append(target)
        baseline = self._automation_rule_drafts.get(ident, {}).get('_baseline')
        if ident not in self._automation_rule_drafts:
            baseline = next((row for row in self._automation_saved_rules if row['id'] == ident), None)
        return dict(id=ident, name=self.automation_name_edit.text(), enabled=self.automation_enabled_chk.isChecked(),
            source_families=[name for name,box in (('varac_bbs',self.automation_source_varac_chk),('flmsg',self.automation_source_flmsg_chk),('flamp',self.automation_source_flamp_chk)) if box.isChecked()],
            from_calls=[value for value in re.split(r'[,;\s]+', self.automation_from_calls_edit.text()) if value],
            subject_contains=[value.strip() for value in re.split(r'[,;\n]+', self.automation_subject_contains_edit.text()) if value.strip()],
            target_location_ids=targets, copy_mode=str(self.automation_copy_mode_combo.currentData()), _baseline=baseline,
            _reference_targets=original_targets, _reassignments=replacements, _draft_generation=self._rule_form_generation)

    def _mark_rule_form_draft(self, *_args):
        if self._automation_loading or self._catalog_shutdown:
            return
        self._rule_form_generation += 1
        raw = self._raw_rule_form()
        self._rule_review_request = None
        self.automation_review_panel.hide()
        self._automation_rule_drafts[raw['id']] = raw
        self._pending_rule_draft_ids.add(raw['id'])
        self._rule_draft_timer.start()
        saved = raw.get('_baseline')
        state = 'Enabled' if saved and saved.get('enabled') else 'Disabled' if saved else 'Not saved'
        ready = sum(key in self._locations_by_id and self._locations_by_id[key].enabled for key in raw['target_location_ids'])
        self.automation_status_label.setText(f"Draft · Not applied. Saved rule: {state}. Destinations ready: {ready}/{len(raw['target_location_ids'])}.")
        self._refresh_rule_draft_choices()

    def _flush_rule_drafts(self):
        self._rule_draft_timer.stop()
        # Queue immutable snapshots; close never cancels an accepted draft write.
        for ident in tuple(self._pending_rule_draft_ids):
            raw = self._automation_rule_drafts.get(ident)
            if raw is not None:
                self._rule_queue.submit('save_rule_draft', rule_id=ident, raw=raw)
            self._pending_rule_draft_ids.discard(ident)

    def _refresh_rule_draft_choices(self):
        self.automation_draft_selector.blockSignals(True)
        self.automation_draft_selector.clear()
        self.automation_draft_selector.addItem('Resume a draft…', '')
        for ident, raw in self._automation_rule_drafts.items():
            self.automation_draft_selector.addItem(str(raw.get('name') or 'New rule') + ' · Draft', ident)
        self.automation_draft_selector.setVisible(bool(self._automation_rule_drafts))
        self.automation_draft_selector.blockSignals(False)

    def _resume_rule_draft(self, index):
        ident = self.automation_draft_selector.itemData(index)
        if ident in self._automation_rule_drafts:
            self._flush_rule_drafts()
            self._automation_form_id = ident
            self._apply_rule_form(self._automation_rule_drafts[ident])

    def _apply_rule_form(self, raw):
        self._cancel_rule_review()
        self._automation_loading = True
        try:
            self._automation_form_id = str(raw['id'])
            self._automation_selected_rule_id = str(raw['id'])
            self.automation_name_edit.setText(str(raw.get('name') or ''))
            self.automation_enabled_chk.setChecked(bool(raw.get('enabled')))
            for family, box in (('varac_bbs',self.automation_source_varac_chk),('flmsg',self.automation_source_flmsg_chk),('flamp',self.automation_source_flamp_chk)):
                box.setChecked(family in raw.get('source_families', ()))
            self.automation_from_calls_edit.setText(', '.join(raw.get('from_calls', ())))
            self.automation_subject_contains_edit.setText(', '.join(raw.get('subject_contains', ())))
            self._refresh_automation_targets(raw.get('_reference_targets', raw.get('target_location_ids', ())))
            for old, replacement in raw.get('_reassignments', {}).items():
                combo = self._automation_repair_choices.get(old)
                if combo is not None:
                    combo.setCurrentIndex(max(0, combo.findData(replacement)))
            self.automation_copy_mode_combo.setCurrentIndex(max(0,self.automation_copy_mode_combo.findData(raw.get('copy_mode','copy'))))
            self.automation_delete_btn.setEnabled(any(row['id'] == raw['id'] for row in self._automation_saved_rules))
            self.automation_status_label.setText('Resumed rule draft · Save applies this rule only. Other drafts remain available.')
        finally:
            self._automation_loading = False

    def _rule_bootstrap(self):
        if self._automation_store_workspace.get('initialized', True):
            return None
        return dict(rules=self._automation_saved_rules, signature=self._automation_store_workspace.get('legacy_signature'))

    def _save_automation_rules(self):
        raw = self._raw_rule_form()
        self._automation_rule_drafts[raw['id']] = raw
        self._pending_rule_draft_ids.add(raw['id'])
        self._flush_rule_drafts()
        targets = [self._locations_by_id[key].name if key in self._locations_by_id else 'Unresolved reference: '+key for key in raw['target_location_ids']]
        summary = ('Enabled' if raw['enabled'] else 'Disabled') + '\nSources: ' + ', '.join(raw['source_families'])
        summary += '\nSender: ' + (', '.join(raw['from_calls']) or 'Any sender') + '\nAND text matches any: ' + (', '.join(raw['subject_contains']) or 'No text condition')
        summary += '\nDestinations: ' + (', '.join(targets) or 'None') + '\nBehavior: ' + self.automation_copy_mode_combo.currentText()
        changes = raw.get('_reassignments', {})
        if changes:
            summary += '\nReference changes: ' + '; '.join(old + ' → ' + ('Remove' if new == '__remove__' else self._locations_by_id[new].name if new in self._locations_by_id else new) for old,new in changes.items())
        summary += '\nOnly ready destinations can run. Other rule drafts and source files are unchanged.'
        if self._rule_bootstrap():
            summary += f'\nInitializes the station collection with all {len(self._automation_saved_rules)} legacy rules. Every enabled rule below becomes eligible for automatic links after this Save; no other legacy values are edited. Review the full collection:\n' + json.dumps(self._automation_saved_rules, indent=2)
        self._rule_review_request = ('save_rule', dict(rule_id=raw['id'], raw=raw, expected=raw.get('_baseline'), bootstrap=self._rule_bootstrap()))
        self.automation_review_text.setText(summary)
        self.automation_confirm_btn.setText('Save reviewed rule')
        self.automation_review_panel.show()

    def _cancel_rule_review(self):
        self._rule_review_request = None
        self.automation_review_panel.hide()

    def _confirm_rule_review(self):
        if self._rule_review_request is None:
            return
        operation, args = self._rule_review_request
        self._rule_review_request = None
        if operation == 'rebase_rule_draft':
            raw = self._raw_rule_form()
            raw['_baseline'] = args['baseline']
            self._automation_rule_drafts[raw['id']] = raw
            self._pending_rule_draft_ids.add(raw['id'])
            self._flush_rule_drafts()
            self.automation_compare_btn.hide()
            self.automation_review_panel.hide()
            self.automation_status_label.setText('Draft retained against the reviewed saved version. Review & save rule to apply your choices; saving checks that version again.')
            return
        if self._rule_commit_pending:
            return
        self._rule_commit_pending = True
        for button in (self.automation_add_update_btn, self.automation_delete_btn, self.automation_save_btn):
            button.setEnabled(False)
        self._rule_queue.submit(operation, **{key:value for key,value in args.items() if key != 'draft_snapshot'})
        self._rule_commit_draft_snapshot = args.get('draft_snapshot')
        self.automation_review_panel.hide()
        self.automation_status_label.setText('Saving reviewed rule changes in the background… Drafts are retained until success.')

    def _save_staged_automation_rules(self):
        self._flush_rule_drafts()
        self._rule_review_request = ('save_rule_batch', dict(rules=[dict(row) for row in self._automation_rules], expected=[dict(row) for row in getattr(self, '_automation_batch_baseline', self._automation_saved_rules)]))
        self.automation_review_text.setText(f'Replace the explicitly staged collection with {len(self._automation_rules)} rules: ' + ', '.join(str(row.get('name')) for row in self._automation_rules) + '. Unstaged form drafts remain separate.')
        self.automation_confirm_btn.setText('Save reviewed staged rules')
        self.automation_review_panel.show()

    def _discard_current_rule_draft(self):
        self._cancel_rule_review()
        ident = self._automation_form_id
        if not ident or QMessageBox.question(self, 'Discard current draft', 'Discard only this rule draft? Saved configuration and other drafts remain.', QMessageBox.Discard | QMessageBox.Cancel) != QMessageBox.Discard:
            return
        self._rule_draft_timer.stop()
        self._automation_editor_revision += 1
        self._automation_rule_drafts.pop(ident, None)
        self._pending_rule_draft_ids.discard(ident)
        self._rule_queue.submit('discard_rule_draft', rule_id=ident)
        saved = next((row for row in self._automation_saved_rules if row['id'] == ident), None)
        if saved:
            self._apply_rule_form(saved)
        else:
            self._clear_automation_editor()
            self._automation_form_id = ''
        self._refresh_rule_draft_choices()

    def _compare_saved_rule(self):
        workspace = getattr(self, '_rule_conflict_workspace', None)
        if workspace is None:
            return
        raw = self._raw_rule_form()
        latest = next((row for row in workspace['saved'] if row['id'] == raw['id']), None)
        def describe(value):
            if value is None:
                return 'Not saved (or deleted).'
            return json.dumps({key:value[key] for key in ('name','enabled','source_families','from_calls','subject_contains','target_location_ids','copy_mode') if key in value}, indent=2)
        self.automation_review_text.setText('Current saved rule:\n' + describe(latest) + '\nYour draft:\n' + describe(raw) + '\nKeep your draft values and use this saved version as the comparison baseline? This does not apply configuration. Review & save is still required.')
        self._rule_review_request = ('rebase_rule_draft', dict(baseline=latest))
        self.automation_confirm_btn.setText('Keep draft against this version')
        self.automation_review_panel.show()

    @Slot(str, object, object)
    def _rule_workspace_ready(self, operation, request, result):
        if self._catalog_shutdown:
            return
        if operation in {'save_rule','delete_rule','save_rule_batch'}:
            self._rule_commit_pending = False
            for button in (self.automation_add_update_btn, self.automation_delete_btn, self.automation_save_btn):
                button.setEnabled(True)
        if not result.get('ok'):
            if operation != 'save_rule_batch' and result.get('conflict') and result.get('workspace'):
                self._rule_conflict_workspace = result['workspace']
                self.automation_compare_btn.show()
            self.automation_status_label.setText('Rule work retained: ' + result.get('error','Save failed'))
            return
        if operation in {'save_rule','delete_rule','save_rule_batch'}:
            if operation == 'save_rule_batch':
                self._automation_dirty = False
            self._automation_store_workspace = result['workspace']
            self._automation_saved_rules = list(result['workspace']['saved'])
            ident = request.get('rule_id')
            saved = next((row for row in self._automation_saved_rules if row['id'] == ident), None)
            if not self._automation_dirty or ident is None:
                self._automation_rules = [dict(row) for row in self._automation_saved_rules]
            else:
                # Preserve unrelated staged work and original row order.
                found = any(row['id'] == ident for row in self._automation_rules)
                self._automation_rules = [saved if row['id'] == ident else row for row in self._automation_rules if row['id'] != ident or saved is not None]
                if saved is not None and not found:
                    self._automation_rules.append(saved)
            if ident:
                draft = self._automation_rule_drafts.get(ident)
                if draft == request.get('raw') or (operation == 'delete_rule' and draft == getattr(self, '_rule_commit_draft_snapshot', None)):
                    self._automation_rule_drafts.pop(ident, None)
                elif draft is not None and operation in {'save_rule','delete_rule'}:
                    # Input after Save belongs to a newer draft. Rebase only on
                    # our known successful commit, then retain it independently.
                    draft['_baseline'] = saved
                    if operation == 'save_rule':
                        # A completed repair belongs to the saved identity.
                        # Keep newer deliberate choices, but retire unchanged
                        # old aliases so a name-only Save cannot resurrect them.
                        reviewed = request.get('raw', {}).get('_reassignments', {})
                        replacements = draft.get('_reassignments', {})
                        aliases = {old: new for old, new in reviewed.items()
                                   if replacements.get(old) == new}
                        refs = draft.get('_reference_targets', draft.get('target_location_ids', ()))
                        draft['_reference_targets'] = list(dict.fromkeys(
                            aliases.get(key, key) for key in refs
                            if aliases.get(key, key) != '__remove__'))
                        draft['_reassignments'] = {old: new for old, new in replacements.items() if old not in aliases}
                    if self._automation_form_id == ident:
                        self._apply_rule_form(draft)
                    self._pending_rule_draft_ids.add(ident)
                    self._flush_rule_drafts()
            self.automation_compare_btn.hide()
            self._automation_editor_revision += 1
            current_id = self._automation_form_id
            self._populate_automation_rules(select_rule_id=current_id)
            # Table population suppresses selection callbacks. Rehydrate only
            # the committed form, never newer input or another selected rule.
            if current_id and current_id not in self._automation_rule_drafts and (
                current_id == ident or operation == 'save_rule_batch'
            ):
                current_saved = next((row for row in self._automation_saved_rules if row['id'] == current_id), None)
                if current_saved is not None:
                    self._apply_rule_form(current_saved)
                else:
                    self._clear_automation_editor()
            self._refresh_rule_draft_choices()
            self.automation_delete_btn.setEnabled(any(row['id'] == self._automation_form_id for row in self._automation_saved_rules))
            self.automation_status_label.setText('Reviewed rule changes saved. Other drafts remain available.')
            if self._saved_automation_ready(self._automation_saved_rules):
                self.automation_scan_requested.emit()

    def _saved_automation_ready(self, rules: object) -> bool:
        if not self._automation_station_enabled:
            return False
        return any(
            rule.ready_to_apply and any(
                target in self._locations_by_id and self._locations_by_id[target].enabled
                and self._automation_readiness.get(target, "Folder readiness unavailable") == ""
                for target in rule.target_location_ids
            ) for rule in load_bbs_sweeper_rules(rules)
        )

    def _revert_automation_rules(self) -> None:
        self._automation_rules = [dict(rule) for rule in self._automation_saved_rules]
        self._automation_dirty = False
        self._automation_batch_baseline = [dict(row) for row in self._automation_saved_rules]
        self._populate_automation_rules()
        self._clear_automation_editor()
        self.automation_status_label.setText("Reverted unsaved automation rule changes.")

    def _set_location_editor_visible(self, visible: bool) -> None:
        if not visible:
            self.location_editor.setVisible(False)
            self.location_edit_btn.setText("Edit")
            self.location_edit_btn.setAccessibleName("Show location editor")
            location = self._locations_by_id.get(self._editing_location_id or self._selected_location_id)
            if self._location_editor_dirty:
                self._render_location_access_preview()
            elif location is not None:
                self._present_location_access(location)
            return
        location = self._locations_by_id.get(self._selected_location_id)
        if location is None:
            self.location_editor.setVisible(False)
            self.location_edit_btn.blockSignals(True)
            self.location_edit_btn.setChecked(False)
            self.location_edit_btn.blockSignals(False)
            self.location_edit_btn.setText("Edit")
            self.location_edit_btn.setAccessibleName("Show location editor")
            self.location_context_label.setText(
                "Select a saved location to edit it, or choose Add to create a location policy."
            )
            return
        self.location_editor.setVisible(True)
        self.location_edit_btn.setText("Hide")
        self.location_edit_btn.setAccessibleName("Hide location editor")
        self._load_location_editor(location)
        if location is not None:
            self._present_location_access(location)

    def _begin_new_location(self) -> None:
        if self._location_save_thread is not None or self._location_editor_dirty:
            return
        self._location_operation_id = uuid.uuid4().hex
        self._location_attempt_request = None
        self._location_attempt_revision = -1
        self._location_resume_request = None
        self._location_child_auto = True
        if not self.location_edit_btn.isChecked():
            self.location_edit_btn.blockSignals(True)
            self.location_edit_btn.setChecked(True)
            self.location_edit_btn.blockSignals(False)
        self.location_editor.setVisible(True)
        self.location_edit_btn.setText("Hide")
        self.location_edit_btn.setAccessibleName("Hide location editor")
        self._load_location_editor(None)
        self.location_context_label.setText("New location — choose a name, folder and access, then Save location.")
        self.location_access_summary.clear()
        self._location_editor_dirty = True
        self._update_location_edit_controls()
        self.location_name_edit.setFocus(Qt.OtherFocusReason)

    def _cancel_location_edit(self) -> None:
        """Close the progressive editor without changing the selected policy."""

        if self._location_save_thread is not None:
            return
        self.location_policy_picker.hide()
        self._editing_location_id = ""
        self._location_editor_dirty = False
        self._location_resume_request = None
        self._location_attempt_request = None
        self._location_attempt_revision = -1
        self._update_location_edit_controls()
        self.location_edit_btn.setChecked(False)
        self._on_location_selection_changed()
        self.location_editor_status.setText("Editing cancelled. No location policy or source folder was changed.")

    def _populate_parent_choices(self, current_id: str = "") -> None:
        selected_parent = self.location_parent_combo.currentData()
        self.location_parent_combo.blockSignals(True)
        try:
            self.location_parent_combo.clear()
            self.location_parent_combo.addItem("No parent", "")
            for location in sorted(self._locations_by_id.values(), key=lambda item: (item.name.lower(), item.location_id)):
                if location.location_id == current_id:
                    continue
                self.location_parent_combo.addItem(location.name, location.location_id)
            wanted = str(selected_parent or "")
            index = self.location_parent_combo.findData(wanted)
            self.location_parent_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.location_parent_combo.blockSignals(False)

    def _load_location_editor(self, location: BbsLocationRecord | None) -> None:
        self._cancel_location_duration()
        self.location_duration_existing.blockSignals(True)
        self.location_duration_existing.setChecked(False)
        self.location_duration_existing.blockSignals(False)
        self.location_policy_picker.hide()
        self._location_editor_loading = True
        self._location_attempt_request = None
        self._location_attempt_revision = -1
        try:
            self._editing_location_id = location.location_id if location is not None else ""
            self._location_saved_revision = location_revision(location)
            self.location_folder_mode.setVisible(location is None)
            self.location_folder_mode.setCurrentIndex(0 if location is None else 1)
            root = str(getattr(self, "_station_managed_root", "") or "")
            default = self._locations_by_id.get(getattr(self, "_station_default_location_id", DEFAULT_LOCATION_ID))
            parent_folder = str(Path(root) / "locations") if root else ""
            observed = getattr(self, "_default_parent_observation", {}) or {}
            observed_matches = bool(root and observed.get('configured_path') == parent_folder and observed.get('identity'))
            self._location_expected_parent_alias = parent_folder if observed_matches else ''
            if observed_matches:
                parent_folder = observed['path']
            self._location_default_parent_path = parent_folder
            self._location_expected_managed_root = root
            self._location_expected_parent_identity = observed.get('identity', '') if observed_matches else ''
            self.location_folder_parent_edit.setText(parent_folder)
            self.location_folder_child_edit.clear()
            self._populate_parent_choices(self._editing_location_id)
            self.location_name_edit.setText(location.name if location is not None else "")
            self.location_source_edit.setText(location.source_dir if location is not None else "")
            self.location_enabled_chk.setChecked(bool(location.enabled) if location is not None else True)
            self._set_combo_data(self.location_access_combo, location.access_rule if location is not None else "Public")
            metadata = dict(location.metadata or {}) if location is not None else {}
            try:
                self._location_policy_references = policy_refs(metadata)
                self._location_policy_reference_error = ''
            except ValueError as exc:
                self._location_policy_references = []
                self._location_policy_reference_error = str(exc)
            self._populate_named_policy_choices()
            policy_id = str(metadata.get(POLICY_ID) or "")
            if policy_id and self.location_policy_combo.findData(policy_id) < 0:
                self.location_policy_combo.addItem("Assigned policy unavailable — review required", policy_id)
            self._set_combo_data(self.location_policy_combo, policy_id)
            self._location_policy_revision = str(metadata.get(POLICY_REV) or "")
            self._update_policy_choice_chips()
            self.location_policy_code.setChecked("access code" in str(location.access_rule if location else "").lower())
            self.location_inherit_access.setChecked(bool(metadata.get("inherit_global_allowed_callsigns", location is not None)))
            allowed = metadata.get("allowed_callsigns", [])
            self.location_access_editor.set_policy(metadata.get("access_policy_v1"), legacy_callsigns=allowed)
            self.location_code_edit.clear()
            self.location_code_confirm_edit.clear()
            self._set_combo_data(self.location_retention_combo, location.retention_mode if location is not None else "global_default")
            if location is not None:
                self.location_retention_days_spin.setValue(max(1, int(location.retention_days or 0) or 14))
                parent_index = self.location_parent_combo.findData(location.parent_location_id)
                self.location_parent_combo.setCurrentIndex(parent_index if parent_index >= 0 else 0)
            else:
                self.location_retention_days_spin.setValue(14)
                self.location_parent_combo.setCurrentIndex(0)
            self.location_disable_btn.setEnabled(location is not None and bool(location.enabled))
            self.location_editor_status.setText(
                "Editing station-owned location. Existing folders and contents remain in place."
                if location is not None else "New location. Review the full folder path and access, then Save location."
            )
            self._location_editor_dirty = False
            self._update_location_folder_preview()
            self._update_location_retention_days_state()
            self._update_location_access_state()
        finally:
            self._location_editor_loading = False
        self._update_location_edit_controls()

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: object) -> None:
        wanted = str(value or "").strip()
        index = combo.findData(wanted)
        if index < 0 and wanted:
            combo.addItem(_access_text(wanted), wanted)
            index = combo.count() - 1
        combo.setCurrentIndex(index if index >= 0 else 0)

    def _update_location_retention_days_state(self, *_args) -> None:
        expire = str(self.location_retention_combo.currentData() or "") == "expire_after_days"
        self.location_retention_days_spin.setEnabled(expire)
        self.location_retention_days_spin.setToolTip(
            "Number of days before this location's published mappings expire." if expire else "Used only when retention is Expire after days."
        )

    def _update_location_access_state(self, *_args) -> None:
        rule = str(self.location_access_combo.currentData() or "Public")
        callsigns = rule != "Public"
        code = "access code" in rule.lower()
        named = bool(self.location_policy_combo.currentData())
        self.location_access_combo.setEnabled(not named and self._location_save_thread is None)
        self.location_policy_code.setVisible(named)
        callsigns = callsigns and not named
        self.location_callsigns_label.setVisible(callsigns)
        self.location_inherit_access.setVisible(callsigns)
        self.location_access_editor.setVisible(callsigns and not self.location_inherit_access.isChecked())
        self.location_code_label.setVisible(code)
        self.location_code_edit.setVisible(code)
        self.location_code_confirm_edit.setVisible(code)

    def _new_location_id(self, name: str) -> str:
        base = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-") or "location"
        candidate = base
        suffix = 2
        while candidate in self._locations_by_id:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def _save_location(self) -> None:
        if getattr(self.location_access_editor, '_policy_error', ''):
            self.location_editor_status.setText('Saved membership is invalid. Reload or repair it before saving this location.')
            return
        if self.location_access_editor.isVisible() and self.location_access_editor.has_pending_changes:
            self.location_editor_status.setText("Finish lookup selections and Use or Cancel group changes before saving.")
            return
        if self._inline_policy_editor is not None or self._policy_mutation_active or not self.location_policy_picker.isHidden():
            self.location_editor_status.setText('Finish policy editing or apply/cancel the inline selection before saving this location.')
            return
        if self._location_save_thread is not None:
            return
        if self._location_resume_request is not None:
            self._start_location_save(self._location_resume_request)
            return
        if self._location_attempt_request is not None and self._location_attempt_revision == self._location_form_revision:
            self._start_location_save(self._location_attempt_request)
            return
        name = " ".join(self.location_name_edit.text().split())
        if not name:
            self.location_editor_status.setText("Location name is required before saving.")
            self.location_name_edit.setFocus(Qt.OtherFocusReason)
            return
        location_id = self._editing_location_id or self._new_location_id(name)
        existing = self._locations_by_id.get(location_id)
        parent_id = str(self.location_parent_combo.currentData() or "").strip()
        if parent_id == location_id:
            parent_id = ""
        retention_mode = str(self.location_retention_combo.currentData() or "global_default")
        retention_days = self.location_retention_days_spin.value() if retention_mode == "expire_after_days" else 0
        access_rule = str(self.location_access_combo.currentData() or "Public")
        metadata = dict(existing.metadata or {}) if existing is not None else {}
        ident = str(self.location_policy_combo.currentData() or "")
        try:
            metadata = self._location_selection_metadata(metadata)
        except ValueError as exc:
            self.location_editor_status.setText(str(exc))
            return
        metadata["open_rule"] = access_rule
        metadata.setdefault("visibility_rule", "Public")
        metadata.setdefault("list_in_root_menu", True)
        metadata["inherit_global_allowed_callsigns"] = self.location_inherit_access.isChecked()
        metadata["access_policy_v1"] = self.location_access_editor.policy()
        metadata["allowed_callsigns"] = effective_callsigns(metadata["access_policy_v1"])
        try:
            validate_location_access(access_rule, metadata)
        except ValueError as exc:
            self.location_editor_status.setText(str(exc))
            return
        code_text = self.location_code_edit.text()
        confirm_text = self.location_code_confirm_edit.text()
        needs_code = "access code" in access_rule.lower()
        has_saved_code = bool(metadata.get("access_code_hash") and metadata.get("access_code_salt"))
        if code_text or confirm_text:
            if code_text != confirm_text:
                self.location_editor_status.setText("The access code and confirmation do not match.")
                return
            metadata.update(hash_access_code(code_text))
            has_saved_code = True
        if needs_code and not has_saved_code:
            self.location_editor_status.setText("Enter and confirm an access code for this location.")
            return
        mode = "catalog" if existing is not None else self.location_folder_mode.currentData()
        values = dict(location_id=location_id, name=name, source_dir=self.location_source_edit.text().strip(),
            enabled=bool(self.location_enabled_chk.isChecked()), parent_location_id=parent_id,
            access_rule=access_rule, retention_mode=retention_mode, retention_days=retention_days, metadata=metadata)
        self._location_operation_id = uuid.uuid4().hex
        request = dict(operation_id=self._location_operation_id, mode=mode,
            expected_revision=getattr(self, "_location_saved_revision", ""), values=values,
            parent_folder=self.location_folder_parent_edit.text().strip(), child_name=self.location_folder_child_edit.text())
        root = str(getattr(self, "_location_expected_managed_root", "") or "")
        if mode == "create" and request['parent_folder'] == getattr(self, '_location_default_parent_path', ''):
            if root:
                request['expected_managed_root'] = root
            identity = getattr(self, '_location_expected_parent_identity', '')
            if identity:
                request['expected_parent_identity'] = identity
                request['expected_parent_alias'] = getattr(self, '_location_expected_parent_alias', '')
        changed_duration = existing is not None and (existing.retention_mode, existing.retention_days) != (retention_mode, retention_days)
        if changed_duration or (existing is not None and self.location_duration_existing.isChecked()):
            request['preview_duration'] = True
            request['apply_existing_duration'] = self.location_duration_existing.isChecked()
            request['form_revision'] = self._location_form_revision
        self._location_attempt_request = request
        self._location_attempt_revision = self._location_form_revision
        self._start_location_save(request)

    def _start_location_save(self, request):
        self._catalog_generation += 1  # reject an older in-flight catalog result
        self._location_editor_dirty = True
        thread = QThread(self)
        worker = _BbsLocationSaveWorker(bbs_library_db_path_from_settings(self.settings), request)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_location_saved)
        worker.failed.connect(self._on_location_save_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_location_save_thread_finished)
        self._location_save_thread = thread
        self._location_save_worker = worker
        self.location_editor_status.setText("Saving location… Your form is retained while the folder and catalog are checked.")
        self._update_location_edit_controls()
        thread.start()

    def _on_location_saved(self, result):
        if self._catalog_shutdown:
            return
        if isinstance(result, dict) and 'duration_preview' in result:
            request = result['request']
            if request.get('form_revision') != self._location_form_revision:
                self.location_editor_status.setText('Location draft changed while preparing duration effects. Review again.')
                return
            plan = result['duration_preview']
            request = dict(request)
            request.pop('preview_duration', None)
            request['duration_review'] = plan
            self._duration_review_request = request
            names = {row.artifact_id: row.display_name for row in self._catalog_rows}
            text = ('No automatic expiry' if not plan['days'] else f"{plan['days']} days") + '. '
            if plan['apply_existing']:
                effects = plan['effects']
                text += f"{len(effects)} current publications reviewed. {plan['immediately_due']} will expire immediately and be withdrawn from this location. "
                text += '\n'.join(f"{names.get(row['artifact_id'], 'Original')}: {row['before'] or 'No expiry'} → {row['after'] or 'No expiry'}" for row in effects[:20])
                if len(effects) > 20:
                    text += f"\nAnd {len(effects)-20} more publications with recorded clocks."
                if plan['excluded']:
                    text += f"\n{len(plan['excluded'])} older publications keep their expiry because their publication start is unknown. Republish them explicitly to start a new duration."
            else:
                text += 'Existing publications keep their expiry; future publications and republications use this duration.'
            text += '\nKeep overrides, other locations and original files remain unchanged.'
            self.location_duration_effects.setText(text)
            self.location_duration_review.show()
            self.location_editor_status.setText('Review expiration effects, then Save reviewed location.')
            return
        self._cancel_location_duration()
        self._selected_location_id = result.location_id
        self._editing_location_id = result.location_id
        self._location_editor_dirty = False
        self._location_resume_request = None
        self._location_attempt_request = None
        self._location_attempt_revision = -1
        self._pending_location_status = f"Saved {result.name}. " + (f"Folder created: {result.folder}" if result.created else "Existing folders and contents were not changed.")
        self.location_editor_status.setText(self._pending_location_status)

    def _cancel_location_duration(self):
        self._duration_review_request = None
        self.location_duration_review.hide()

    def _confirm_location_duration(self):
        request = self._duration_review_request
        if request is None or self._location_save_thread is not None:
            return
        if request.get('form_revision') != self._location_form_revision:
            self._cancel_location_duration()
            return
        self._duration_review_request = None
        self.location_duration_review.hide()
        self._location_attempt_request = request
        self._start_location_save(request)

    def _on_location_save_failed(self, detail):
        if not self._catalog_shutdown:
            self._pending_location_status = "Location was not saved: " + detail
            if self._location_attempt_request and self._location_attempt_request.get('duration_review'):
                self._location_attempt_request = None
                self._location_attempt_revision = -1
                self._cancel_location_duration()
            self.location_editor_status.setText(self._pending_location_status)

    @Slot()
    def _on_location_save_thread_finished(self):
        if not self._bbs_thread_ready_to_release("_location_save_thread", self._on_location_save_thread_finished):
            return
        self._location_save_thread = None
        self._location_save_worker = None
        if not self._catalog_shutdown:
            self._update_location_edit_controls()
            self.refresh_catalog()

    def _mark_location_dirty(self, *_args):
        if self._location_editor_loading:
            return
        self._location_editor_dirty = True
        self._cancel_location_duration()
        self._location_form_revision += 1
        self._update_location_edit_controls()
        self._render_location_access_preview()

    def _render_location_access_preview(self):
        if getattr(self.location_access_editor, '_policy_error', ''):
            self.location_editor_status.setText('Saved membership is invalid and retained unchanged. Access preview is unavailable.')
            return
        existing = self._locations_by_id.get(self._editing_location_id)
        if existing is None and not self.location_editor.isHidden():
            existing = BbsLocationRecord(location_id="__new_location__", name="", source_dir="", enabled=True)
        if existing is not None:
            metadata = dict(existing.metadata or {})
            metadata.update(inherit_global_allowed_callsigns=self.location_inherit_access.isChecked(),
                            access_policy_v1=self.location_access_editor.policy(),
                            allowed_callsigns=effective_callsigns(self.location_access_editor.policy()))
            ident = str(self.location_policy_combo.currentData() or "")
            try:
                metadata = self._location_selection_metadata(metadata)
            except ValueError as exc:
                self.location_editor_status.setText(str(exc))
                return
            proposed = replace(existing, name=self.location_name_edit.text(),
                               enabled=self.location_enabled_chk.isChecked(),
                               access_rule=str(self.location_access_combo.currentData() or "Public"), metadata=metadata)
            self.location_access_summary.setText(self._location_access_description(proposed, draft=True))
            self._present_location_access(proposed, draft=True)

    def _update_location_edit_controls(self):
        # Resolve visibility before evaluating pending lookup Save gates.
        self._update_location_access_state()
        busy = self._location_save_thread is not None or self._policy_mutation_active
        picking = not self.location_policy_picker.isHidden()
        locked = busy or self._location_editor_dirty or picking or self._inline_policy_editor is not None
        self._location_read_summary.setVisible(not picking and self._inline_policy_editor is None)
        self._retained_location_draft.setVisible(self._inline_policy_editor is not None and self._location_editor_dirty)
        self.location_tree.setEnabled(not locked)
        self.location_compact_selector.setEnabled(not locked)
        self.location_add_btn.setEnabled(not locked)
        self.location_edit_btn.setEnabled(not locked)
        self.location_resume_btn.setEnabled(not locked)
        self.location_more_btn.setEnabled(not locked)
        self.location_resume_combo.setEnabled(not locked)
        for widget in (self.location_name_edit, self.location_folder_mode, self.location_create_panel,
                       self.location_source_edit, self.location_source_browse, self.location_parent_combo,
                       self.location_policy_combo, self.location_policy_choose, self.location_policy_code, self.location_policy_manage, self.location_access_combo, self.location_inherit_access, self.location_access_editor, self.location_code_edit,
                       self.location_code_confirm_edit, self.location_retention_combo,
                       self.location_retention_days_spin, self.location_enabled_chk):
            widget.setEnabled(not busy and self._location_resume_request is None)
        new_index = self.location_compact_selector.findData('__new_location__')
        self.location_compact_selector.blockSignals(True)
        if self._location_editor_dirty and not self._editing_location_id:
            if new_index < 0:
                self.location_compact_selector.addItem('New location (not saved)', '__new_location__')
                new_index = self.location_compact_selector.count() - 1
            self.location_compact_selector.setCurrentIndex(new_index)
        elif new_index >= 0:
            self.location_compact_selector.removeItem(new_index)
        self.location_compact_selector.blockSignals(False)
        self.location_save_btn.setEnabled(not busy and not picking and self._inline_policy_editor is None and (self.location_access_editor.isHidden() or not self.location_access_editor.has_pending_changes))
        self.location_policy_choose.setEnabled(not busy and self._inline_policy_editor is None)
        self.location_assign_policies_btn.setEnabled(not busy and not picking and bool(self._selected_location_id))
        self.location_policy_manage.setEnabled(not busy and not picking)
        self.location_policy_picker.setEnabled(not busy)
        self.location_cancel_btn.setEnabled(not busy)
        self.location_disable_btn.setEnabled(not busy and bool(self._editing_location_id))
        self._update_location_retention_days_state()
        if busy or self._location_resume_request is not None:
            self.location_retention_days_spin.setEnabled(False)

    def _location_name_changed(self, text):
        if not self._location_editor_loading and not self._editing_location_id and self._location_child_auto:
            self.location_folder_child_edit.setText(suggested_folder_name(text))

    def _location_child_edited(self, _text):
        self._location_child_auto = False

    def _update_location_folder_preview(self, *_args):
        create = not self._editing_location_id and self.location_folder_mode.currentData() == "create"
        self.location_create_panel.setVisible(create)
        self.location_source_edit.setReadOnly(create)
        self.location_source_browse.setVisible(not create)
        self.location_path_label.setText("Folder to create on Save" if create else "Existing source folder")
        self.location_folder_hint.setText("Only Save location creates this folder. Choose an existing parent folder." if create else "Existing files stay in place. Saving does not scan, move or delete them.")
        if create:
            parent = self.location_folder_parent_edit.text().strip()
            child = self.location_folder_child_edit.text()
            self.location_source_edit.setText(str(Path(parent) / child) if parent and child else "")
        self.location_source_edit.setToolTip(self.location_source_edit.text())

    def _browse_location_parent(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose parent folder", self.location_folder_parent_edit.text())
        if folder:
            self.location_folder_parent_edit.setText(folder)

    def _browse_location_source(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose existing source folder", self.location_source_edit.text())
        if folder:
            self.location_source_edit.setText(folder)

    def _more_location_operations(self):
        if self._location_editor_dirty or self._location_save_thread is not None:
            return
        offset = self._location_operation_offset + 50
        self._location_operation_offset = offset if offset < self._location_operation_total else 0
        self.refresh_catalog()

    def _resume_location_operation(self):
        operation = self.location_resume_combo.currentData()
        if not isinstance(operation, dict) or self._location_editor_dirty or self._location_save_thread is not None:
            return
        request = operation['request']
        self._begin_new_location()
        self._load_location_editor(BbsLocationRecord(**request['values']))
        self._editing_location_id = ""
        self._location_resume_request = request
        self._location_editor_dirty = True
        self.location_folder_mode.setVisible(True)
        self._set_combo_data(self.location_folder_mode, request['mode'])
        self.location_folder_parent_edit.setText(request.get('parent_folder', ''))
        self.location_folder_child_edit.setText(request.get('child_name', ''))
        self.location_source_edit.setText(operation['folder'])
        self._update_location_folder_preview()
        self._update_location_edit_controls()
        self.location_editor_status.setText("Review these saved options, then Save location to resume or confirm this operation. Cancel changes no folders. " + str(operation.get('detail', '')))

    def _disable_location(self) -> None:
        location = self._locations_by_id.get(self._editing_location_id or self._selected_location_id)
        if location is None:
            self.location_editor_status.setText("Select a saved location before disabling it.")
            return
        try:
            with connect_sqlite(bbs_library_db_path_from_settings(self.settings)) as conn:
                with conn:
                    upsert_bbs_location(
                        conn,
                        location_id=location.location_id,
                        name=location.name,
                        source_dir=location.source_dir,
                        enabled=False,
                        parent_location_id=location.parent_location_id,
                        access_rule=location.access_rule,
                        retention_mode=location.retention_mode,
                        retention_days=location.retention_days,
                        metadata=location.metadata,
                    )
        except Exception as exc:
            self.location_editor_status.setText(f"Location was not disabled: {exc}")
            return
        self._selected_location_id = location.location_id
        self._pending_location_status = (
            f"Disabled {location.name}. It remains visible for review; no rows, source files, or folders were deleted."
        )
        self.location_editor_status.setText(self._pending_location_status)
        self.refresh_catalog()

    def set_tab_active(self, active: bool) -> None:
        if active:
            self.refresh_catalog()

    def _bbs_thread_ready_to_release(self, attribute, retry) -> bool:
        thread = getattr(self, attribute)
        if thread is None:
            return False
        # finished/isRunning do not prove native deferred deletion has ended.
        # Keep the QObject wrapper alive until wait confirms the OS thread exit.
        if not thread.wait(0):
            QTimer.singleShot(5, self, lambda expected=thread: retry() if getattr(self, attribute) is expected else None)
            return False
        thread.deleteLater()
        return True

    def _open_file_review(self):
        existing = getattr(self, '_file_review_dialog', None)
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        from freqinout.gui.bbs_file_review import BbsFileReviewDialog
        scopes = [(f'location:{key}', f'Location · {location.name}') for key,location in self._locations_by_id.items()]
        scopes.extend((f'radio:{key}', f'Live BBS · {profile.get("name") or key}') for key,profile in self._radio_profiles_by_id.items())
        dialog = BbsFileReviewDialog(bbs_library_db_path_from_settings(self.settings), self, scope_options=scopes)
        dialog.publication_changed.connect(self._on_file_review_publication_changed)
        self._file_review_dialog = dialog
        dialog.finished.connect(lambda: setattr(self, "_file_review_dialog", None))
        dialog.show()

    def shutdown(self) -> None:
        self._library_query_timer.stop()
        """Drain or retain worker wrappers until their native owner has exited."""
        if not self._catalog_shutdown:
            self._flush_rule_drafts()
            self._rule_queue.close()
        self._catalog_shutdown = True
        dialog = getattr(self, "_file_review_dialog", None)
        if dialog is not None:
            dialog.shutdown()
        self._catalog_refresh_pending = False
        for prefix in ("catalog", "initialization", "location_save", "automation_retry", "publication"):
            thread_attribute, worker_attribute = "_" + prefix + "_thread", "_" + prefix + "_worker"
            thread, worker = getattr(self, thread_attribute), getattr(self, worker_attribute)
            if isinstance(thread, QThread):
                thread.requestInterruption()
                thread.quit()
                if thread.wait(1000):
                    thread.deleteLater()
                else:
                    thread.setParent(None)
                    job_id = id(thread)
                    _DETACHED_BBS_CATALOG_JOBS[job_id] = (thread, worker)
                    # finished may already have emitted while native cleanup
                    # still owns the worker. Start retirement independently.
                    QTimer.singleShot(0, QApplication.instance(), lambda ident=job_id: _release_detached_bbs_catalog_job(ident))
            setattr(self, worker_attribute, None)
            setattr(self, thread_attribute, None)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def _fit_access_and_filter_controls(self):
        """Keep text actions and the complete filter label at app text size."""
        for name in ('location_edit_btn', 'location_policy_choose', 'location_policy_manage',
                     'location_named_manage_btn', 'location_assign_policies_btn',
                     'location_manage_access_btn', 'location_varac_settings_btn',
                     'location_details_toggle'):
            button = getattr(self, name, None)
            if button is not None:
                fit_text_action_button(button)
        combo = getattr(self, 'artifact_filter_combo', None)
        if combo is not None and combo.count():
            combo.setMinimumWidth(max(control_width_for_text(combo, combo.itemText(index))
                                      for index in range(combo.count())))

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            if hasattr(self, "helper_memberships_scroll"):
                self._fit_helper_geometry()
            for chip_layout in (
                getattr(self, "publishing_chips_layout", None),
                getattr(self, "visitor_chips_layout", None),
            ):
                if chip_layout is not None:
                    self._fit_chip_strip(chip_layout)
            self._apply_responsive_layout(force=True)
            self._fit_access_and_filter_controls()

    def _responsive_viewport(self) -> tuple[int, int, int]:
        """Return the actual tab viewport and current text height, not window size."""

        viewport = self.service_tabs.contentsRect()
        width = int(viewport.width() or self.contentsRect().width() or self.width() or 0)
        height = int(viewport.height() or self.contentsRect().height() or self.height() or 0)
        line_height = max(1, int(self.fontMetrics().lineSpacing() or self.fontMetrics().height() or 1))
        return width, height, line_height

    def _apply_responsive_layout(self, *, force: bool = False) -> None:
        """Arrange controls only; resize must never refresh the catalog or folders."""

        width, height, line_height = self._responsive_viewport()
        compact = (
            width < max(840, line_height * 54)
            # A 720px application window leaves roughly 630px for these tabs
            # after the station shell and BBS header.  It needs the compact,
            # single-detail layout even at ordinary text size.
            or height < max(700, line_height * 40)
        )
        signature = (width, height, line_height)
        if not force and compact == self._compact_layout and signature == self._responsive_signature:
            return
        self._responsive_signature = signature
        self._compact_layout = compact
        self.automation_workspace_layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self.splitter.setOrientation(Qt.Vertical if compact else Qt.Horizontal)
        self.location_compact_selector.setVisible(compact)
        self.location_tree.setVisible(not compact)
        self.location_context_title.setVisible(not compact)
        if compact:
            self.splitter.setSizes([self.location_tree_panel.sizeHint().height(), max(1, self.splitter.height())])
        else:
            self.splitter.setSizes([self.fontMetrics().horizontalAdvance("M") * 26, max(1, self.splitter.width())])
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        for button in (
            self.apply_changes_btn,
            self.revert_changes_btn,
            self.remove_from_bbs_btn,
            self.keep_in_bbs_btn,
            self.republish_btn,
        ):
            self.publication_actions.removeWidget(button)
        if compact:
            self.publication_actions.addWidget(self.apply_changes_btn, 0, 0)
            self.publication_actions.addWidget(self.revert_changes_btn, 0, 1)
            self.publication_actions.addWidget(self.remove_from_bbs_btn, 1, 0)
            self.publication_actions.addWidget(self.keep_in_bbs_btn, 1, 1)
            self.publication_actions.addWidget(self.republish_btn, 1, 2, alignment=Qt.AlignLeft)
        else:
            self.publication_actions.addWidget(self.apply_changes_btn, 0, 0)
            self.publication_actions.addWidget(self.revert_changes_btn, 0, 1)
            self.publication_actions.addWidget(self.remove_from_bbs_btn, 0, 3)
            self.publication_actions.addWidget(self.keep_in_bbs_btn, 0, 4)
            self.publication_actions.addWidget(self.republish_btn, 0, 5, alignment=Qt.AlignLeft)
        self.detail_toggle_btn.setVisible(compact)
        self._update_detail_visibility()

    def _update_detail_visibility(self, *_args) -> None:
        visible = not self._compact_layout or self.detail_toggle_btn.isChecked()
        self.detail_group.setVisible(visible)
        self.detail_toggle_btn.setText("Hide Details" if visible and self._compact_layout else "Details")
        self.detail_toggle_btn.setAccessibleName(
            "Hide artifact details" if visible and self._compact_layout else "Show artifact details"
        )

    def refresh_catalog(self) -> None:
        """Request one bounded snapshot; presentation remains cache-only."""
        self._library_query_timer.stop()

        if self._catalog_shutdown:
            return
        self._catalog_generation += 1
        # A stopped thread still owns its queued finished cleanup. Starting a
        # replacement early lets that old callback clear the new owner's handle.
        if self._catalog_thread is not None:
            self._catalog_refresh_pending = True
            return
        generation = self._catalog_generation
        self._catalog_refresh_pending = False
        if self._catalog_rows or self._locations_by_id:
            self.summary_label.setText("Refreshing Managed BBS catalog… Current results remain available.")
        else:
            self.summary_label.setText("Loading Managed BBS catalog…")
        thread = QThread(self)
        worker = _BbsCatalogWorker(generation, bbs_library_db_path_from_settings(self.settings),
                                   automation_editor_revision=self._automation_editor_revision,
                                   location_operation_offset=self._location_operation_offset,
                                   library_query=self._library_query())
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_catalog_snapshot)
        worker.failed.connect(self._on_catalog_failure)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_catalog_thread_finished)
        self._catalog_thread = thread
        self._catalog_worker = worker
        thread.start()

    def _on_catalog_snapshot(self, generation: int, snapshot: object) -> None:
        if self._catalog_shutdown or generation != self._catalog_generation:
            return
        if not isinstance(snapshot, _BbsCatalogSnapshot):
            self._on_catalog_failure(generation, "Catalog loader returned an invalid snapshot.")
            return
        self._catalog_rows = snapshot.artifact_rows
        self._library_total = snapshot.library_total
        self._helper_catalog_rows = snapshot.helper_rows
        self._current_helpers = snapshot.current_helpers
        self._station_retention_days = snapshot.default_retention_days
        current_radio = self.current_helpers_radio.currentData()
        self.current_helpers_radio.blockSignals(True)
        self.current_helpers_radio.clear()
        for record in self._current_helpers:
            self.current_helpers_radio.addItem(record['name'], record['radio_id'])
        self.current_helpers_radio.setCurrentIndex(max(0, self.current_helpers_radio.findData(current_radio)))
        self.current_helpers_radio.blockSignals(False)
        self._render_current_helpers()
        self._publication_refresh_pending = False
        self._default_parent_observation = snapshot.location_parent_observation or {}
        self._pending_location_operations = snapshot.pending_locations
        self._location_operation_total = snapshot.location_operation_total
        self.location_more_btn.setVisible(snapshot.location_operation_total > 50 or self._location_operation_offset > 0)
        self.location_more_btn.setText("Older saves" if self._location_operation_offset + 50 < snapshot.location_operation_total else "Newest saves")
        self.location_resume_combo.setToolTip(f"Showing {self._location_operation_offset + 1}–{self._location_operation_offset + len(snapshot.pending_locations)} of {snapshot.location_operation_total} saves. Unfinished saves appear first.")
        selected_operation = self.location_resume_combo.currentData()
        selected_id = selected_operation.get('operation_id') if isinstance(selected_operation, dict) else ''
        self.location_resume_combo.clear()
        for operation in snapshot.pending_locations:
            self.location_resume_combo.addItem(("Saved · " if operation.get('state') == 'committed' else "Unfinished · ") + str(operation['request']['values']['name']) + " · " + operation['folder'], operation)
            if operation['operation_id'] == selected_id:
                self.location_resume_combo.setCurrentIndex(self.location_resume_combo.count() - 1)
        self.location_resume_combo.setVisible(bool(snapshot.pending_locations))
        self.location_resume_btn.setVisible(bool(snapshot.pending_locations))
        publish = getattr(self.settings, 'publish_station_bbs_catalog', None)
        if callable(publish):
            publish(snapshot.station_catalog)
        self.catalog_published.emit(snapshot.station_catalog)
        self._station_managed_root = snapshot.managed_root
        self._station_default_location_id = snapshot.default_location_id or DEFAULT_LOCATION_ID
        self._locations_by_id = {location.location_id: location for location in snapshot.locations}
        self._publication_fingerprints = dict(snapshot.publication_fingerprints)
        # A page boundary is not a publication change. Off-page staged choices
        # retain their captured baseline; the write worker checks every one.
        self._publication_review_conflicts.update(key for key in self._pending_publication
            if key[0] in self._publication_fingerprints and
            self._staged_publication_baselines.get(key[0]) != self._publication_fingerprints[key[0]])
        self._set_publication_status()
        self._refresh_radio_services(snapshot.profiles)
        self.library_filters.set_context(snapshot.profiles, snapshot.locations)
        self._library_snapshot_query = self._library_query()
        if self._pending_radio_status:
            self.radio_service_status.setText(self._pending_radio_status)
            self._pending_radio_status = ""
        locations = list(snapshot.locations)
        selected = self._selected_location_id
        self._locations_by_id = {location.location_id: location for location in locations}
        self._automation_readiness = dict(snapshot.automation_readiness)
        self._automation_station_enabled = not isinstance(snapshot.station_catalog, Mapping) or bool(snapshot.station_catalog.get("enabled", True))
        self._station_allowed_callsigns = set(snapshot.allowed_callsigns)
        self._station_managed_root = snapshot.managed_root
        self._station_limit_access_enabled = snapshot.limit_access_enabled
        self._access_summary_controller.invalidate()
        self._station_access_policy = snapshot.station_access_policy
        self._station_admission_known = snapshot.station_admission_known
        self._varac_node_ids = snapshot.varac_node_ids
        self._named_policies = {r["id"]: r for r in snapshot.named_policies}
        self._named_policies_error = snapshot.named_policies_error
        self._named_policy_errors = dict(snapshot.named_policy_errors)
        self._populate_named_policy_choices()
        if selected and selected not in self._locations_by_id:
            selected = ""
        if not selected and locations:
            configured_default = snapshot.default_location_id
            selected = configured_default if configured_default in self._locations_by_id else next(
                (location.location_id for location in locations if location.enabled),
                locations[0].location_id,
            )
        self._selected_location_id = selected
        enabled_ids = {location.location_id for location in locations if location.enabled}
        if self._publishing_location_id and self._publishing_location_id not in enabled_ids:
            self._publishing_location_id = ""
        self._populate_locations(locations)
        if not self._automation_scan_busy and self._automation_retry_thread is None:
            self.automation_observation_label.setText(snapshot.automation_status or "No automatic placement activity recorded.")
        stale_automation = snapshot.automation_editor_revision != self._automation_editor_revision
        if self._automation_retry_thread is not None or stale_automation:
            pass
        else:
            self._automation_store_workspace = dict(snapshot.automation_workspace or {})
            for ident, raw in self._automation_store_workspace.get('drafts', {}).items():
                self._automation_rule_drafts.setdefault(ident, raw)
            normalized_rules = bbs_sweeper_rules_to_data(
                load_bbs_sweeper_rules(list(snapshot.sweeper_rules))
            )
            if self._automation_store_workspace.get('initialized'):
                normalized_rules = list(self._automation_store_workspace['saved'])
            else:
                normalized_rules = list(self._automation_store_workspace.get('legacy_rules', normalized_rules))
            self._automation_saved_rules = [dict(rule) for rule in normalized_rules]
            if not self._automation_dirty:
                self._automation_rules = [dict(rule) for rule in normalized_rules]
            self._populate_automation_rules(select_rule_id=self._automation_form_id)
            current = self._automation_rule_drafts.get(self._automation_form_id)
            if current is None:
                current = next((row for row in self._automation_rules if row['id'] == self._automation_form_id), None)
            if current is not None:
                self._apply_rule_form(current)
            elif not self._automation_form_id:
                self._clear_automation_editor()
                self.automation_status_label.setText(f'{len(normalized_rules)} saved rules · {len(self._automation_rule_drafts)} retained drafts.')
            self._refresh_rule_draft_choices()
        self._on_location_selection_changed(update_publishing=False)
        self._update_location_edit_controls()
        self._refresh_visitor_preview()
        if not self._automation_scan_busy and self._saved_automation_ready(self._automation_saved_rules if stale_automation else list(snapshot.sweeper_rules)):
            self.automation_scan_requested.emit()
        if self._pending_location_status:
            self.location_editor_status.setText(self._pending_location_status)
            self._pending_location_status = ""
        if self._pending_publication_status:
            self._set_publication_status(self._pending_publication_status)
            self._pending_publication_status = ""

    def _on_catalog_failure(self, generation: int, detail: str) -> None:
        if self._catalog_shutdown or generation != self._catalog_generation:
            return
        has_current = bool(self._locations_by_id or self._catalog_rows or self._radio_profiles_by_id)
        if not has_current:
            self._populate_locations([])
            self._populate_artifacts([])
            self._populate_helpers([])
            self._populate_visitor_preview([])
        suffix = " Current results remain available." if has_current else " You can continue using other BBS controls and retry Refresh."
        self.summary_label.setText(f"Managed BBS catalog is unavailable: {detail}.{suffix}")
        if self._publication_refresh_pending:
            self._set_publication_status("Publication was saved, but its refreshed view is unavailable. Use Refresh before another publication change.")

    @Slot()
    def _on_catalog_thread_finished(self) -> None:
        if not self._bbs_thread_ready_to_release("_catalog_thread", self._on_catalog_thread_finished):
            return
        self._catalog_thread = None
        self._catalog_worker = None
        if self._catalog_shutdown:
            return
        if self._catalog_refresh_pending:
            pending = self._catalog_refresh_pending
            self._catalog_refresh_pending = False
            # A stale generation necessarily needs its newest replacement.
            if pending:
                self.refresh_catalog()

    def _visitor_projection(self, location):
        from freqinout.core.bbs_visitor_preview import project_visitor_location
        profile = self._radio_profiles_by_id.get(self.radio_service_selector.currentData(), {})
        return project_visitor_location(location, sender=self.visitor_callsign_edit.text(),
            default_location_id=getattr(self, '_station_default_location_id', DEFAULT_LOCATION_ID),
            global_allowed_callsigns=tuple(self._station_allowed_callsigns),
            limit_access_enabled=self._station_limit_access_enabled,
            admission_known=self._station_admission_known,
            global_code_policy=str(profile.get('varac_bbs_vault_global_code_policy') or 'Allow public locations'),
            blocked=location.location_id in self._named_policy_errors)

    def _refresh_visitor_preview(self, *_args) -> None:
        from freqinout.core.varac_bbs_vault import _sender_globally_allowed
        sender = self.visitor_callsign_edit.text().strip()
        self.visitor_admission_label.setText('Enter a callsign to check visitor entry; directory listing alone does not grant access.' if not sender else
            'BBS admission has not been checked. File titles are withheld.' if not self._station_admission_known else
            'Visitor is admitted by the saved BBS access policy. Location restrictions and codes still apply.' if _sender_globally_allowed(sender, global_allowed_callsigns=tuple(self._station_allowed_callsigns), limit_access_enabled=self._station_limit_access_enabled) else
            'Visitor is denied by the saved BBS access policy. File titles are withheld.')
        locations = [row for row in self._locations_by_id.values() if self._visitor_can_see_location(row)]
        if self._visitor_location_id not in {location.location_id for location in locations}:
            self._visitor_location_id = ""
        self._add_location_chips(
            self.visitor_chips_layout,
            locations,
            selected_id=self._visitor_location_id,
            on_select=self._on_visitor_location_selected,
            include_all=True,
            accessible_prefix="Visitor preview location",
        )
        self._populate_visitor_preview(locations)
        self.visitor_access_table.setRowCount(len(locations))
        projections = {location.location_id:self._visitor_projection(location) for location in locations}
        for index, location in enumerate(locations):
            projection = projections[location.location_id]
            for col, text in enumerate((location.name, projection['directory'], projection['entry'],
                    'Catalogue preview only' if projection['can_preview'] else 'File titles withheld')):
                self.visitor_access_table.setItem(index, col, QTableWidgetItem(text))
        rows = self._catalog_rows
        visible_ids = {location.location_id for location in locations}
        visible_rows = [
            row for row in rows
            if row.published
            and row.location_id in visible_ids
            and projections[row.location_id]['can_preview']
            and (not self._visitor_location_id or row.location_id == self._visitor_location_id)
            and not is_fio_bbs_helper_file_name(row.display_name or row.source_path)
        ][:MAX_ARTIFACT_ROWS]
        self.visitor_artifact_table.setRowCount(len(visible_rows))
        for index, row in enumerate(visible_rows):
            location = self._locations_by_id.get(row.location_id)
            values = (
                row.display_name or row.artifact_id,
                row.location_name or (location.name if location else "Unknown location"),
                _access_text(location.access_rule if location else "public"),
                _health_text(row),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                item.setToolTip("Read-only visitor preview")
                self.visitor_artifact_table.setItem(index, column, item)
        suffix = " (first 200)" if len(visible_rows) >= MAX_ARTIFACT_ROWS else ""
        listed_count = sum(value['listed'] for value in projections.values())
        diagnostics = len(locations) - listed_count
        self.visitor_preview_status.setText(
            f"{listed_count} directory locations" + (f" · {diagnostics} unlisted diagnostic rows" if diagnostics else '') + '; '
            f"{len(visible_rows)} permitted catalogue file{'s' if len(visible_rows) != 1 else ''}{suffix}. Saved policy only; live serving is unverified."
        )

    def _visitor_can_see_location(self, location: BbsLocationRecord) -> bool:
        return self._visitor_projection(location)['listed'] or (
            self.visitor_show_direct.isChecked() and location.enabled)

    def _populate_locations(self, locations: Iterable[BbsLocationRecord]) -> None:
        location_rows = list(locations)
        locations_by_id = {location.location_id: location for location in location_rows}

        def _selector_label(location: BbsLocationRecord) -> str:
            ancestors: list[str] = []
            parent_id = location.parent_location_id
            seen = {location.location_id}
            while parent_id and parent_id not in seen:
                seen.add(parent_id)
                parent = locations_by_id.get(parent_id)
                if parent is None:
                    break
                ancestors.append(parent.name)
                parent_id = parent.parent_location_id
            hierarchy = " / ".join(reversed(ancestors + [location.name]))
            return f"{hierarchy}{' · Disabled' if not location.enabled else ''}"

        self.location_compact_selector.blockSignals(True)
        self.location_tree.blockSignals(True)
        try:
            self.location_compact_selector.clear()
            self.location_compact_selector.addItem("Managed BBS Library", "")
            for location in location_rows:
                self.location_compact_selector.addItem(_selector_label(location), location.location_id)
            self.location_tree.clear()
            root = QTreeWidgetItem(["Managed BBS Library"])
            root.setData(0, _LOCATION_ID_ROLE, "")
            root.setToolTip(0, "All catalog artifacts with an existing Managed BBS membership.")
            self.location_tree.addTopLevelItem(root)
            parents: dict[str, QTreeWidgetItem] = {"": root}
            unresolved = location_rows
            while unresolved:
                deferred: list[BbsLocationRecord] = []
                progressed = False
                for location in unresolved:
                    parent = parents.get(location.parent_location_id) or root
                    if location.parent_location_id and location.parent_location_id not in parents:
                        deferred.append(location)
                        continue
                    label = location.name
                    if not location.enabled:
                        label += " · Disabled"
                    item = QTreeWidgetItem([label])
                    item.setData(0, _LOCATION_ID_ROLE, location.location_id)
                    item.setToolTip(
                        0,
                        f"Location: {location.name}\nAccess: {_access_text(location.access_rule)}\n"
                        f"Retention: {_retention_text(location.retention_mode, location.retention_days)}\n"
                        f"Source: {location.source_dir or 'Not configured'}",
                    )
                    parent.addChild(item)
                    parents[location.location_id] = item
                    progressed = True
                if not deferred or not progressed:
                    for location in deferred:
                        parent = root
                        label = f"{location.name}{' · Disabled' if not location.enabled else ''}"
                        item = QTreeWidgetItem([label])
                        item.setData(0, _LOCATION_ID_ROLE, location.location_id)
                        item.setToolTip(
                            0,
                            f"Location: {location.name}\nAccess: {_access_text(location.access_rule)}\n"
                            f"Retention: {_retention_text(location.retention_mode, location.retention_days)}\n"
                            f"Source: {location.source_dir or 'Not configured'}",
                        )
                        parent.addChild(item)
                        parents[location.location_id] = item
                    break
                unresolved = deferred
            root.setExpanded(True)
            wanted = parents.get(self._selected_location_id, root)
            self.location_tree.setCurrentItem(wanted)
            selector_index = self.location_compact_selector.findData(self._selected_location_id)
            self.location_compact_selector.setCurrentIndex(selector_index if selector_index >= 0 else 0)
        finally:
            self.location_tree.blockSignals(False)
            self.location_compact_selector.blockSignals(False)
        self._sync_location_chips(location_rows)

    def _on_location_compact_selector_changed(self, index: int) -> None:
        location_id = str(self.location_compact_selector.itemData(index) or "") if index >= 0 else ""
        item = self._location_tree_item(location_id)
        if item is not None:
            self.location_tree.setCurrentItem(item)

    def _sync_location_chips(self, locations: Iterable[BbsLocationRecord]) -> None:
        rows = [location for location in locations if location.enabled]
        if self._publishing_location_id and self._publishing_location_id not in {location.location_id for location in rows}:
            self._publishing_location_id = ""
        self._add_location_chips(
            self.publishing_chips_layout,
            rows,
            selected_id=self._publishing_location_id,
            on_select=self._on_publishing_location_selected,
            include_all=True,
            accessible_prefix="Publishing location",
        )
        visible_rows = [location for location in rows if self._visitor_can_see_location(location)]
        if self._visitor_location_id not in {location.location_id for location in visible_rows}:
            self._visitor_location_id = ""
        self._add_location_chips(
            self.visitor_chips_layout,
            visible_rows,
            selected_id=self._visitor_location_id,
            on_select=self._on_visitor_location_selected,
            include_all=True,
            accessible_prefix="Visitor preview location",
        )

    def _location_tree_item(self, location_id: str) -> QTreeWidgetItem | None:
        root = self.location_tree.topLevelItem(0)
        pending = [root] if root is not None else []
        while pending:
            item = pending.pop()
            if str(item.data(0, _LOCATION_ID_ROLE) or "") == location_id:
                return item
            pending.extend(item.child(index) for index in range(item.childCount()))
        return None

    def _on_publishing_location_selected(self, location_id: str) -> None:
        if location_id == self._publishing_location_id:
            return
        self._publishing_location_id = location_id
        self._schedule_library_query()

    def _on_visitor_location_selected(self, location_id: str) -> None:
        self._visitor_location_id = location_id
        self._refresh_visitor_preview()

    def _on_artifact_filter_changed(self, _index: int = -1) -> None:
        self._artifact_filter = str(self.artifact_filter_combo.currentData() or "all")
        self._schedule_library_query()

    def _populate_visitor_preview(self, locations: Iterable[BbsLocationRecord]) -> None:
        selected = next((row for row in locations if row.location_id == self._visitor_location_id), None)
        if selected is None:
            self.visitor_policy_label.setText(
                "All visible locations are shown. Choose a location chip to review its access and retention policy."
            )
        else:
            self.visitor_policy_label.setText(
                f"{selected.name}: {_access_text(selected.access_rule)}; "
                f"{_retention_text(selected.retention_mode, selected.retention_days)}. Read-only visitor view."
            )

    def _on_location_selection_changed(self, *, update_publishing=True) -> None:
        selected = self.location_tree.currentItem()
        self._selected_location_id = str(selected.data(0, _LOCATION_ID_ROLE) or "") if selected is not None else ""
        selector_index = self.location_compact_selector.findData(self._selected_location_id)
        if selector_index >= 0 and self.location_compact_selector.currentIndex() != selector_index:
            self.location_compact_selector.blockSignals(True)
            self.location_compact_selector.setCurrentIndex(selector_index)
            self.location_compact_selector.blockSignals(False)
        # isVisible() is false while an ancestor tab is hidden; isHidden()
        # reflects the operator's actual Edit/Hide choice.
        if not self.location_editor.isHidden() and self.location_policy_picker.isHidden() and not self._location_editor_dirty and self._location_save_thread is None:
            self._load_location_editor(self._locations_by_id.get(self._selected_location_id))
        context_id = self._editing_location_id if self._location_editor_dirty else self._selected_location_id
        location = self._locations_by_id.get(context_id)
        if location is None:
            self.location_context_label.setText(
                "New location — choose a name, folder and access, then Save location." if self._location_editor_dirty else
                "Select a location to review its policy. Use Edit to change a saved policy or Add location to create one."
            )
            self.location_context_label.setToolTip("")
            self.location_access_summary.clear()
            self.location_context_title.setText("Select a location")
            for label in (self.location_policy_name, self.location_permission_label, self.location_members_label, self.location_notes_label):
                label.clear()
            self._access_summary_controller.clear()
            self.location_groups.hide()
            self.location_callsigns.hide()
            self.location_assigned_policies.set_entries(())
            self.location_assigned_policies.hide()
        else:
            status = "Disabled — it remains in the catalog and no source files were removed." if not location.enabled else "Enabled"
            source_dir = str(location.source_dir or "").strip()
            source_summary = self._elided_path(source_dir) if source_dir else "Not configured"
            self.location_context_label.setText(
                f"{location.name} — {status}\n"
                f"Access: {_access_text(location.access_rule)} · "
                f"Retention: {_retention_text(location.retention_mode, location.retention_days)}\n"
                f"Source folder: {source_summary}"
            )
            self.location_context_label.setToolTip(
                f"Full source folder path: {source_dir}" if source_dir else "No source folder is configured."
            )
            self.location_access_summary.setText(self._location_access_description(location))
            self._present_location_access(location)
            if location.enabled and update_publishing:
                self._publishing_location_id = location.location_id
                self._library_offset = 0
                self._library_query_timer.start()
        if self._location_editor_dirty:
            self._render_location_access_preview()
        self._sync_location_chips(self._locations_by_id.values())
        self._load_artifacts()

    def _populate_named_policy_choices(self):
        selected = str(self.location_policy_combo.currentData() or '')
        self.location_policy_combo.blockSignals(True)
        try:
            self.location_policy_combo.clear()
            self.location_policy_combo.addItem('Location-specific access (existing)', '')
            for record in self._named_policies.values():
                self.location_policy_combo.addItem(record['name'], record['id'])
            if selected and self.location_policy_combo.findData(selected) < 0:
                self.location_policy_combo.addItem('Assigned policy unavailable — review required', selected)
            self.location_policy_combo.setCurrentIndex(max(0, self.location_policy_combo.findData(selected)))
        finally:
            self.location_policy_combo.blockSignals(False)
        self._update_policy_choice_chips()

    def _update_policy_choice_chips(self):
        refs = self._location_policy_references
        self.location_policy_choices.set_entries(
            (self._named_policies[r['id']]['name'], '') if r['id'] in self._named_policies
            else ('Unavailable policy', 'Review required') for r in refs)

    def _location_selection_metadata(self, metadata):
        metadata = dict(metadata)
        if self._location_policy_reference_error:
            raise ValueError(self._location_policy_reference_error + ' Choose policies to repair the selection.')
        ident = str(self.location_policy_combo.currentData() or '')
        if ident:
            metadata[POLICY_ID], metadata[POLICY_REV] = ident, self._location_policy_revision
            metadata[POLICY_REFS] = [dict(r) for r in self._location_policy_references]
            policy_refs(metadata)  # Preserve pinned revisions; never silently refresh a draft.
        else:
            for key in (POLICY_ID, POLICY_REV, POLICY_REFS):
                metadata.pop(key, None)
        return metadata

    def _apply_location_policy_records(self, records):
        """Stage a complete explicit selection from the cached catalog only."""
        self._location_editor_loading = True
        try:
            self._location_policy_reference_error = ''
            if records:
                rule, metadata = project_policies(records, {'open_rule': 'Access code required' if self.location_policy_code.isChecked() else 'Public'})
                self._location_policy_revision = metadata[POLICY_REV]
                self._location_policy_references = metadata[POLICY_REFS]
                self.location_policy_combo.blockSignals(True)
                self._set_combo_data(self.location_policy_combo, metadata[POLICY_ID])
                self.location_policy_combo.blockSignals(False)
                self._set_combo_data(self.location_access_combo, rule)
                self.location_inherit_access.setChecked(metadata['inherit_global_allowed_callsigns'])
                self.location_access_editor.set_policy(metadata['access_policy_v1'])
            else:
                self._location_policy_revision = ''
                self._location_policy_references = []
                self.location_policy_combo.blockSignals(True)
                self.location_policy_combo.setCurrentIndex(0)
                self.location_policy_combo.blockSignals(False)
            self._update_policy_choice_chips()
            self._update_location_access_state()
        finally:
            self.location_policy_combo.blockSignals(False)
            self._location_editor_loading = False
        self._mark_location_dirty()

    def _choose_location_policies(self):
        if self._inline_policy_editor is not None or self._policy_mutation_active or self._location_save_thread is not None:
            return
        if not self.location_policy_picker.isHidden():
            self.location_policy_picker.hide()
            self._update_location_edit_controls()
            return
        if self.location_editor.isHidden():
            self.location_edit_btn.setChecked(True)
        while self.location_policy_picker_layout.count():
            item = self.location_policy_picker_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        layout = self.location_policy_picker_layout
        snapshot = dict(self._named_policies)
        owner_id = self._editing_location_id

        hint = QLabel('Allow members of ANY selected policy. BBS access and this location’s access code still apply. Select none to use location-specific access.')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        tree = QTreeWidget()
        tree.setHeaderLabels(['Policy', 'Membership'])
        tree.setItemDelegateForColumn(0, ThemedItemCheckDelegate(tree, text_beside=True))
        selected = {r['id'] for r in self._location_policy_references}
        for record in snapshot.values():
            scope = ('All admitted stations — Public' if record['access_rule'] == 'Public' else
                     'All station-admitted members — Inherited' if record['inherit'] else
                     f"{len(effective_callsigns(record['policy']))} saved callsigns")
            item = QTreeWidgetItem(tree, [record['name'], scope])
            item.setData(0, Qt.UserRole, record['id'])
            item.setCheckState(0, Qt.Checked if record['id'] in selected else Qt.Unchecked)
        for ident in sorted(selected - snapshot.keys()):
            item = QTreeWidgetItem(tree, ['Unavailable policy — remove or repair', 'Access blocked'])
            item.setData(0, Qt.UserRole, ident)
            item.setCheckState(0, Qt.Checked)
        self.location_policy_picker_tree = tree
        tree.setMinimumHeight(item_view_height_for_rows(tree, visible_rows=4))
        tree.setMaximumHeight(item_view_height_for_rows(tree, visible_rows=6))
        layout.addWidget(tree)
        warning = QLabel()
        warning.setWordWrap(True)
        warning.setTextFormat(Qt.PlainText)
        layout.addWidget(warning)
        self.location_policy_picker_warning = warning
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Use selected policies')
        def choices():
            return [tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(tree.topLevelItemCount())
                    if tree.topLevelItem(i).checkState(0) == Qt.Checked]
        def validate(*_args):
            ids = choices()
            records = [snapshot[i] for i in ids if i in snapshot]
            valid = len(ids) <= 32 and len(records) == len(ids)
            buttons.button(QDialogButtonBox.Ok).setEnabled(valid)
            warning.setText('Remove unavailable policies before continuing.' if len(records) != len(ids) else
                'Select no more than 32 policies.' if len(ids) > 32 else
                'Public selected: every station admitted to the BBS can access this location.' if any(r['access_rule'] == 'Public' for r in records) else
                'Inherited access selected: BBS access determines membership; other policies do not narrow it.' if any(r['inherit'] for r in records) else
                f'{len(ids)} policies selected · Their saved members are combined.' if ids else
                'Location-specific access · No named policies assigned.')
        tree.itemChanged.connect(validate)
        validate()
        def close_choices():
            self.location_policy_picker.hide()
            self._update_location_edit_controls()
            self._queue_policy_reveal(self.location_context_title)
        def use_choices():
            if self._policy_mutation_active or self._location_save_thread is not None or self.location_policy_picker.isHidden() or owner_id != self._editing_location_id:
                return
            ids = choices()
            if len(ids) > 32 or any(i not in snapshot for i in ids):
                return
            try:
                self._apply_location_policy_records([snapshot[i] for i in ids])
                close_choices()
            except ValueError as exc:
                self.location_editor_status.setText(str(exc))
        buttons.accepted.connect(use_choices)
        buttons.rejected.connect(close_choices)
        layout.addWidget(buttons)
        tree.header().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.location_policy_picker.show()
        self._update_location_edit_controls()
        self._queue_policy_reveal(hint)

    def _location_named_policy_changed(self, *_args):
        if self._location_editor_loading:
            return
        ident = str(self.location_policy_combo.currentData() or '')
        try:
            if self.sender() is self.location_policy_code and ident:
                records = [self._named_policies[r['id']] for r in self._location_policy_references]
                if self._location_policy_reference_error or not records or any(r['revision'] != self._named_policies[r['id']]['revision'] for r in self._location_policy_references):
                    raise ValueError('A selected policy changed. Choose policies again to review it.')
            elif ident in self._named_policies:
                records = [self._named_policies[ident]]
            elif ident and ident == str(self._location_selection_metadata({}).get(POLICY_ID) or ''):
                records = [self._named_policies[r['id']] for r in self._location_policy_references]
                if any(r['revision'] != self._named_policies[r['id']]['revision'] for r in self._location_policy_references):
                    raise ValueError('A selected policy changed. Choose policies again to review it.')
            elif not ident:
                records = []
            else:
                raise ValueError('This policy is unavailable. Choose policies to repair the selection.')
            self._apply_location_policy_records(records)
        except (ValueError, KeyError) as exc:
            self.location_editor_status.setText('Review the complete policy selection. ' + str(exc))

    def _central_policy_save_guard(self):
        # Cached owner state only. Explicit saves must not overlap native sync
        # or an already-admitted location operation; drafts remain editable.
        if (self._catalog_shutdown or self._location_save_thread is not None
                or self._initialization_thread is not None or self.varac_sync_panel._mutation_active):
            return 'Another BBS change is being saved. Wait for it to finish, then review or save this policy. Your draft is retained.'
        return ''

    def _policy_workspace_changed(self, *_args):
        if self.service_tabs.currentWidget() is not self.access_policies_page:
            return
        if self._central_policy_editor is None:
            from freqinout.gui.bbs_named_policy_manager import BbsNamedPolicyManager
            manager = BbsNamedPolicyManager(self._central_policy_host,
                db_path=bbs_library_db_path_from_settings(self.settings), central=True,
                mutation_guard=self._central_policy_save_guard)
            self._central_policy_editor = manager
            self._central_policy_layout.addWidget(manager)
            manager.saved.connect(lambda _record: self.refresh_catalog())
            manager.mutation_changed.connect(self._policy_mutation_changed)
            manager.reveal_requested.connect(self._queue_policy_reveal)
            manager.manage_bbs_access_requested.connect(self._manage_access_policy)
            manager.show()

    def _manage_named_policies(self):
        if not self.location_policy_picker.isHidden():
            self.location_notes_label.setText('Use or cancel the current policy selection before opening reusable policies.')
            return
        if self._location_save_thread is not None or self.varac_sync_panel._mutation_active:
            self.location_notes_label.setText('Wait for the current BBS save to finish before opening policies.')
            return
        location = self._locations_by_id.get(self._selected_location_id)
        self._policy_return_btn.setText('Back to ' + location.name if location else 'Back to Locations & Access')
        self._policy_return_scroll = self.location_context_scroll.verticalScrollBar().value()
        self.service_tabs.setCurrentWidget(self.access_policies_page)
        self._policy_workspace_changed()
        # Opening the manager never changes its selected policy or copies the
        # originating location. Its sole context is the explicit return route.

    def _return_from_policy_manager(self):
        self.service_tabs.setCurrentWidget(self.locations_page)
        self.location_context_scroll.verticalScrollBar().setValue(getattr(self, '_policy_return_scroll', 0))

    def _queue_policy_reveal(self, target):
        editor = self._central_policy_editor if self.service_tabs.currentWidget() is self.access_policies_page else self._inline_policy_editor
        self._policy_reveal_target = (target, editor)
        self._policy_reveal_timer.start(0)

    def _reveal_policy_content(self):
        request, self._policy_reveal_target = self._policy_reveal_target, None
        if not request or self._catalog_shutdown:
            return
        target, editor = request
        if (self.service_tabs.currentWidget() is self.access_policies_page
                and editor is self._central_policy_editor and target.isVisible()):
            self.policy_manager_scroll.ensureWidgetVisible(target)
        elif (self.service_tabs.currentWidget() is self.locations_page
                and editor is self._inline_policy_editor and target.isVisible()):
            self.location_context_scroll.ensureWidgetVisible(target)

    def _policy_mutation_changed(self, active):
        if self._policy_mutation_active == bool(active):
            return
        widgets = (self.location_named_manage_btn, self.location_assign_policies_btn, self.location_manage_access_btn,
                   self.location_varac_settings_btn, self.varac_sync_panel, self.radio_service_save_btn)
        if active:
            self._policy_controls_before_save = {widget: widget.isEnabled() for widget in widgets}
        self._policy_mutation_active = bool(active)
        self._update_location_edit_controls()
        for widget in widgets:
            widget.setEnabled(False if active else self._policy_controls_before_save.get(widget, False))

    def _finish_inline_policy_editor(self, editor):
        if editor is not self._inline_policy_editor or editor._mutation_active:
            return
        self._inline_policy_editor = None
        self._policy_reveal_timer.stop()
        self._policy_reveal_target = None
        self._inline_policy_layout.removeWidget(editor)
        self._inline_policy_host.hide()
        self.location_editor.setVisible(self._policy_location_editor_was_visible)
        editor.deleteLater()
        self._policy_mutation_changed(False)
        self._update_location_edit_controls()

    def _present_location_access(self, location, *, draft=False):
        metadata = dict(location.metadata or {})
        ident = str(metadata.get(POLICY_ID) or '')
        has_named = bool(ident or POLICY_REFS in metadata)
        refs, selected, ref_error = [], [], ''
        try:
            refs = policy_refs(metadata)
            selected = [self._named_policies[r['id']] for r in refs]
            if any(r['revision'] != self._named_policies[r['id']]['revision'] for r in refs):
                raise ValueError('A selected policy changed. Choose policies again and review the complete selection.')
            record = combine_policies(selected) if selected else None
        except (ValueError, KeyError) as exc:
            record = None
            ref_error = str(exc)
        prefix = 'Unsaved preview · ' if draft else ''
        self.location_context_title.setText(location.name or 'New location')
        self.location_policy_name.setText(prefix + ('Assigned policy · ' + record['name'] if record else
            'Assigned policy unavailable' if has_named else 'Location restriction · No additional restriction' if location.access_rule == 'Public'
            else 'Location restriction · ' + str(location.access_rule)))
        self.location_policy_name.setVisible(len(refs) <= 1 or record is None)
        self.location_assigned_policies.set_entries((r['name'], '') for r in selected)
        self.location_assigned_policies.setVisible(len(refs) > 1 and record is not None)
        self.location_named_manage_btn.setText('Manage policies…')
        integrity_error = location.location_id in self._named_policy_errors and not draft
        blocked = bool(has_named and (record is None or integrity_error))
        station = sorted(self._station_allowed_callsigns)
        restricted = bool(station) and self._station_limit_access_enabled
        unknown = not restricted and not self._station_admission_known
        local = location.access_rule != 'Public' and not metadata.get('inherit_global_allowed_callsigns', True)
        members = effective_callsigns(dict(version=1, manual_callsigns=metadata.get('allowed_callsigns', []))) if local else station if restricted else []
        if local and members and restricted:
            members = sorted(set(members) & set(station))
            caption = f'{len(members)} stations permitted by the saved lists'
        elif members:
            caption = f'{len(members)} stations in the location allowlist' if local else f'{len(members)} admitted stations'
        else:
            caption = 'No additional callsign restriction' if local else 'All stations admitted to the BBS'
        if local and restricted and not effective_callsigns(dict(version=1, manual_callsigns=metadata.get('allowed_callsigns', []))):
            members = station
            caption = f'{len(members)} admitted stations · No additional location restriction'
        if unknown:
            caption += ' · BBS access needs review'
        if not location.enabled:
            caption = 'Disabled · ' + caption
        if blocked:
            caption = 'Access is blocked until the assigned policy can be verified.'
        self.location_permission_label.setText(caption)
        source = metadata.get('access_policy_v1') if local else self._station_access_policy if restricted else None
        policy = normalize_access_policy(source)
        groups = [r['family'] + ' / ' + ', '.join(r['groups']) for r in policy['group_sources']] if members else []
        text = ('Trusted groups: ' + '; '.join(groups) + '\n') if groups else ''
        text += ' · '.join(members) if members else 'Review BBS access requirements.' if unknown else ''
        if blocked:
            text = ''
        self.location_members_label.setText(text)
        editing = not self.location_editor.isHidden()
        self.location_members_label.hide()
        if blocked:
            self._access_summary_controller.clear()
        else:
            self._access_summary_controller.set_policy(policy, members)
        self.location_groups.setVisible(not blocked)
        finite_local = local and bool(effective_callsigns(dict(version=1, manual_callsigns=metadata.get('allowed_callsigns', []))))
        self.location_callsigns.setVisible(not blocked and (bool(members) or finite_local))
        # Unknown admission must not imply that a local allowlist is confirmed.
        self.location_callsigns.set_title('Saved callsigns' if not location.enabled else 'Location allowlist' if unknown else 'BBS access allows' if not local and restricted else 'Who may access this location')
        self.location_assign_policies_btn.setVisible(not editing)
        self.location_named_manage_btn.setVisible(not editing)
        self.location_permission_label.setVisible(blocked or unknown or not location.enabled or not members)
        notes = []
        if integrity_error:
            notes.append(self._named_policy_errors[location.location_id])
        if ref_error:
            notes.append('Policy selection needs review: ' + ref_error)
        if ident and record and metadata.get(POLICY_REV) != record['revision']:
            notes.append('Policy changed — reselect it and review before saving.')
        if self._named_policies_error:
            notes.append('Policy catalog unavailable: ' + self._named_policies_error)
        if len(refs) > 1 and record:
            if record['access_rule'] == 'Public':
                notes.append('Public policy included · All station-admitted members may access this location.')
            elif record['inherit']:
                notes.append('Inherited policy included · BBS access determines membership.')
            else:
                notes.append('Members of ANY selected policy may access this location.')
        if 'access code' in str(location.access_rule).lower() and location.location_id != self._station_default_location_id:
            notes.append('Location access code required.')
        if metadata.get('visibility_rule') == 'Hidden' or not metadata.get('list_in_root_menu', True):
            notes.append('Hidden from the BBS directory.')
        if draft:
            notes.append('Unsaved location changes')
        if not blocked:
            notes.append('BBS admission: ' + (str(len(station)) + ' saved allowed stations' if restricted else 'Needs review' if unknown else 'No station callsign restriction'))
        notes.append('Saved policy preview · Native VarAC access has not been checked here.')
        self.location_notes_label.setToolTip('Location policy is stored in CommsPlan. Native BBS access synchronization is not verified by this view; use BBS access to review it.')
        self.location_notes_label.setText('\n'.join(notes))

    def _location_access_description(self, location, *, draft=False) -> str:
        """Pure projection of saved catalog intent; no roster or INI probes."""
        metadata = dict(location.metadata or {})
        station = sorted(self._station_allowed_callsigns)
        restricted = self._station_limit_access_enabled and bool(station)
        lines = ["Who may access — " + ("unsaved location preview" if draft else "saved CommsPlan policy")]
        if not location.enabled:
            lines.append("Location disabled; files remain in place.")
        lines.append("BBS access: " + (", ".join(station) if restricted else
                     "No callsign restriction" if self._station_admission_known else
                     "Not resolved here; legacy radio settings may restrict access. Review BBS access."))
        station_sources = access_policy_description(self._station_access_policy)
        if station_sources and restricted:
            lines.append(station_sources)
        rule = str(location.access_rule or "Public")
        if rule == "Public" or (rule == "Access code required" and not metadata.get('allowed_callsigns')):
            lines.append("Location: any station admitted to this BBS may read it.")
        elif metadata.get("inherit_global_allowed_callsigns", True):
            lines.append("Location: inherits the BBS access list.")
        else:
            allowed = effective_callsigns(dict(version=1, manual_callsigns=metadata.get('allowed_callsigns', [])))
            eligible = sorted(set(allowed) & set(station)) if restricted and allowed else allowed
            lines.append("Location stations: " + (", ".join(eligible) if eligible else
                         "None overlap the BBS access list" if allowed else
                         "No additional callsign restriction (legacy empty list)"))
            details = access_policy_description(metadata.get("access_policy_v1"), metadata.get("allowed_callsigns", []))
            if details:
                lines.append(details)
        if "access code" in rule.lower() and location.location_id != self._station_default_location_id:
            lines.append("An access code is also required.")
        elif rule != "Public" and location.location_id != self._station_default_location_id:
            lines.append("Additional access-code requirements follow the serving radio's saved policy.")
        visibility = metadata.get("visibility_rule", "Public")
        lines.append("Directory listing: " + ("Default location (not a separate root entry)" if
                     location.location_id == self._station_default_location_id else
                     "Hidden" if not metadata.get("list_in_root_menu", True) else str(visibility)))
        lines.append("Native VarAC enforcement is not verified here. Save in CommsPlan and reviewed Update VarAC are separate actions.")
        return "\n".join(lines)

    @staticmethod
    def _elided_path(path: str, *, limit: int = 84) -> str:
        """Keep policy detail compact while retaining the full path in a tooltip."""

        if len(path) <= limit:
            return path
        edge = max(12, (limit - 1) // 2)
        return f"{path[:edge]}…{path[-edge:]}"

    def _library_query(self):
        return dict(search=self.library_filters.query, sort=self.library_filters.sort_mode,
                    offset=self._library_offset, page_size=MAX_ARTIFACT_ROWS,
                    location_id=self._publishing_location_id if self._artifact_filter != 'all' else '',
                    group_key=self.library_filters.selected_group,
                    state=self._artifact_filter)

    def _schedule_library_query(self):
        if self._catalog_shutdown:
            return
        self._library_offset = 0
        self._catalog_generation += 1  # Fence results for an earlier query immediately.
        self._load_artifacts()  # Cache-only feedback while the coalesced query runs.
        self.library_page_label.setText('Updating catalogue results…')
        self._library_query_timer.start()

    def _change_library_page(self, direction):
        offset = max(0, self._library_offset + direction * MAX_ARTIFACT_ROWS)
        if offset == self._library_offset or offset >= self._library_total:
            return
        self._library_offset = offset
        self._catalog_generation += 1
        self.library_page_label.setText('Loading catalogue page…')
        self.refresh_catalog()

    def _load_artifacts(self) -> None:
        self._cancel_republish_review()
        # Selection and filtering are projections of the immutable worker
        # snapshot. No store or filesystem access is allowed on this path.
        rows = self._catalog_rows
        helper_rows = self._helper_catalog_rows
        catalog_displays = self._display_artifacts(
            row for row in rows if not is_fio_bbs_helper_file_name(row.display_name or row.source_path)
        )
        displays = self._filter_artifact_displays(catalog_displays)
        self._populate_artifacts(displays)
        self._populate_helpers(helper_rows)
        location_name = self._locations_by_id.get(self._publishing_location_id)
        scope = location_name.name if location_name is not None else "all locations"
        self.artifact_heading.setText(f"Files — {scope}")
        clipped = f" ({self._library_total} matching originals in catalogue)" if self._library_total > len(catalog_displays) else ""
        self.library_newer_btn.setEnabled(self._library_offset > 0)
        self.library_older_btn.setEnabled(self._library_offset + MAX_ARTIFACT_ROWS < self._library_total)
        self.library_page_label.setText(f"{self._library_offset + 1 if self._library_total else 0}–{self._library_offset + len(catalog_displays)} of {self._library_total} matching originals · Search covers the catalogue")
        guidance = (
            "Select a location to change Published."
            if not self._publishing_location_id
            else "Published changes only catalog membership; source files remain in place."
        )
        self.summary_label.setToolTip(guidance)
        linked_here = sum(bool(display.published_location_ids) if not self._publishing_location_id else self._publishing_location_id in display.published_location_ids for display in catalog_displays)
        self.publishing_scope_label.setText(f'{scope}: {linked_here} linked originals · {len(displays)} shown. Catalogue only; live serving is checked separately.' if displays else
            f'No files match this view in {scope}. Choose All to find catalogue files to link. Originals remain in place.')
        self.summary_label.setText(
            f"{len(self._locations_by_id)} location{'s' if len(self._locations_by_id) != 1 else ''}; "
            f"{len(catalog_displays)} file{'s' if len(catalog_displays) != 1 else ''}{clipped}"
        )

    def _filter_artifact_displays(self, displays: Iterable[_ArtifactDisplay]) -> list[_ArtifactDisplay]:
        mode = self._artifact_filter
        if self._library_snapshot_query == self._library_query():
            return list(displays)  # Preserve the authoritative SQL page order.
        displays = self.library_filters.filtered(displays)
        if mode == "all":
            return list(displays)
        filtered: list[_ArtifactDisplay] = []
        for display in displays:
            selected_row = next(
                (row for row in display.rows if row.location_id == self._publishing_location_id),
                None,
            )
            states = {str(row.publication_state or '').lower() for row in display.rows} if not self._publishing_location_id else {str(selected_row.publication_state or '').lower()} if selected_row else set()
            if mode == "in_bbs" and 'published' in states:
                filtered.append(display)
            elif mode == "expired" and 'retention_expired' in states:
                filtered.append(display)
            elif mode == "removed" and 'operator_disabled' in states:
                filtered.append(display)
        return filtered

    @staticmethod
    def _helper_display_name(row: BbsArtifactAdminRow) -> str:
        name = Path(row.display_name or row.source_path or row.artifact_id).name
        clean = name[:-4] if name.lower().endswith(".txt") else name
        if clean.upper().startswith("00 READ FIRST"):
            return "00 HOW TO USE - Type command then refresh BBS"
        return clean

    @staticmethod
    def _helper_purpose(row: BbsArtifactAdminRow) -> str:
        name = Path(row.display_name or row.source_path or row.artifact_id).name.upper()
        if name.startswith("00 HOW TO USE") or name.startswith("00 READ FIRST") or name.startswith("00 NOTICE"):
            return "Visitor start"
        if name.startswith("01 COMMANDS"):
            return "Command index"
        if "TYPE FLAMP" in name:
            return "FLAMP request command"
        if re.match(r"^\d{2} TYPE ", name):
            return "Location request command"
        if name.startswith("BBS_QUEUE_LIST"):
            return "Queue status"
        if name.startswith("BBS_BLOCK_LIST"):
            return "Block status"
        return "Visitor navigation"

    @staticmethod
    def _helper_membership_state(row: BbsArtifactAdminRow) -> str:
        if row.published:
            return "Active"
        state = str(row.publication_state or "").strip().lower()
        if state == "retention_expired":
            return "Expired"
        if state == "operator_disabled":
            return "Removed"
        if state == "location_disabled":
            return "Location disabled"
        return "Inactive"

    def _render_current_helpers(self, *_args):
        ident = self.current_helpers_radio.currentData()
        record = next((row for row in self._current_helpers if row['radio_id'] == ident), None)
        self.current_helpers_table.setRowCount(0)
        if record is None:
            self.current_helpers_status.setText('No configured serving radios. Review Radio Service to set up BBS publishing. Stored history below is separate.')
            return
        self.current_helpers_status.setText(f"{record['scope']} · {record['status'].capitalize()}. " + record['detail'])
        self.current_helpers_table.setRowCount(len(record['helpers']))
        for index, helper in enumerate(record['helpers']):
            self.current_helpers_table.setItem(index, 0, QTableWidgetItem(helper['name']))
            self.current_helpers_table.setItem(index, 1, QTableWidgetItem(helper['status'].capitalize()))

    def _populate_helpers(self, rows: Iterable[BbsArtifactAdminRow]) -> None:
        # This is a projection of the already-loaded snapshot; filtering and
        # selection must not query the catalog or inspect source files.
        grouped: dict[str, list[BbsArtifactAdminRow]] = defaultdict(list)
        membership_count = 0
        for row in rows:
            membership_count += 1
            grouped[row.artifact_id].append(row)
        self._helper_snapshot_at_limit = membership_count >= MAX_ARTIFACT_ROWS
        self._helper_displays = {
            artifact_id: _ArtifactDisplay(
                values[0], tuple(values),
                tuple(row.location_name for row in values),
                tuple(row.location_id for row in values if row.published),
            )
            for artifact_id, values in grouped.items()
        }
        if self._helper_selected_id not in self._helper_displays:
            self._helper_selected_id = ""
        self._render_helpers()

    def _render_helpers(self, *_args) -> None:
        displays = list(self._helper_displays.values())
        active_count = sum(bool(display.published_location_ids) for display in displays)
        inactive_count = len(displays) - active_count
        bound = f" · first {MAX_ARTIFACT_ROWS} memberships" if self._helper_snapshot_at_limit else ""
        self.helpers_status.setText(f"In this snapshot: {active_count} active · {inactive_count} inactive{bound}")
        self.helpers_show_inactive.setText(f"Show inactive copies ({inactive_count})")
        visible = [display for display in displays if display.published_location_ids or self.helpers_show_inactive.isChecked()]
        self.helper_empty_hint.setText(
            "No active copies in this snapshot. Use Show inactive copies to review inactive copies."
            if inactive_count else "No active copies in this snapshot."
        )
        self.helper_empty_hint.setVisible(not visible and not self.helpers_show_inactive.isChecked())
        scroll = self.helpers_table.verticalScrollBar().value()
        self.helpers_table.blockSignals(True)
        try:
            self.helpers_table.clearContents()
            self.helpers_table.setRowCount(len(visible))
            selected_row = -1
            for index, display in enumerate(visible):
                row = display.row
                if display.published_location_ids:
                    status = "Active"
                else:
                    states = {self._helper_membership_state(item) for item in display.rows}
                    status = f"Inactive · {next(iter(states)).lower()}" if len(states) == 1 and "Inactive" not in states else "Inactive"
                locations = ", ".join(dict.fromkeys(item.location_name or item.location_id for item in display.rows)) or "—"
                values = (row.display_name or Path(row.source_path).name or row.artifact_id,
                          self._helper_purpose(row), locations, f"{row.age_days}d", status)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    item.setToolTip("<qt>" + escape(value) + "</qt>")
                    if column == 0:
                        item.setData(_ARTIFACT_ID_ROLE, row.artifact_id)
                    self.helpers_table.setItem(index, column, item)
                if row.artifact_id == self._helper_selected_id:
                    selected_row = index
            if not self._helper_selected_id and visible:
                selected_row = 0
                self._helper_selected_id = visible[0].row.artifact_id
            if selected_row >= 0:
                self.helpers_table.selectRow(selected_row)
            self.helpers_table.verticalScrollBar().setValue(scroll)
        finally:
            self.helpers_table.blockSignals(False)
        self._update_helper_selection()

    def _helper_selection_changed(self) -> None:
        row = self.helpers_table.currentRow()
        item = self.helpers_table.item(row, 0) if row >= 0 else None
        self._helper_selected_id = str(item.data(_ARTIFACT_ID_ROLE) or "") if item is not None else ""
        self._update_helper_selection()

    def _selected_helper_display(self) -> _ArtifactDisplay | None:
        if not self.helpers_table.selectionModel().hasSelection():
            return None
        row = self.helpers_table.currentRow()
        item = self.helpers_table.item(row, 0) if row >= 0 else None
        artifact_id = str(item.data(_ARTIFACT_ID_ROLE) or "") if item is not None else ""
        return self._helper_displays.get(artifact_id)

    @staticmethod
    def _soft_wrap_helper_text(value: str) -> str:
        from freqinout.gui.responsive_geometry import soft_wrap_display_text
        return soft_wrap_display_text(value, token_width=24)

    def _fit_helper_geometry(self) -> None:
        line = max(1, self.helper_memberships_label.fontMetrics().lineSpacing())
        self.helper_memberships_scroll.setFixedHeight(line * 3)
        self.helper_action_status.setMinimumHeight(self.helper_action_status.fontMetrics().lineSpacing())
        header = self.helpers_table.horizontalHeader()
        table_fm, header_fm = self.helpers_table.fontMetrics(), header.fontMetrics()
        for column, sample in enumerate(("Visitor navigation", "2 locations", "000d", "Inactive · expired"), start=1):
            title = header.model().headerData(column, Qt.Horizontal) or ""
            width = max(table_fm.horizontalAdvance(sample), header_fm.horizontalAdvance(str(title)))
            header.resizeSection(column, width + table_fm.height() * 2)

    def _update_helper_selection(self) -> None:
        display = self._selected_helper_display()
        if display is None:
            selected, source, memberships = "No copy selected", "Source: —", "Loaded memberships: —"
            reason = "Select a stored helper to preview its publication and any proven redundant serving copies."
        else:
            active = bool(display.published_location_ids)
            selected = f"Selected: {display.row.display_name or display.row.artifact_id} · {'Active' if active else 'Inactive'}"
            source = f"Source: {display.row.source_path or 'Unknown'}"
            entries = [f"{row.location_name or row.location_id} ({row.location_id}): {self._helper_membership_state(row)}" for row in display.rows]
            memberships = "Loaded memberships: " + ("; ".join(entries) or "None")
            reason = ("Applying or refreshing publication; you can continue reviewing copies." if self._publication_busy()
                      else "Unlink affects all listed memberships, including disabled locations. Source files and current generated instructions stay in place. Review stored helper previews any proven serving copies separately.")
        for label, raw in ((self.helper_selected_label, selected), (self.helper_source_label, source),
                           (self.helper_memberships_label, memberships)):
            label.setText(self._soft_wrap_helper_text(raw))
            label.setToolTip("<qt>" + escape(raw) + "</qt>")
        self.helper_action_reason.setText(reason)
        enabled = bool(display and display.published_location_ids and not self._publication_busy())
        self.helper_review_btn.setEnabled(bool(display and not self._publication_busy()))
        self.helper_remove_btn.setEnabled(enabled)
        self.helper_remove_btn.setToolTip(reason)

    def _display_artifacts(self, rows: Iterable[BbsArtifactAdminRow]) -> list[_ArtifactDisplay]:
        grouped: dict[str, list[BbsArtifactAdminRow]] = defaultdict(list)
        for row in rows:
            grouped[row.artifact_id].append(row)
        displays: list[_ArtifactDisplay] = []
        for artifact_id, artifact_rows in grouped.items():
            primary = artifact_rows[0]
            locations = tuple(item.location_name for item in artifact_rows)
            published_ids = tuple(item.location_id for item in artifact_rows if item.published)
            displays.append(_ArtifactDisplay(primary, tuple(artifact_rows), locations, published_ids))
        return displays[:MAX_ARTIFACT_ROWS]

    def _populate_artifacts(self, displays: Iterable[_ArtifactDisplay]) -> None:
        rendered = list(displays)
        previous_id = self._selected_artifact_id()
        scroll = self.artifact_table.verticalScrollBar().value()
        previous_had_selection = bool(previous_id)
        self._loading = True
        self._display_rows = {display.row.artifact_id: display for display in rendered}
        self.artifact_table.blockSignals(True)
        try:
            self.artifact_table.clearContents()
            self.artifact_table.setRowCount(len(rendered))
            for index, display in enumerate(rendered):
                row = display.row
                published = QTableWidgetItem("")
                published.setData(_ARTIFACT_ID_ROLE, row.artifact_id)
                published.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                selected_location = self._locations_by_id.get(self._publishing_location_id)
                can_change = bool(selected_location is not None and selected_location.enabled)
                if not can_change:
                    published.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    published.setToolTip("Select one location before changing membership.")
                    published.setText("Choose location")
                else:
                    published.setToolTip("Check to publish this artifact in the selected managed location. Clearing it never deletes the source file.")
                    staged = self._pending_publication.get((row.artifact_id, self._publishing_location_id))
                    checked = self._publishing_location_id in display.published_location_ids if staged is None else staged
                    published.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                self.artifact_table.setItem(index, 0, published)
                name = QTableWidgetItem(row.display_name or row.artifact_id)
                name.setToolTip(row.source_path)
                self.artifact_table.setItem(index, 1, name)
                age = QTableWidgetItem(f"{row.age_days}d")
                age.setToolTip(_modified_detail(row.modified_utc))
                self.artifact_table.setItem(index, 2, age)
                selected_row = next(
                    (candidate for candidate in display.rows if candidate.location_id == self._publishing_location_id),
                    None,
                )
                expires = QTableWidgetItem(_expires_text(selected_row) if selected_row else ' / '.join(f'{r.location_name}: {_expires_text(r)}' for r in display.rows) if not self._publishing_location_id else '—')
                expires.setToolTip(
                    f"Exact expiry: {selected_row.expires_utc or 'none'}. Expiration never deletes the source file." if selected_row else 'Not linked in the selected location.'
                )
                self.artifact_table.setItem(index, 3, expires)
                staged_here = self._pending_publication.get((row.artifact_id, self._publishing_location_id))
                health = QTableWidgetItem('Staged to link' if staged_here is True and not (selected_row and selected_row.published) else 'Staged to unlink' if staged_here is False and selected_row and selected_row.published else _health_text(selected_row) if selected_row else ' / '.join(f'{r.location_name}: {_health_text(r)}' for r in display.rows) if not self._publishing_location_id else 'Not linked here')
                health.setToolTip(
                    (f"Source state: {selected_row.source_state or 'unknown'}; publication state: {selected_row.publication_state or 'unknown'}" if selected_row else 'Other linked locations: ' + ', '.join(display.location_names))
                )
                self.artifact_table.setItem(index, 4, health)
            self._set_publication_checkboxes_busy(self._publication_busy())
        finally:
            self.artifact_table.blockSignals(False)
            self._loading = False
        selected_index = next((index for index, display in enumerate(rendered) if display.row.artifact_id == previous_id), -1)
        if selected_index >= 0:
            self.artifact_table.selectRow(selected_index)
        elif rendered and not previous_had_selection and not self._artifact_selection_initialized:
            self.artifact_table.selectRow(0)
        else:
            self.artifact_table.clearSelection()
            self.artifact_table.setCurrentCell(-1, -1)
            self._clear_detail_panel()
        self.artifact_table.verticalScrollBar().setValue(scroll)
        self._artifact_selection_initialized = True

    def _selected_display(self) -> _ArtifactDisplay | None:
        row_index = self.artifact_table.currentRow()
        item = self.artifact_table.item(row_index, 0) if row_index >= 0 else None
        artifact_id = str(item.data(_ARTIFACT_ID_ROLE) or "") if item is not None else ""
        return self._display_rows.get(artifact_id)

    def _clear_detail_panel(self) -> None:
        for label in self.detail_labels.values():
            label.setText("Select an artifact.")
            label.setToolTip("")
        self._update_selected_action_buttons(False)

    def _update_selected_action_buttons(self, selected: bool | None = None) -> None:
        has_selected = self._selected_display() is not None if selected is None else bool(selected)
        self.remove_from_bbs_btn.setEnabled(has_selected and not self._publication_busy())
        location = self._locations_by_id.get(self._publishing_location_id)
        can_target = has_selected and location is not None and location.enabled and not self._publication_busy()
        self.republish_btn.setEnabled(can_target)
        self.republish_btn.setToolTip('Choose one location before republishing; other locations keep their own expiry.' if not location else 'Review republication with a fresh location duration; original stays in place.')
        display = self._selected_display() if has_selected else None
        if display is not None and display.row.source_state != 'present':
            self.republish_btn.setEnabled(False)
            self.republish_btn.setToolTip('Original unavailable. Locate it and refresh before republishing.')
        selected_row = next(
            (row for row in display.rows if row.location_id == self._publishing_location_id),
            None,
        ) if display is not None else None
        keep = bool(selected_row and str(getattr(selected_row, "retention_class", "") or "").lower() == "keep")
        can_keep = bool(can_target and selected_row and selected_row.published)
        self.keep_in_bbs_btn.setEnabled(can_keep)
        self.keep_in_bbs_btn.setText("Use Retention" if keep else "Keep in BBS")
        self.keep_in_bbs_btn.setToolTip(
            "Use Republish to restore this file before changing its retention."
            if can_target and not can_keep
            else "Resume this publication’s recorded duration. Use Republish for a fresh duration under the current location policy."
            if keep
            else "Keep the selected file in this BBS location without expiry."
        )

    def _refresh_detail_panel(self) -> None:
        self._cancel_republish_review()
        display = self._selected_display()
        if display is None:
            self._clear_detail_panel()
            return
        self._update_selected_action_buttons(True)
        row = display.row
        location = self._locations_by_id.get(self._publishing_location_id or row.location_id)
        selected_location_id = self._publishing_location_id
        selected_row = next(
            (candidate for candidate in display.rows if candidate.location_id == selected_location_id),
            None,
        )
        if selected_location_id and selected_row is None:
            health_text = "Not published in selected location"
        else:
            health_text = _health_text(selected_row or row)
        retention_row = selected_row or row
        keep_override = str(getattr(retention_row, "retention_class", "") or "").lower() == "keep"
        values = {
            "origin": (row.source_kind or "Managed BBS catalog").replace("_", " ").title(),
            "path": row.source_path or "No source path recorded",
            "size": _byte_text(row.size),
            "age": f"{row.age_days}d; {_modified_detail(row.modified_utc)}",
            "access": _access_text(location.access_rule if location is not None else "public"),
            "retention": 'Not linked here · No expiry in this location' if selected_location_id and selected_row is None else ("Keep in BBS override" if keep_override else "Publication duration")
            + (f"; expires {retention_row.expires_utc}" if retention_row.expires_utc else "; no expiry recorded"),
            "health": health_text,
        }
        for key, value in values.items():
            self.detail_labels[key].setText(value)
            self.detail_labels[key].setToolTip(value)

    def _on_publication_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading or self._publication_busy() or item.column() != 0 or not self._publishing_location_id:
            return
        artifact_id = str(item.data(_ARTIFACT_ID_ROLE) or "").strip()
        if not artifact_id:
            return
        display = self._display_rows.get(artifact_id)
        persisted = bool(display and self._publishing_location_id in display.published_location_ids)
        requested = item.checkState() == Qt.Checked
        key = (artifact_id, self._publishing_location_id)
        self._publication_review_conflicts.discard(key)
        self._staged_publication_baselines[artifact_id] = self._publication_fingerprints.get(artifact_id, '')
        if requested == persisted:
            self._pending_publication.pop(key, None)
        else:
            self._pending_publication[key] = requested
        status_item = self.artifact_table.item(item.row(), 4)
        if status_item is not None:
            selected_row = next((row for row in display.rows if row.location_id == self._publishing_location_id), None) if display else None
            status_item.setText('Staged to link' if requested and not persisted else 'Staged to unlink' if not requested and persisted else _health_text(selected_row) if selected_row else ' / '.join(f'{r.location_name}: {_health_text(r)}' for r in display.rows) if not self._publishing_location_id else 'Not linked here')
        self._set_publication_status()

    def _set_publication_status(self, message: str = "") -> None:
        pending = len(self._pending_publication)
        conflicts = getattr(self, '_publication_review_conflicts', set()) & self._pending_publication.keys()
        self.apply_changes_btn.setEnabled(bool(pending) and not conflicts and not self._publication_busy())
        self.revert_changes_btn.setEnabled(bool(pending) and not self._publication_busy())
        self.publication_status_label.setText(
            f"BBS files changed during review. {len(conflicts)} staged choice(s) need review: change their checkboxes again, or Revert. Your staged work is retained."
            if conflicts else message or (f"{pending} staged change{'s' if pending != 1 else ''}." if pending else "No pending changes."))
        if ((self._publication_request is not None and self._publication_request[0] == "remove_helper")
                or (self._publication_refresh_pending and self._publication_refresh_for_helper)):
            self.helper_action_status.setText(self.publication_status_label.text())

    def _apply_publication_changes(self) -> None:
        if getattr(self, '_publication_review_conflicts', set()) & self._pending_publication.keys():
            self._set_publication_status()
            return
        if not self._pending_publication:
            self._set_publication_status()
            return
        changes = tuple((artifact, location, enabled) for (artifact, location), enabled in self._pending_publication.items())
        self._start_publication_action("apply", f"Applied {len(changes)} staged changes. Source files remain in place.",
            changes=changes, publication_baselines=tuple(self._staged_publication_baselines.items()))

    def _publication_busy(self) -> bool:
        return self._publication_thread is not None or self._publication_refresh_pending

    def _start_publication_action(self, operation, message, **kwargs) -> None:
        if self._catalog_shutdown or self._publication_busy():
            return
        # Capture only immutable values from the user's explicit action.
        worker = _BbsPublicationWorker(bbs_library_db_path_from_settings(self.settings), operation, **kwargs)
        thread = QThread(self)
        worker.moveToThread(thread)
        self._publication_request = (operation, str(kwargs.get("artifact_id", "")), tuple(kwargs.get("changes", ())), message)
        self._publication_thread = thread
        self._publication_worker = worker
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_publication_finished)
        worker.failed.connect(self._on_publication_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_publication_thread_finished)
        self._set_publication_checkboxes_busy(True)
        self._set_publication_status("Applying publication change…")
        self._update_selected_action_buttons()
        self._update_helper_selection()
        thread.start()

    def _set_publication_checkboxes_busy(self, busy) -> None:
        location = self._locations_by_id.get(self._publishing_location_id)
        can_change = bool(location and location.enabled and not busy)
        blocked = self.artifact_table.blockSignals(True)
        try:
            for row in range(self.artifact_table.rowCount()):
                item = self.artifact_table.item(row, 0)
                if item is None:
                    continue
                flags = Qt.ItemIsEnabled | Qt.ItemIsSelectable
                if can_change:
                    flags |= Qt.ItemIsUserCheckable
                item.setFlags(flags)
                item.setToolTip("Applying or refreshing publication; you can continue reviewing files." if busy else
                                "Check to publish this artifact in the selected location. Clearing it never deletes its source." if can_change else
                                "Select one location before changing membership.")
        finally:
            self.artifact_table.blockSignals(blocked)

    def _on_publication_finished(self) -> None:
        if self._catalog_shutdown:
            return
        operation, artifact_id, changes, message = self._publication_request
        if operation == "apply":
            for artifact, location, enabled in changes:
                if self._pending_publication.get((artifact, location)) == enabled:
                    self._pending_publication.pop((artifact, location), None)
        elif operation in {"remove", "remove_helper", "republish"}:
            self._pending_publication = {key: value for key, value in self._pending_publication.items() if key[0] != artifact_id}
        self._pending_publication_status = message
        self._publication_refresh_for_helper = operation == "remove_helper"
        self._publication_refresh_pending = True
        self._set_publication_status(message)
        self.refresh_catalog()

    def _on_publication_failed(self, detail) -> None:
        if not self._catalog_shutdown:
            self._set_publication_status(f"Publication was not changed: {detail}")
            if self._publication_request and self._publication_request[0] == 'apply':
                # An Inbox review can change the same original without a
                # Station-tab signal. Reload its cached baseline after rejection.
                self._pending_publication_status = f"Publication was not changed: {detail}"
                self._publication_refresh_pending = True
                self.refresh_catalog()

    @Slot()
    def _on_publication_thread_finished(self) -> None:
        if not self._bbs_thread_ready_to_release("_publication_thread", self._on_publication_thread_finished):
            return
        self._publication_thread = None
        self._publication_worker = None
        self._publication_request = None
        if not self._catalog_shutdown:
            self._set_publication_checkboxes_busy(self._publication_busy())
            self._set_publication_status(self.publication_status_label.text())
            self._update_selected_action_buttons()
            self._update_helper_selection()

    def _revert_publication_changes(self) -> None:
        self._pending_publication.clear()
        self._publication_review_conflicts.clear()
        self._staged_publication_baselines.clear()
        self._set_publication_status("Staged changes reverted.")
        self._load_artifacts()

    def _on_file_review_publication_changed(self) -> None:
        # Preserve staged work, but an earlier checkbox choice cannot silently
        # undo a newer Archive/Remove decision. The refreshed SQL fingerprints
        # identify affected originals; unrelated staged choices stay usable.
        # Apply also compares these fingerprints in its writer transaction.
        self.refresh_catalog()

    def _selected_artifact_id(self) -> str:
        display = self._selected_display()
        return display.row.artifact_id if display is not None else ""

    def _run_selected_bbs_action(self, function_name: str, action_label: str, *, all_locations: bool = False) -> None:
        artifact_id = self._selected_artifact_id()
        if not artifact_id:
            self._set_publication_status("Select a file before using this action.")
            return
        if not all_locations and not self._publishing_location_id:
            self._set_publication_status("Select a publishing location before using this action.")
            return
        operation = {"remove_bbs_artifact_from_all_locations": "remove", "republish_bbs_artifact": "republish"}.get(function_name)
        if operation is None:
            self._set_publication_status(f"{action_label} is unavailable in this build.")
            return
        self._start_publication_action(operation, f"{action_label} completed. Source and catalog records were preserved.",
                                       artifact_id=artifact_id, location_id=self._publishing_location_id)

    def _remove_selected_from_bbs(self) -> None:
        self._run_selected_bbs_action("remove_bbs_artifact_from_all_locations", "Remove from BBS", all_locations=True)

    def _remove_selected_helper_from_bbs(self) -> None:
        display = self._selected_helper_display()
        if display is None or not display.published_location_ids or self._publication_busy():
            return
        row = display.row
        expected = (row.source_path, row.size, row.mtime_ns, tuple(sorted((item.location_id, item.publication_state) for item in display.rows)))
        self._start_publication_action("remove_helper", "Stored copy removed from BBS. Its source file and history remain in place.",
                                       artifact_id=row.artifact_id, expected=expected)

    def _review_selected_helper(self) -> None:
        display = self._selected_helper_display()
        if display is None or self._publication_busy():
            return
        self._open_file_review()
        self._file_review_dialog.retarget(display.row.source_path)

    def _keep_selected_in_bbs(self) -> None:
        display = self._selected_display()
        selected_row = next(
            (row for row in display.rows if row.location_id == self._publishing_location_id),
            None,
        ) if display is not None else None
        keep = not bool(
            selected_row
            and str(getattr(selected_row, "retention_class", "") or "").lower() == "keep"
        )
        artifact_id = self._selected_artifact_id()
        if not artifact_id or not self._publishing_location_id:
            self._set_publication_status("Select a file and publishing location before changing retention.")
            return
        message = "Retention changed to no expiry. Publication was not changed." if keep else "This publication’s recorded duration was resumed."
        self._start_publication_action("keep", message, artifact_id=artifact_id, location_id=self._publishing_location_id, keep=keep)

    def _cancel_republish_review(self):
        self._republish_plan = None
        self.republish_review.hide()

    def _republish_selected_in_bbs(self) -> None:
        display = self._selected_display()
        location = self._locations_by_id.get(self._publishing_location_id)
        if not display or not location or not location.enabled:
            self._set_publication_status('Choose an original and one location to review republication.')
            return
        if display.row.source_state != 'present':
            self._set_publication_status('The original is unavailable. Locate it and refresh before republishing.')
            return
        row = next((row for row in display.rows if row.location_id == location.location_id), None)
        terms = (row.retention_class, row.expires_utc) if row else None
        self._republish_plan = (display.row.artifact_id, location.location_id,
                                (self._publication_fingerprints.get(display.row.artifact_id), location_revision(location), terms,
                                 (display.row.source_path, display.row.size, display.row.mtime_ns)))
        duration = (f'{self._station_retention_days} days (station default)' if location.retention_mode == 'global_default' else _retention_text(location.retention_mode, location.retention_days))
        self.republish_effects.setText(f"{display.row.display_name} → {location.name}. A fresh duration starts when saved: {duration}. Other locations and access policies are unchanged; the original stays in place.")
        self.republish_review.show()

    def _confirm_republish(self):
        plan = self._republish_plan
        if plan is None:
            return
        artifact_id, location_id, expected = plan
        self._cancel_republish_review()
        self._start_publication_action('republish', 'Original republished with a fresh duration. Source file preserved.', artifact_id=artifact_id, location_id=location_id, expected=expected)
