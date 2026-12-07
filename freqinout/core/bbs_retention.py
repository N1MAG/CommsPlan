"""Reviewed location-duration effects. Call on a worker, inside the save transaction."""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from freqinout.core import varac_bbs_library_store as library


def _memberships(conn, location_id):
    return conn.execute(
        "SELECT artifact_id,publish_enabled,disabled_reason,retention_class,expires_utc,"
        "retention_anchor_utc,publication_retention_days FROM bbs_location_artifacts "
        "WHERE location_id=? ORDER BY artifact_id", (location_id,)
    ).fetchall()


def _revision(rows):
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


def prepare_duration_review(conn, values, *, apply_existing=False):
    """Read-only effect plan, including unprovable legacy clocks as exclusions."""
    location_id = values['location_id']
    rows = _memberships(conn, location_id) if apply_existing else []
    mode = library._normalize_retention_mode(values.get('retention_mode'))
    days = 0 if mode == library.RETENTION_MANUAL else (
        library._global_retention_days(conn) if mode == library.RETENTION_GLOBAL_DEFAULT
        else max(0, int(values.get('retention_days', 0))))
    effects, excluded = [], []
    now = dt.datetime.now(dt.timezone.utc)
    for artifact_id, enabled, reason, retention, before, anchor_text, _ in rows:
        expiry = library._parse_utc(before)
        if not enabled or reason or retention == library.RETENTION_CLASS_KEEP or (expiry is not None and expiry <= now):
            continue
        anchor = library._parse_utc(anchor_text)
        if anchor is None:
            excluded.append(artifact_id)
            continue
        after = (anchor + dt.timedelta(days=days)).isoformat() if days else ''
        effects.append(dict(artifact_id=artifact_id, before=before or '', after=after))
    return dict(location_id=location_id, revision=_revision(rows), days=days,
                apply_existing=bool(apply_existing), effects=effects, excluded=excluded,
                immediately_due=sum(bool(effect['after']) and library._parse_utc(effect['after']) <= now for effect in effects))


def apply_duration_review(conn, values, reviewed):
    """Fence the whole affected set, then apply only the explicitly reviewed clocks."""
    current = prepare_duration_review(conn, values, apply_existing=reviewed.get('apply_existing', False))
    if current != reviewed:
        raise ValueError('Publication durations changed. Review the location duration again; your draft is retained.')
    if not current['apply_existing']:
        return
    for effect in current['effects']:
        conn.execute(
            "UPDATE bbs_location_artifacts SET expires_utc=?,publication_retention_days=?,updated_utc=? "
            "WHERE location_id=? AND artifact_id=?",
            (effect['after'] or None, current['days'], library.utc_now_iso(), values['location_id'], effect['artifact_id']))
    library._expire_bbs_mappings(conn, location_id=values['location_id'])
