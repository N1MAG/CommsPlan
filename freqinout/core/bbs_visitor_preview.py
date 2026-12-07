"""Cache-only visitor projection using the serving engine's policy functions."""
from freqinout.core.varac_bbs_vault import (
    VaultLocation, DEFAULT_GLOBAL_CODE_POLICY, parse_callsign_list,
    _sender_globally_allowed, _location_sender_allowed,
    _location_visible_in_root, _location_requires_code,
)


def project_visitor_location(location, *, sender='', default_location_id='default',
        global_allowed_callsigns=(), limit_access_enabled=False,
        global_code_policy=DEFAULT_GLOBAL_CODE_POLICY, admission_known=True, blocked=False):
    meta = dict(location.metadata or {})
    vault = VaultLocation(id=location.location_id, name=location.name, source_dir=location.source_dir,
        enabled=location.enabled, inherit_global_allowed_callsigns=bool(meta.get('inherit_global_allowed_callsigns',True)),
        allowed_callsigns=tuple(parse_callsign_list(meta.get('allowed_callsigns', ()))),
        list_in_root_menu=bool(meta.get('list_in_root_menu',True)),
        visibility_rule=str(meta.get('visibility_rule') or 'Public'), open_rule=location.access_rule)
    sender = str(sender or '').strip().upper()
    admitted = bool(sender) and admission_known and _sender_globally_allowed(sender,
        global_allowed_callsigns=global_allowed_callsigns, limit_access_enabled=limit_access_enabled)
    listed = location.enabled and (vault.id == default_location_id or _location_visible_in_root(vault,
        sender=sender, default_location_id=default_location_id, global_allowed_callsigns=global_allowed_callsigns,
        limit_access_enabled=limit_access_enabled, global_code_policy=global_code_policy))
    if sender and not admitted:
        listed = False
    can_open = admitted and not blocked and location.enabled and (vault.open_rule == 'Public' or
        _location_sender_allowed(sender, location=vault, global_allowed_callsigns=global_allowed_callsigns,
            limit_access_enabled=limit_access_enabled))
    requires_code = _location_requires_code(vault, default_location_id=default_location_id,
                                           global_code_policy=global_code_policy)
    if not location.enabled:
        entry = 'Location disabled'
    elif blocked:
        entry = 'Policy unavailable · Access blocked'
    elif not sender:
        entry = 'Enter a callsign to check'
    elif not admission_known:
        entry = 'BBS admission not checked'
    elif not admitted:
        entry = 'Denied by BBS access'
    elif not can_open:
        entry = 'Denied by location policy'
    elif requires_code:
        entry = 'Location code required · Not verified'
    else:
        entry = 'Allowed by saved policy'
    return dict(listed=bool(listed), can_preview=bool(can_open and not requires_code), entry=entry,
                directory='Default content' if listed and vault.id == default_location_id else
                'Listed' if listed else 'Disabled' if not location.enabled else
                'Direct command only' if not vault.list_in_root_menu or vault.visibility_rule == 'Hidden' else
                'Not listed for this visitor')
