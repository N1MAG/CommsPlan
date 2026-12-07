"""Read-only, request-scoped Spotter watch matching for Inbox workers."""
import json
from dataclasses import dataclass
from typing import Mapping

from freqinout.core.fio_spotter_store import list_spotter_watches, MAX_ENABLED_WATCHES
from freqinout.core.fio_spotter_watch_engine import CompiledSpotterWatch, compile_spotter_watch
from freqinout.core.message_summary import normalize_message_source_family, message_source_label


@dataclass(frozen=True)
class InboxWatchSnapshot:
    watches: tuple[tuple[CompiledSpotterWatch, str], ...] = ()
    now_ts: float = 0.

    @property
    def options(self):
        return tuple((watch.id, name) for watch, name in self.watches)

    def matching(self, row, selected_ids=None, *, first_only=False):
        payload = row.payload
        family = normalize_message_source_family(row.origin)
        commstat = any('commstat' in str(value or '').casefold() for value in
                       (payload.display_type, payload.message_type, payload.source_label))
        legacy_commstat = commstat and family == 'spotter'
        if legacy_commstat:
            family = 'commstat'
        radio = str(payload.provenance.get('radio_id') or '').strip().casefold()
        candidate = dict(source_family=family if legacy_commstat else payload.source_family or family, source_label='CommStat' if commstat else message_source_label(family), source=(family,) if legacy_commstat else (family, payload.source_family, payload.source_label),
            source_kind=payload.message_type, message_type=payload.message_type,
            display_type=payload.display_type, radio_id=radio, from_call=row.from_call,
            to_call=row.to_call, group_name=payload.group, status=row.status,
            severity=payload.severity, state_code=payload.state_code, grid=payload.grid,
            subject=payload.subject, summary=payload.summary, preview=payload.body_preview,
            search_text=row.search_text, topics=payload.topics)
        matches = []
        for watch, name in self.watches:
            if selected_ids and watch.id not in selected_ids:
                continue
            # Shared preview permits missing radio identity; retained Inbox
            # evidence must identify a receiving radio for a radio-scoped rule.
            if watch.source_radio_ids and not radio:
                continue
            if watch.matches(candidate, now_ts=self.now_ts):
                matches.append((watch.id, name))
                if first_only:
                    break
        return tuple(matches)


def load_inbox_watch_snapshot(db_path, now_ts):
    watches = []
    for row in list_spotter_watches(db_path=db_path, enabled_only=True, limit=MAX_ENABLED_WATCHES):
        try:
            # Keep malformed imported JSON fail-closed instead of replacing it
            # with an empty list that could invoke a legacy pattern fallback.
            for key in ('source_families_json', 'source_radio_ids_json'):
                if key in row:
                    raw = json.loads(row[key] or '[]')
                    if not isinstance(raw, list) or any(not isinstance(v, (str, int)) or isinstance(v, bool) or not str(v).strip() for v in raw):
                        raise ValueError('Malformed watch scope')
            values = dict(row, criteria=row.get('criteria_json') or row.get('criteria'))
            watch = compile_spotter_watch(values)
            if not watch.enabled or (watch.expires_ts and now_ts >= watch.expires_ts):
                continue
            watches.append((watch, str(row.get('name') or 'Unnamed watch')))
        except (ValueError, TypeError, OverflowError):
            continue
    watches.sort(key=lambda item: (item[1].casefold(), item[0].id))
    return InboxWatchSnapshot(tuple(watches), float(now_ts))
