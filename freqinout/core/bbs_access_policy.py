"""Explicit access intent and reviewed roster snapshots; no native side effects."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from collections.abc import Mapping

from freqinout.core.operator_groups import build_operator_group_families, _row_groups, _infer_parent_from_groups
from freqinout.core.varac_bbs_sources import normalize_group_source_selections
from freqinout.core.operator_roles import normalize_operator_role as normalize_access_role


def _calls(value):
    if isinstance(value, str):
        value = re.split(r"[,;\s]+", value)
    if not isinstance(value, (list, tuple, set)):
        return []
    return sorted({str(v).strip().upper() for v in value if re.fullmatch(r"[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*", str(v).strip())})


def normalize_access_policy(value, legacy_callsigns=()):
    if value is None or (isinstance(value, str) and not value.strip()):
        return dict(version=1, manual_callsigns=_calls(legacy_callsigns), group_sources=[], resolved_group_callsigns=[])
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            raise ValueError("Saved BBS membership is damaged. Review access before saving.")
    if not isinstance(value, Mapping):
        raise ValueError('Saved BBS membership must be a policy object. Review access before saving.')
    version = value.get('version')
    if type(version) is not int or version not in (1, 2):
        raise ValueError("Unsupported BBS membership version. Use a compatible CommsPlan version.")
    result = dict(version=1, manual_callsigns=_calls(value.get("manual_callsigns")),
                group_sources=normalize_group_source_selections(value.get("group_sources")),
                resolved_group_callsigns=_calls(value.get("resolved_group_callsigns")))
    if version == 2:
        sources = value.get('role_sources')
        calls = value.get('resolved_role_callsigns')
        if (not isinstance(sources, list) or not isinstance(calls, list)
                or any(not normalize_access_role(role) for role in sources)
                or any(not isinstance(call, str) or _calls([call]) != [call.strip().upper()] for call in calls)):
            raise ValueError('Saved role membership is damaged. Review the policy before applying access.')
        roles = sorted({normalize_access_role(role) for role in sources})
        if calls and not roles:
            raise ValueError('Reviewed role access has no selected role. Refresh and review membership.')
        if roles:
            result.update(version=2, role_sources=roles, resolved_role_callsigns=_calls(calls))
    return result


def effective_callsigns(policy):
    p = normalize_access_policy(policy)
    return sorted(set(p["manual_callsigns"]) | set(p["resolved_group_callsigns"]) | set(p.get('resolved_role_callsigns', ())))


def access_policy_description(policy, legacy_callsigns=()):
    """Describe saved intent, never live roster membership or native enforcement."""
    p = normalize_access_policy(policy, legacy_callsigns)
    lines = []
    if p["manual_callsigns"]:
        lines.append("Manually allowed stations: " + ", ".join(p["manual_callsigns"]))
    if p["group_sources"]:
        groups = [f"{source['family']} / {group}" if group != source['family'] else group
                  for source in p["group_sources"] for group in source["groups"]]
        lines.append("Trusted operators in selected groups: " + "; ".join(groups))
        calls = p["resolved_group_callsigns"]
        lines.append(f"Reviewed group stations ({len(calls)}): " + (", ".join(calls) or "None"))
        lines.append("Saved membership snapshot; roster changes require Refresh, review and Save.")
    if p.get('role_sources'):
        lines.append('Trusted operators with selected roles: ' + ', '.join(p['role_sources']))
        calls = p['resolved_role_callsigns']
        lines.append(f"Reviewed role stations ({len(calls)}): " + (', '.join(calls) or 'None'))
        lines.append('Saved role snapshot; roster changes require Refresh, review and Save.')
    return "\n".join(lines)


def validate_location_access(access_rule, metadata):
    """Reject a new empty restriction: legacy empty lists mean unrestricted."""
    if ("Allowed callsigns" in str(access_rule)
            and not metadata.get("inherit_global_allowed_callsigns", True)
            and not _calls(metadata.get("allowed_callsigns", ()))):
        raise ValueError("Choose at least one allowed station before saving callsign-restricted access. "
                         "An empty list cannot restrict access.")


def refresh_access_policy(policy, families, roles=None):
    p = normalize_access_policy(policy)
    resolved = set()
    for source in p["group_sources"]:
        family = families.get(source["family"])
        if family is None:
            continue
        by_group = dict(family.trusted_callsigns_by_group)
        for group in source["groups"]:
            # Resolve inside the selected family, not across same-named subgroups.
            resolved.update(family.trusted_callsigns if group == family.parent else by_group.get(group, ()))
    p["resolved_group_callsigns"] = _calls(list(resolved))
    if p.get('role_sources'):
        if roles is None:
            raise ValueError('HF Operator role data is unavailable. Reviewed access was not changed.')
        p['resolved_role_callsigns'] = _calls([call for role in p['role_sources'] for call in roles.get(role, ())])
    return p


def group_refresh_preview(old, new):
    before, after = set(effective_callsigns(old)), set(effective_callsigns(new))
    return dict(added=sorted(after-before), removed=sorted(before-after), unchanged=sorted(before & after))


def _load_access_rows(db_path):
    """Read-only bounded snapshot, including older roster schemas; errors propagate."""
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError("HF Operators database is unavailable")
    deadline = time.monotonic() + 5
    with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(operator_checkins)")}
        if not {"callsign", "trusted"} <= columns:
            raise ValueError("HF Operators trust data is unavailable")
        wanted = ("callsign", "groups_json", "group1", "group2", "group3", "trusted",
                  "roster_parent_group", "roster_region", "group_role", "tier", "state", "name", "first_name", "last_name")
        projection = ",".join(f'"{c}"' if c in columns else f"'' AS {c}" for c in wanted)
        rows = conn.execute(f"SELECT {projection} FROM operator_checkins ORDER BY callsign LIMIT 50001").fetchall()
        if len(rows) > 50000:
            raise ValueError("HF Operators roster exceeds the safe review limit; narrow the roster first")
    records = [dict(zip(wanted, row)) for row in rows]
    for row in records:
        try:
            row["trusted"] = int(row["trusted"] or 0) != 0
        except (TypeError, ValueError):
            row["trusted"] = False
    return records


def _access_families_from_rows(records):
    baseline = build_operator_group_families(records)
    supplemental = []
    for row in records:
        groups = _row_groups(row)
        if row["roster_parent_group"] or _infer_parent_from_groups(groups):
            continue
        # Ordinary HF history groups need not carry imported roster hierarchy.
        # Join a uniquely known family, otherwise expose the group independently.
        for group in groups:
            owners = [name for name, family in baseline.items() if group in family.members]
            supplemental.append(dict(row, roster_parent_group=owners[0] if len(owners) == 1 else group,
                                     groups_json=json.dumps([group]), group1="", group2="", group3=""))
    return build_operator_group_families(records + supplemental)


def load_access_families(db_path):
    return _access_families_from_rows(_load_access_rows(db_path))


def _access_roles_from_rows(rows):
    roles = {}
    for row in rows:
        role = normalize_access_role(row.get('group_role'))
        if role:
            roles.setdefault(role, set())
            if row.get('trusted'):
                roles[role].update(_calls([row.get('callsign')]))
    return {role: tuple(sorted(calls)) for role, calls in sorted(roles.items())}


def load_access_membership(db_path):
    """Groups and roles from one bounded read; only trusted derived members."""
    rows = _load_access_rows(db_path)
    return dict(families=_access_families_from_rows(rows), roles=_access_roles_from_rows(rows))


def load_access_lookup(db_path):
    """One bounded read supplies both explicit operator and trusted-group lookup."""
    rows = _load_access_rows(db_path)
    operators = {}
    for row in rows:
        calls = _calls([row.get('callsign')])
        if not calls:
            continue
        call = calls[0]
        name = str(row.get('name') or '').strip() or ' '.join(
            str(row.get(k) or '').strip() for k in ('first_name','last_name')).strip()
        state = str(row.get('state') or '').strip().upper()
        previous = operators.get(call)
        value = (call, name, state, bool(row['trusted']))
        if previous is None or (len(name), state, name) > (len(previous[1]), previous[2], previous[1]):
            operators[call] = value
        if previous is not None:
            selected = operators[call]
            operators[call] = (*selected[:3], previous[3] or value[3])
    snapshot = dict(families=_access_families_from_rows(rows), roles=_access_roles_from_rows(rows),
                    operators=tuple(operators[k] for k in sorted(operators)))
    from freqinout.core.bbs_access_presentation import prepare_lookup
    snapshot['prepared'] = prepare_lookup(snapshot)
    return snapshot
