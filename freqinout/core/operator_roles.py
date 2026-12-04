"""Shared role identity: familiar aliases plus operator-defined role names.

Role text is roster metadata, not an entitlement to SOP or radio commands.
Consumers needing a known duty must still match their explicit duty rules.
"""
GROUP_ROLE_ALIASES = {'ALT-HUB': 'HUB-ALT'}


def normalize_operator_role(value):
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return ''
    role = ' '.join(value.split()).upper()
    if not role or len(role) > 120 or not role.isprintable():
        return ''
    return GROUP_ROLE_ALIASES.get(role, role)
