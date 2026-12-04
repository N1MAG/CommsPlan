"""Pure worker-side preparation for BBS access lookup and membership review."""
from freqinout.core.bbs_access_policy import (
    normalize_access_policy, refresh_access_policy, group_refresh_preview, effective_callsigns,
)


def callsign_presentation(values):
    calls = tuple(sorted(set(values)))
    return dict(callsigns=calls, text='   ·   '.join(calls), preview_text='   ·   '.join(calls[:80]))


def prepare_lookup(snapshot):
    operators = {row[0]: row for row in snapshot['operators']}
    labels = {' · '.join(filter(None, (call, name, state, 'Trusted' if trusted else 'Not trusted'))): call
              for call, name, state, trusted in snapshot['operators']}
    group_labels, members = {}, {}
    for parent, family in sorted(snapshot['families'].items()):
        by_group = dict(family.trusted_callsigns_by_group)
        for group in sorted(set(family.members) | {parent}):
            calls = tuple(family.trusted_callsigns if group == parent else by_group.get(group, ()))
            group_labels[f'{parent} / {group} · {len(calls)} trusted'] = (parent, group)
            members[(parent, group)] = calls
    role_members = {str(role): tuple(sorted(set(calls))) for role, calls in snapshot.get('roles', {}).items()}
    role_labels = {f'{role} · {len(calls)} trusted': role for role, calls in sorted(role_members.items())}
    return dict(role_members=role_members, role_labels=role_labels, role_options=tuple(role_labels),
                operators=operators, operator_labels=labels,
                operator_options=tuple(sorted(labels)), roster_group_labels=group_labels,
                group_members=members)


def prepare_access_view(snapshot, policy, *, pairs=None, roles=None, resolve=False, members=None):
    """Return detached presentation + optional candidate; no Qt or persistent mutation."""
    before = normalize_access_policy(policy)
    shown = normalize_access_policy(before)
    if pairs is not None:
        pairs = frozenset(pairs)
        shown['group_sources'] = [dict(family=family, groups=sorted(group for owner, group in pairs if owner == family))
                                  for family in sorted({family for family, _group in pairs})]
    display_roles = shown.get('role_sources', ())
    if roles is not None:
        from freqinout.core.bbs_access_policy import normalize_access_role
        display_roles = sorted({role for value in roles if (role := normalize_access_role(value))})
        if resolve:
            shown.update(version=2, role_sources=display_roles, resolved_role_callsigns=[])
        # A blocked/unavailable roster cannot resolve proposed role selectors.
        # Keep the saved policy valid and its reviewed calls visible; disclosure
        # rows may still show the requested selectors. No candidate is offered.
    if resolve:
        shown = refresh_access_policy(shown, snapshot['families'], snapshot.get('roles', {}))
    prepared = snapshot['prepared']
    groups, labels = [], dict(prepared['roster_group_labels'])
    for row in shown['group_sources']:
        for group in row['groups']:
            pair = (row['family'], group)
            available = pair in prepared['group_members']
            calls = prepared['group_members'].get(pair, ())
            if not available:
                labels[f'{pair[0]} / {pair[1]} · Saved; unavailable'] = pair
            detail = ('Proposed trusted members. Use membership changes, then Save to apply.' if resolve else
                      'Loaded trusted HF Operator members. Reviewed group access is listed separately; Refresh and review to update it.')
            if not available:
                detail = 'Group unavailable in HF Operators. Saved reviewed access is retained separately.'
            groups.append(dict(family=pair[0], group=pair[1], available=available,
                               pending=resolve, detail_text=detail, **callsign_presentation(calls)))
    role_rows, role_labels = [], dict(prepared.get('role_labels', {}))
    role_members = prepared.get('role_members', snapshot.get('roles', {}))
    for role in display_roles:
        available = role in role_members
        calls = role_members.get(role, ())
        if not available:
            role_labels[f'{role} · Saved; unavailable'] = role
        detail = ('Proposed trusted role members. Use membership changes, then Save to apply.' if resolve else
                  'Loaded trusted HF Operator members with this role, across groups. Reviewed role access is listed separately; Refresh and review to update it.')
        if not available:
            detail = 'Role unavailable in HF Operators. Saved reviewed access is retained separately.'
        role_rows.append(dict(family='Role', group=role, available=available, pending=resolve,
                              detail_text=detail, **callsign_presentation(calls)))
    diff = group_refresh_preview(before, shown)
    return dict(policy=shown, groups=tuple(groups), roles=tuple(role_rows), role_labels=role_labels,
                role_options=tuple(sorted(role_labels)), role_resolved=callsign_presentation(shown.get('resolved_role_callsigns', ())),
                group_labels=labels,
                group_options=tuple(sorted(labels)),
                effective=callsign_presentation(effective_callsigns(shown)),
                manual=callsign_presentation(shown['manual_callsigns']),
                resolved=callsign_presentation(shown['resolved_group_callsigns'] if members is None else members),
                added=callsign_presentation(diff['added']), removed=callsign_presentation(diff['removed']),
                diff=diff)
