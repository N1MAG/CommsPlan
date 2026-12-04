"""Read one page of originals and every membership of each selected original."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

from freqinout.core.message_file_scanner import is_fio_bbs_helper_file_name
from freqinout.core.varac_bbs_library_store import list_bbs_admin_rows

MAX_PAGE_SIZE = 200
MAX_ARTIFACT_MEMBERSHIPS = 500

_KEPT = "LOWER(TRIM(la.retention_class))='keep'"
_ELAPSED = f"(NOT ({_KEPT}) AND julianday(la.expires_utc)<=julianday(:now))"
_PUBLISHED = (
    "la.publish_enabled<>0 AND l.enabled<>0 AND a.deleted=0 "
    "AND COALESCE(NULLIF(a.source_state, ''), 'present')='present' "
    f"AND COALESCE({_ELAPSED}, 0)=0"
)
_EXPIRED = f"(la.disabled_reason='retention_expired' OR (la.publish_enabled<>0 AND {_ELAPSED}))"
_REMOVED = "(la.disabled_reason='operator_disabled' OR (la.publish_enabled=0 AND COALESCE(la.disabled_reason, '')=''))"
_STATE_CLAUSES = {
    "all": "",
    "in_bbs": _PUBLISHED,
    "published": _PUBLISHED,
    "expired": _EXPIRED,
    "retention_expired": _EXPIRED,
    "removed": _REMOVED,
    "operator_disabled": _REMOVED,
}
_SORT_CLAUSES = {
    "newest": "a.mtime_ns DESC, a.display_name COLLATE NOCASE, a.artifact_id",
    "oldest": "a.mtime_ns ASC, a.display_name COLLATE NOCASE, a.artifact_id",
    "filename": "a.display_name COLLATE NOCASE, a.artifact_id",
    "remaining": "next_expiry IS NULL, next_expiry, a.display_name COLLATE NOCASE, a.artifact_id",
}
_MEMBERSHIPS = (
    "FROM bbs_location_artifacts la JOIN bbs_locations l ON l.location_id=la.location_id "
    "WHERE la.artifact_id=a.artifact_id"
)


def catalog_page(
    conn: sqlite3.Connection,
    *,
    search="",
    sort="newest",
    offset=0,
    page_size=MAX_PAGE_SIZE,
    location_id="",
    group_location_ids=None,
    state="all",
):
    """Read from the initialized catalogue in a single SQLite snapshot.

    Location, group and state determine eligibility together. The response
    carries all memberships of every chosen original for the inspector.
    """
    if sort not in _SORT_CLAUSES or state not in _STATE_CLAUSES:
        raise ValueError("Unknown BBS catalogue sort or publication state.")
    now = dt.datetime.now(dt.timezone.utc)
    parameters = {
        "search": str(search or "").strip(),
        "location": str(location_id or "").strip(),
        "now": now.isoformat(),
        "limit": min(MAX_PAGE_SIZE, max(1, int(page_size))),
        "offset": max(0, int(offset)),
    }
    membership_scope = _MEMBERSHIPS
    if parameters["location"]:
        membership_scope += " AND la.location_id=:location"
    if group_location_ids is not None:
        group_locations = sorted({str(key).strip() for key in group_location_ids if str(key).strip()})
        if not group_locations:
            return {"rows": (), "total": 0}
        parameters["group_locations"] = json.dumps(group_locations)
        membership_scope += " AND la.location_id IN (SELECT value FROM json_each(:group_locations))"
    status = _STATE_CLAUSES[state]
    state_filter = f" AND ({status})" if status else ""
    eligible = (
        "FROM bbs_artifacts a "
        "WHERE NOT fio_bbs_helper(COALESCE(NULLIF(a.display_name, ''), a.source_path)) "
        f"AND EXISTS (SELECT 1 {membership_scope}{state_filter})"
    )
    if parameters["search"]:
        eligible += (
            " AND (INSTR(fio_bbs_fold(a.display_name), fio_bbs_fold(:search))>0 "
            "OR INSTR(fio_bbs_fold(a.source_path), fio_bbs_fold(:search))>0 "
            "OR INSTR(fio_bbs_fold(a.artifact_id), fio_bbs_fold(:search))>0 "
            "OR EXISTS(SELECT 1 FROM bbs_location_artifacts sl JOIN bbs_locations sn ON sn.location_id=sl.location_id "
            "WHERE sl.artifact_id=a.artifact_id AND INSTR(fio_bbs_fold(sn.name), fio_bbs_fold(:search))>0))"
        )
    expiry_column = ""
    if sort == "remaining":
        expiry_column = (
            f", (SELECT MIN(julianday(la.expires_utc)) {membership_scope} "
            f"AND ({_PUBLISHED}) AND NOT ({_KEPT})) AS next_expiry"
        )

    conn.create_function("fio_bbs_helper", 1, is_fio_bbs_helper_file_name, deterministic=True)
    conn.create_function('fio_bbs_fold', 1, lambda value: str(value or '').casefold(), deterministic=True)
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        total = conn.execute(f"SELECT COUNT(*) {eligible}", parameters).fetchone()[0]
        chosen = tuple(
            row[0] for row in conn.execute(
                f"SELECT a.artifact_id{expiry_column} {eligible} "
                f"ORDER BY {_SORT_CLAUSES[sort]} LIMIT :limit OFFSET :offset",
                parameters,
            )
        )
        if not chosen:
            return {"rows": (), "total": total}
        oversized = conn.execute(
            """
            SELECT la.artifact_id
            FROM bbs_location_artifacts la JOIN bbs_locations l ON l.location_id=la.location_id
            WHERE la.artifact_id IN (SELECT value FROM json_each(?))
            GROUP BY la.artifact_id HAVING COUNT(*) > ?
            LIMIT 1
            """,
            (json.dumps(chosen), MAX_ARTIFACT_MEMBERSHIPS),
        ).fetchone()
        if oversized:
            raise ValueError(f"An original exceeds the catalogue limit of {MAX_ARTIFACT_MEMBERSHIPS} location memberships.")
        rows = tuple(
            row for artifact_id in chosen
            for row in list_bbs_admin_rows(conn, artifact_id=artifact_id, limit=MAX_ARTIFACT_MEMBERSHIPS, now_utc=now)
        )
        return {"rows": rows, "total": total}
    finally:
        if owns_snapshot:
            conn.rollback()
