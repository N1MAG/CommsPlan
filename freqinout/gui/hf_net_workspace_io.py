"""Detached storage operations for the HF summary workspace.

GUI owners choose/confirm operations. These functions create their own Settings
connection and reuse the existing source/resource owners on the worker thread.
"""

from copy import deepcopy
import datetime
import json
from pathlib import Path
import sqlite3

from freqinout.core.settings_manager import SettingsManager
from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.operating_group_frequency import reattach_schedule_frequency_keys
from freqinout.core.schedule_source_sets import (
    HF_NET_SOURCE_CATEGORY,
    HF_NET_SOURCE_SETS_KEY,
    SELECTED_HF_NET_SOURCE_SET_KEY,
    LIVE_SOURCE_SET_ID,
    source_sets_for_category,
    plan_source_usage_summary,
    rename_source_schedule,
    delete_source_schedule,
)
from freqinout.gui.net_schedule_tab import (
    _NetScheduleStorageContext,
    _net_directory_status,
)


def _settings(root):
    from freqinout.core.config_paths import get_config_dir

    if (get_config_dir() / "config").resolve() != Path(root).resolve():
        raise RuntimeError(
            "The active profile changed. Reopen HF Nets before continuing."
        )
    settings = SettingsManager(runtime_worker=True)
    if Path(settings.config_dir).resolve() != Path(root).resolve():
        settings.close()
        raise RuntimeError(
            "The active profile changed. Reopen HF Nets before continuing."
        )
    return settings


class _SkipLibraryRead(Exception):
    pass


def read_workspace(root, include_resources=True):
    settings = _settings(root)
    try:
        context = _NetScheduleStorageContext(settings, [])
        context._load_operating_groups()
        store = MultiRadioStore(settings.db_path)
        active = context._load_from_db()
        cached = settings.get("net_schedule", [])
        if active:
            active = reattach_schedule_frequency_keys(
                active, cached if isinstance(cached, list) else []
            )
        else:
            active = (
                [
                    context._normalize_loaded_schedule_row(r)
                    for r in cached
                    if isinstance(r, dict)
                ]
                if isinstance(cached, list)
                else []
            )
        library_error = ""
        resources = None
        try:
            if not include_resources:
                raise _SkipLibraryRead()
            context._bootstrap_net_resources()
            if getattr(context, "_library_bootstrap_error", None):
                raise RuntimeError(context._library_bootstrap_error)
            context._load_resources_from_db()
            with sqlite3.connect(context._db_path()) as conn:
                count = conn.execute("SELECT COUNT(*) FROM net_resources").fetchone()[0]
            resources = _timed_library_rows(context._resource_rows)
            if count and not resources:
                raise RuntimeError("The row library could not be read.")
        except _SkipLibraryRead:
            pass
        except Exception as exc:
            resources, library_error = [], str(exc)
        sources = source_sets_for_category(
            settings, HF_NET_SOURCE_SETS_KEY, HF_NET_SOURCE_CATEGORY
        )
        return dict(
            active=active,
            resources=resources,
            library_error=library_error,
            sources=sources,
            settings=settings.all(),
            groups=context.operating_groups,
            devices=store.list_device_profiles(),
            models=store.list_operating_profiles(),
        )
    finally:
        settings.close()


def read_usage(root, source_id):
    settings = _settings(root)
    try:
        return plan_source_usage_summary(
            MultiRadioStore(settings.db_path),
            category=HF_NET_SOURCE_CATEGORY,
            set_id=source_id,
            live_label="hf_nets",
        )
    finally:
        settings.close()


def remember_choice(root, key, value):
    settings = _settings(root)
    try:
        settings.set(key, value)
    finally:
        settings.close()


def source_action(root, action, source_id, name=""):
    settings = _settings(root)
    try:
        if action == "rename":
            return rename_source_schedule(
                settings,
                HF_NET_SOURCE_CATEGORY,
                SELECTED_HF_NET_SOURCE_SET_KEY,
                source_id,
                name,
            )
        if action == "delete":
            return delete_source_schedule(
                settings,
                HF_NET_SOURCE_SETS_KEY,
                SELECTED_HF_NET_SOURCE_SET_KEY,
                source_id,
            )
        raise ValueError("Unknown schedule action")
    finally:
        settings.close()


def subscription_drafts(db_path, session_keys):
    from freqinout.core.resource_catalog_store import ResourceCatalogStore
    from freqinout.core.hf_net_subscription import build_hf_subscription_drafts

    return build_hf_subscription_drafts(ResourceCatalogStore(db_path), session_keys)


def directory_status(db_path, rows):
    return _net_directory_status(rows, Path(db_path))


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, indent=2), encoding="utf-8")


def policy_operation(root, action, ids=(), policy=""):
    from freqinout.core.sop_manager import SOPManager

    settings = _settings(root)
    try:
        manager = SOPManager(Path(root) / "freqinout_nets.db", settings=settings)
        if action in ("set", "clear") and (
            not ids
            or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in ids)
        ):
            raise ValueError(
                "Select saved policies with valid identities before changing them."
            )
        changed = 0
        if action == "set":
            for identity in ids:
                changed += bool(
                    manager.update_net_sop_conflict_policy(identity, policy)
                )
        elif action == "clear":
            if not ids:
                raise ValueError("Select policies before clearing them.")
            changed = manager.clear_net_sop_conflict_policies(list(ids))
        elif action == "clear_all":
            changed = manager.clear_net_sop_conflict_policies(None)
        elif action != "read":
            raise ValueError("Unknown priority action")
        try:
            rows = manager.list_net_sop_policy_review_rows(horizon_days=7)
        except Exception as exc:
            if action == "read":
                raise
            return changed, None, str(exc)
        return changed, rows, ""
    finally:
        settings.close()


def _resource_snapshot(raw):
    from freqinout.gui.net_schedule_tab import _normalized_fldigi_tuning_json

    defaults = {
        "resource_set": "Custom",
        "source_type": "manual",
        "recurrence": "Weekly",
    }
    names = (
        "resource_set",
        "source_type",
        "source_ref",
        "day_utc",
        "recurrence",
        "month_weeks",
        "group_name",
        "band",
        "mode",
        "frequency",
        "start_utc",
        "end_utc",
        "primary_js8call_group",
        "coverage",
        "comment",
        "net_name",
        "fldigi_mode",
        "fldigi_offset",
        "updated_utc",
    )
    row = {key: str(raw.get(key) or defaults.get(key, "")) for key in names}
    row.update(
        id=int(raw["id"]),
        readonly=int(raw.get("readonly") or 0),
        biweekly_offset_weeks=int(raw.get("biweekly_offset_weeks") or 0),
        early_checkin=str(
            raw.get("early_checkin") if raw.get("early_checkin") is not None else 0
        ),
        fldigi_tuning_json=_normalized_fldigi_tuning_json(
            raw.get("fldigi_tuning_json") or "{}"
        ),
    )
    return row


def library_mutation(
    root, action, rows, selected_set="Custom", *, path=None, import_mode="merge"
):
    from freqinout.core.legacy_resource_projection import (
        delete_legacy_resources,
        finalize_legacy_resource_projection,
        upsert_legacy_resource,
    )

    settings = _settings(root)
    try:
        owner = _NetScheduleStorageContext(settings, [])
        owner._load_operating_groups()
        conn = sqlite3.connect(owner._db_path())
        conn.row_factory = sqlite3.Row
        count = 0
        removed = 0
        updated = 0
        resource_set = selected_set if selected_set != "All" else "Custom"
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = {
                int(r["id"]): _resource_snapshot(dict(r))
                for r in conn.execute("SELECT * FROM net_resources")
            }
            if action in ("edit", "delete"):
                for captured in rows:
                    original = captured.get("_original", captured)
                    if captured.get("id") != original.get("id"):
                        raise ValueError(
                            "The library row identity changed during editing."
                        )
                    present = current.get(int(original.get("id") or 0))
                    if present != _resource_snapshot(original):
                        raise RuntimeError(
                            "A library row changed. Refresh and review before trying again."
                        )
            if action == "delete":
                ids = [int(r["id"]) for r in rows]
                if not ids:
                    raise ValueError("Select library rows before deleting them.")
                removed = delete_legacy_resources(conn, ids)
            elif action == "edit":
                for row in rows:
                    resource_set = str(row.get("resource_set") or "Custom")
                    owner._upsert_resource_row(
                        conn,
                        row,
                        resource_set=resource_set,
                        source_type="manual",
                        source_ref="ui_edit",
                        readonly=1,
                        resource_id=int(row["id"]),
                    )
                    count += 1
            elif action == "copy":
                for row in rows:
                    identity = row.get("_resource_id")
                    destination = str(row.get("_resource_set") or resource_set)
                    if not identity:
                        identity = owner._find_builtin_resource_id_for_schedule_row(
                            conn, row
                        )
                    existing = (
                        owner._load_resource_row_by_id(conn, int(identity))
                        if identity
                        else None
                    )
                    if (
                        existing
                        and str(existing.get("source_type") or "").lower() == "builtin"
                        and owner._schedule_row_matches_resource_row(row, existing)
                    ):
                        count += 1
                        continue
                    owner._upsert_resource_row(
                        conn,
                        row,
                        resource_set=destination,
                        source_type="manual",
                        source_ref="saved_from_schedule",
                        readonly=1,
                        resource_id=identity,
                    )
                    count += 1
            elif action == "import":
                path = Path(path)
                parsed = owner._parse_schedule_json(path)
                if not parsed:
                    raise ValueError("No valid rows found to import.")
                source_type = owner._import_source_type(path)
                resource_set = owner._resolve_import_resource_set(
                    path, selected_set, source_type
                )
                if import_mode == "replace":
                    incoming = {owner._resource_import_key(row) for row in parsed}
                    ids = [
                        r["id"]
                        for r in current.values()
                        if r.get("resource_set") == resource_set
                        and r.get("source_type") == "builtin"
                        and owner._resource_import_key(r) not in incoming
                    ]
                    if ids:
                        removed = delete_legacy_resources(conn, ids, synchronize=False)
                for row in parsed:
                    if source_type == "builtin" or import_mode == "replace":
                        # Match only delivery-owned records. A manual row may have
                        # the same schedule key and must never be reclassified.
                        matches = [
                            r
                            for r in current.values()
                            if r.get("resource_set") == resource_set
                            and r.get("source_type") == source_type
                            and owner._resource_import_key(r)
                            == owner._resource_import_key(row)
                        ]
                        identity = max((r["id"] for r in matches), default=None)
                        normalized = owner._strip_internal_row(row)
                        normalized["frequency"] = owner._normalize_freq_key(
                            normalized.get("frequency")
                        )
                        identity = upsert_legacy_resource(
                            conn,
                            normalized,
                            resource_set=resource_set,
                            source_type=source_type,
                            source_ref=path.name,
                            readonly=1,
                            resource_id=identity,
                            synchronize=False,
                            match_source_type=True,
                        )
                        inserted = not matches
                        current[identity] = _resource_snapshot(
                            dict(
                                conn.execute(
                                    "SELECT * FROM net_resources WHERE id=?",
                                    (identity,),
                                ).fetchone()
                            )
                        )
                    else:
                        inserted, _ = owner._upsert_resource_row_by_import_key(
                            conn,
                            row,
                            resource_set=resource_set,
                            source_type=source_type,
                            source_ref=path.name,
                            readonly=1,
                        )
                    count += bool(inserted)
                    updated += not inserted
            else:
                raise ValueError("Unknown library operation")
            finalize_legacy_resource_projection(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        owner._load_resources_from_db()
        return dict(
            rows=_timed_library_rows(owner._resource_rows),
            count=count,
            updated=updated,
            removed=removed,
            resource_set=resource_set,
        )
    finally:
        settings.close()


def export_library(root, path, selected_set, rows):
    settings = _settings(root)
    try:
        owner = _NetScheduleStorageContext(settings, [])
        path = Path(path)
        if path.suffix.lower() != ".json":
            path = path.with_suffix(".json")
        payload = owner._resource_export_payload(selected_set, rows)
        path = owner._non_overwrite_path(path)
        # Never overwrite a resource export that appeared after the chooser.
        with path.open("x", encoding="utf-8") as out:
            out.write(json.dumps(payload, indent=2))
        return str(path)
    finally:
        settings.close()


def export_schedule(path, callsign, rows):
    from freqinout.core.schedule_targeting import normalize_schedule_target_fields
    from freqinout.gui.net_schedule_tab import _normalized_fldigi_tuning_json

    keys = (
        "day_utc",
        "recurrence",
        "month_weeks",
        "group_name",
        "band",
        "mode",
        "frequency",
        "operating_group_frequency_key",
        "start_utc",
        "end_utc",
        "primary_js8call_group",
        "comment",
        "net_name",
        "fldigi_mode",
        "fldigi_offset",
        "target_device_profile_id",
        "target_operating_profile_id",
    )
    payload = dict(
        callsign=callsign,
        created_utc=datetime.datetime.now(datetime.timezone.utc)
        .replace(tzinfo=None)
        .isoformat(),
        rows=[],
    )
    for raw in rows:
        r = normalize_schedule_target_fields(raw)
        entry = {k: r.get(k, "") for k in keys}
        entry.update(
            recurrence=(
                "Periodic"
                if r.get("recurrence", "Weekly") == "Monthly"
                else r.get("recurrence", "Weekly")
            ),
            biweekly_offset_weeks=int(r.get("biweekly_offset_weeks", 0) or 0),
            early_checkin=r.get("early_checkin", 0),
            auto_tune=None,
            fldigi_tuning_json=_normalized_fldigi_tuning_json(
                r.get("fldigi_tuning_json", "{}")
            ),
            target_scope=r.get("target_scope", "station"),
            target_device_profile_id=r.get("target_device_profile_id"),
            target_operating_profile_id=r.get("target_operating_profile_id"),
        )
        payload["rows"].append(entry)
    write_json(path, payload)
    return str(path)


def read_library(root):
    settings = _settings(root)
    try:
        owner = _NetScheduleStorageContext(settings, [])
        owner._load_operating_groups()
        owner._bootstrap_net_resources()
        if getattr(owner, "_library_bootstrap_error", None):
            raise RuntimeError(owner._library_bootstrap_error)
        owner._load_resources_from_db()
        with sqlite3.connect(owner._db_path()) as conn:
            count = conn.execute("SELECT COUNT(*) FROM net_resources").fetchone()[0]
        if count and not owner._resource_rows:
            raise RuntimeError("The row library could not be read.")
        return _timed_library_rows(owner._resource_rows)
    finally:
        settings.close()


def deactivate_hf_sops(root):
    from freqinout.core.sop_manager import SOPManager

    settings = _settings(root)
    try:
        manager = SOPManager(Path(root) / "freqinout_nets.db", settings=settings)
        return sum(
            bool(manager.set_profile_active(int(row["id"]), False))
            for row in manager.list_profiles()
            if row.get("active")
            and str(row.get("category") or "HF").strip().upper() == "HF"
        )
    finally:
        settings.close()


def _timed_library_rows(rows):
    from freqinout.core.hf_net_library_times import library_time_review
    from freqinout.core.hf_source_calendar import (
        HfSourceCalendar,
        project_hf_source_calendar,
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    result = deepcopy(rows)
    for row in result:
        review = library_time_review(row)
        if not review:
            continue
        calendar = review.get("calendar")
        review["next_utc"] = []
        if calendar:
            start = str(row.get("start_utc") or "").split(":")
            end = str(row.get("end_utc") or "").split(":")
            duration = (
                (int(end[0]) * 60 + int(end[1])) - (int(start[0]) * 60 + int(start[1]))
            ) % 1440 or 1440
            rule = HfSourceCalendar(duration_minutes=duration, **calendar)
            review["next_utc"] = [
                o.start_utc.isoformat()
                for o in project_hf_source_calendar(
                    rule, now, now + datetime.timedelta(days=35)
                )
            ][:3]
        row["_time_review"] = review
    return result
