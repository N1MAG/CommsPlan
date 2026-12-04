"""Read-only evidence for the currently published generated BBS helpers.

Call on the catalogue worker, never from a render or resize path. Observed
means a live file was verified against an endpoint-specific serving receipt; it
does not establish native VarAC enforcement or availability on the air.
"""
from __future__ import annotations

from freqinout.core.varac_bbs_vault import (
    _manifest_path_for, _owned_live_file, _resolve_path, _safe_live_name,
    compute_default_managed_root, load_vault_runtime_state, read_publish_manifest,
)

MAX_HELPERS = 200
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_DIRECTORY_ENTRIES = 10000


def _bounded_manifest(path):
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError('Serving manifest exceeds verification limit')
    except FileNotFoundError:
        return []
    return read_publish_manifest(path)


def _bounded_names(live):
    if not live.is_dir():
        return set()
    names = set()
    for index, path in enumerate(live.iterdir()):
        if index >= MAX_DIRECTORY_ENTRIES:
            raise ValueError('Live BBS folder exceeds collision verification limit')
        names.add(path.name.casefold())
    return names


def prepare_helper_status(profiles):
    """Return one bounded, read-only status record per configured radio."""
    results = []
    for profile in profiles:
        try:
            radio_id = profile.get('id')
            name = str(profile.get('name') or f'Radio {radio_id}')
            state = load_vault_runtime_state(profile.get('varac_bbs_vault_runtime_state_v1'))
            scope = state.current_view_label
            if state.current_session_callsign:
                scope += f' · Session {state.current_session_callsign}'
            result = dict(radio_id=radio_id, name=name, status='unverified', scope=scope,
                          helpers=[], detail='')
            summary = str(profile.get('varac_bbs_vault_last_summary') or '').strip()
            error = str(state.last_error or '').strip()
            evidence = ' · '.join(part for part in (summary, error) if part)
            if not profile.get('varac_bbs_vault_enabled', False):
                result.update(status='disabled', detail=evidence or 'Managed BBS publishing is disabled.')
            elif not str(profile.get('varac_bbs_dir') or '').strip():
                result.update(status='not configured', detail=evidence or 'Live BBS folder is not configured.')
            else:
                live = _resolve_path(profile.get('varac_bbs_dir'))
                configured_root = str(profile.get('varac_bbs_vault_managed_root') or '').strip()
                root = configured_root or compute_default_managed_root(profile.get('varac_bbs_dir'))
                expected = _manifest_path_for(root, profile.get('varac_bbs_dir'))
                recorded = _resolve_path(state.last_publish_manifest_path)
                if recorded is not None and recorded.resolve() != expected.resolve():
                    result['detail'] = 'Serving receipt does not match this radio endpoint.'
                    if evidence:
                        result['detail'] += ' · ' + evidence
                else:
                    try:
                        receipts = [entry for entry in _bounded_manifest(expected)
                                    if entry.source_name.startswith('@virtual/')]
                        expected_path = expected.with_suffix('.expected.json')
                        intended = [entry for entry in _bounded_manifest(expected_path)
                                    if entry.source_name.startswith('@virtual/')]
                        legacy = not intended
                        candidates = receipts if legacy else intended
                        by_name = {entry.live_name: entry for entry in receipts}
                        names = None
                        for entry in candidates[:MAX_HELPERS]:
                            if not _safe_live_name(entry.live_name):
                                raise ValueError('Unsafe helper receipt name')
                            receipt = by_name.get(entry.live_name)
                            same = (receipt is not None and receipt.source_name == entry.source_name
                                    and bool(entry.sha256) and receipt.sha256 == entry.sha256)
                            if legacy:
                                same = receipt is not None
                            target = live / entry.live_name
                            if same and _owned_live_file(target, receipt):
                                status = 'observed'
                            else:
                                # Enumerate only when a receipt is absent or ownership fails.
                                # This detects casefold collisions even on Linux.
                                if names is None:
                                    names = _bounded_names(live)
                                exists = entry.live_name.casefold() in names
                                if receipt is not None and not same and exists and _owned_live_file(target, receipt):
                                    status = 'unverified'  # Receipt belongs to a different intended version.
                                else:
                                    status = 'collision' if exists else 'missing'
                            result['helpers'].append(dict(name=entry.live_name, status=status))
                        truncated = len(candidates) > MAX_HELPERS
                        statuses = {item['status'] for item in result['helpers']}
                        result['status'] = ('blocked' if error else 'collision' if 'collision' in statuses else
                                            'missing' if 'missing' in statuses else
                                            'unverified' if legacy or truncated or 'unverified' in statuses else 'observed')
                        parts = [evidence] if evidence else []
                        if legacy:
                            parts.append('Expected helper set unavailable; serving scope is unverified.')
                        if truncated:
                            parts.append(f'Only the first {MAX_HELPERS} helper receipts are shown.')
                        result['detail'] = ' · '.join(parts)
                    except (OSError, ValueError, TypeError) as exc:
                        result.update(status='unverified', helpers=[], detail=f'Could not verify helper receipts: {exc}')
        except Exception as exc:
            # One malformed profile must not prevent the other radios from loading.
            try:
                radio_id = profile.get('id')
                name = str(profile.get('name') or f'Radio {radio_id}')
            except Exception:
                radio_id, name = None, 'Unknown radio'
            result = dict(radio_id=radio_id, name=name, status='unverified', scope='',
                          helpers=[], detail=f'Could not verify radio state: {exc}')

        results.append(result)
    return tuple(results)
