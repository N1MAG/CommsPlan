"""Thread-owned map ingestion; never pass GUI SettingsManager connections here."""
from dataclasses import dataclass
from pathlib import Path

from freqinout.core.settings_manager import SettingsManager
from freqinout.core.multi_radio_store import MultiRadioStore
from freqinout.core.ingest_runtime_status import active_runtime_ingest_inventory
from freqinout.core.js8_runtime_ingest import ingest_js8_links_for_runtime_sources
from freqinout.core.varac_runtime_ingest import ingest_varac_for_runtime_sources


@dataclass(frozen=True)
class MapLinkRefreshRequest:
    settings_db: str
    force_rebuild: bool = False
    since_ts: float | None = None
    settings_identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class MapLinkRefreshResult:
    inserted: int = 0
    latest_ts: float = 0.0
    varac_incomplete: bool = False
    error: str = ""


def refresh_map_links(request: MapLinkRefreshRequest) -> MapLinkRefreshResult:
    settings = None
    try:
        expected_path = Path(request.settings_db).resolve()
        stat = expected_path.stat()  # Never create a missing profile as a side effect.
        if request.settings_identity is not None:
            if (stat.st_dev, stat.st_ino) != request.settings_identity:
                return MapLinkRefreshResult(error="Active profile changed; refresh links again.")
        settings = SettingsManager(runtime_worker=True)
        stat = expected_path.stat()
        if (Path(settings.db_path).resolve() != expected_path
                or (request.settings_identity is not None
                    and (stat.st_dev, stat.st_ino) != request.settings_identity)):
            return MapLinkRefreshResult(error="Active profile changed; refresh links again.")
        store = MultiRadioStore(settings.db_path)
        inventory = active_runtime_ingest_inventory(store)
        profiles = tuple(dict(row) for row in store.list_runtime_active_device_profiles())
        js8 = ingest_js8_links_for_runtime_sources(
            settings, Path(settings.db_path).with_name("freqinout_nets.db"),
            since_ts=None if request.force_rebuild else request.since_ts,
            force_rebuild=request.force_rebuild, inventory=inventory)
        settings.set("js8_links_last_load_utc", js8.latest_ts)
        varac = ingest_varac_for_runtime_sources(settings, inventory=inventory, profiles=profiles)
        return MapLinkRefreshResult(js8.inserted, js8.latest_ts,
                                   varac.sources_succeeded < varac.sources_attempted)
    except Exception:
        from freqinout.core.logger import log
        log.exception("Map link refresh failed")
        return MapLinkRefreshResult(error="Links could not be refreshed. Try again.")
    finally:
        if settings is not None:
            settings.close()
