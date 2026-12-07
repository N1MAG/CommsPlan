"""Read-only source context for the HF Daily editor; no widgets or RF authority."""
from dataclasses import dataclass
import json
from pathlib import Path

from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.operating_group_frequency import ensure_operating_group_frequency_keys
from freqinout.core.sqlite_utils import connect_sqlite_runtime_write
from freqinout.core.schedule_source_sets import (
    LIVE_SOURCE_SET_ID, HF_DAILY_SOURCE_CATEGORY, HF_DAILY_SOURCE_SETS_KEY,
    SELECTED_HF_DAILY_SOURCE_SET_KEY,
    describe_duplicate_schedule_choices, plan_source_usage_summary, source_sets_for_category,
)


@dataclass(frozen=True)
class DailyWorkspaceContext:
    profile_identity: tuple[str, int, int]
    catalog_json: str
    usage: tuple[tuple[str, str], ...]
    settings_json: str | None = None
    devices_json: str = '[]'
    operating_profiles_json: str = '[]'


class _CachedPlans:
    def __init__(self, plans, assignments, devices):
        self.plans, self.assignments, self.devices = plans, assignments, devices

    def list_frequency_plans(self):
        return self.plans

    def list_effective_assigned_plans(self):
        return self.assignments

    def list_device_profiles(self):
        return self.devices


def _setting_value(value):
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def read_daily_workspace_context(path: str, settings: dict, refresh_settings: bool = False) -> DailyWorkspaceContext:
    target = Path(path).resolve()
    before = target.stat()
    identity = (str(target), before.st_dev, before.st_ino)
    store = MultiRadioStore(target)
    with store.configuration_read_transaction():
        if refresh_settings:
            with store.connect_readonly() as conn:
                settings = {str(row['key']): _setting_value(row['value']) for row in conn.execute('SELECT key,value FROM kv')}
            groups = settings.get('operating_groups')
            if isinstance(groups, list) and all(isinstance(row, dict) for row in groups):
                settings['operating_groups'] = ensure_operating_group_frequency_keys(groups)
        plans = store.list_frequency_plans()
        assignments = store.list_effective_assigned_plans()
        devices = store.list_device_profiles()
        operating = store.list_operating_profiles()
    cached = _CachedPlans(plans, assignments, devices)
    catalog = source_sets_for_category(settings, HF_DAILY_SOURCE_SETS_KEY, HF_DAILY_SOURCE_CATEGORY,
                                       strict=True, store=cached)
    catalog = describe_duplicate_schedule_choices(catalog, HF_DAILY_SOURCE_CATEGORY, plans, assignments, devices)
    usage = tuple((key, str(plan_source_usage_summary(cached, category=HF_DAILY_SOURCE_CATEGORY,
        set_id=key, live_label='hf_daily').get('text') or 'Usage unavailable'))
        for key in (LIVE_SOURCE_SET_ID, *(str(row['id']) for row in catalog)))
    after = target.stat()
    if (after.st_dev, after.st_ino) != identity[1:]:
        raise RuntimeError('The profile changed while loading source context. Refresh to retry.')
    return DailyWorkspaceContext(identity, json.dumps(catalog), usage,
        json.dumps(settings) if refresh_settings else None, json.dumps(devices), json.dumps(operating))


def remember_daily_source_selection(path: str, identity: tuple[str, int, int], selected: str,
                                    expected: str) -> str:
    """Remember one UI preference without applying configuration or other drafts."""
    target = Path(path).resolve()
    def check():
        info = target.stat()
        if (str(target), info.st_dev, info.st_ino) != identity:
            raise RuntimeError('The profile changed. The source selection was not remembered.')
    check()
    conn = connect_sqlite_runtime_write(target)
    try:
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            check()
            current = conn.execute('SELECT value FROM kv WHERE key=?', (SELECTED_HF_DAILY_SOURCE_SET_KEY,)).fetchone()
            current = str(_setting_value(current[0]) or LIVE_SOURCE_SET_ID) if current else LIVE_SOURCE_SET_ID
            if current != expected:
                raise RuntimeError('The remembered selection changed in another workspace. Current edits are preserved.')
            conn.execute('INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)',
                         (SELECTED_HF_DAILY_SOURCE_SET_KEY, json.dumps(selected)))
            check()
        return selected
    finally:
        conn.close()
