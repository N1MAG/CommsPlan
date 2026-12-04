"""Recoverable SOP working copies in the existing Compose editor.

Cached widgets only. The worker-owned route review is checked again by existing
manual staging/send workers; navigation does not stage, send or record outcomes.
"""
from copy import deepcopy
from html import escape
import json
import unicodedata

from PySide6.QtCore import QTextBoundaryFinder

from freqinout.gui.ncs_compose_handoff import capture as _capture, restore as _restore

MAX_DRAFTS = 16


def require_idle(view):
    if any(bool(getattr(view,name,False)) for name in
           ('_compose_stage_inflight','_compose_send_inflight','_compose_mesh_send_inflight')):
        raise ValueError('Wait for the current staging or send result before replacing or discarding this working copy.')


def is_sop_intent(intent):
    return isinstance(intent, dict) and intent.get('source') == 'sop_work' and isinstance(intent.get('sop_context'), dict)


def draft_key(intent):
    c = intent['sop_context']
    return json.dumps([c['review']['profile_identity'], c['adoption_id'], c['occurrence_id'],
        c['attempt_id'], c['scope'], c['target'], c['tool']], separators=(',', ':'))


def capture(view):
    # The summary context owns a possibly large immutable source snapshot.
    # Retain its owner, rather than copying all traffic on the GUI thread.
    return dict(view=_capture(view), summary_context=getattr(view, '_compose_summary_context', None))


def capture_transaction(view):
    """Cached rollback state, without copying large summary-source owners."""
    snapshot = capture(view)
    names = ('_sop_compose_drafts', '_ncs_compose_drafts',
             '_sop_previous_compose_draft', '_ncs_previous_compose_draft',
             '_compose_mode_drafts', '_compose_form_draft_values',
             '_compose_form_draft_mode_keys', '_compose_spotter_expect_entries',
             '_compose_spotter_expect_loaded', '_compose_timestamp_utc',
             '_compose_last_stage_paths')
    # Draft-bank entries are replaced, never edited in place. Keep their owners
    # by reference; editor caches are small cached field dictionaries.
    owners = {'_sop_compose_drafts', '_ncs_compose_drafts'}
    previous = {'_sop_previous_compose_draft', '_ncs_previous_compose_draft'}
    attributes = {}
    for name in names:
        if hasattr(view, name):
            value = getattr(view, name)
            attributes[name] = dict(value) if name in owners else value if name in previous else deepcopy(value)
    return snapshot, names, attributes


def rollback_transaction(view, transaction):
    snapshot, names, attributes = transaction
    for name in names:
        if name in attributes:
            setattr(view, name, attributes[name])
        elif hasattr(view, name):
            delattr(view, name)
    restore(view, snapshot)
    # Generic prefill normalizes compatibility defaults. A failed handoff must
    # retain the exact original ownership envelope, not a normalized successor.
    view._compose_intent = deepcopy(snapshot['view']['intent'])
    # Restoration itself can store the active editor cache. Restore the exact
    # pre-handoff bank membership after that publication too.
    for name in names:
        if name in attributes:
            setattr(view, name, attributes[name])
        elif hasattr(view, name):
            delattr(view, name)
    view._refresh_compose_context_label()


def restore(view, snapshot, *, intent=None):
    state = deepcopy(snapshot['view'])
    if intent is not None:
        state['intent'] = deepcopy(intent)
    _restore(view, state)
    view._compose_summary_context = snapshot.get('summary_context')
    view._update_compose_preview()


def retain(view):
    intent = dict(getattr(view, '_compose_intent', {}) or {})
    if not is_sop_intent(intent) or getattr(view, '_is_shutting_down', False):
        return
    bank = getattr(view, '_sop_compose_drafts', None)
    if bank is None:
        bank = view._sop_compose_drafts = {}
    key = draft_key(intent)
    if key not in bank and len(bank) >= MAX_DRAFTS:
        raise ValueError('SOP Compose draft limit reached. Restore or explicitly finish a retained working copy before opening another.')
    snapshot = capture(view)
    snapshot['copy_number'] = _copy_number(view, bank.get(key))
    bank[key] = snapshot


def _copy_number(view, previous):
    number = previous.get('copy_number') if isinstance(previous, dict) else None
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return number
    # Session-only presentation identity, never an ownership/proof key. Keep
    # the counter monotonic even across rollback so a visible name is not reused.
    existing = [value.get('copy_number', 0) for value in getattr(view, '_sop_compose_drafts', {}).values()
                if isinstance(value, dict) and isinstance(value.get('copy_number'), int)]
    number = max(int(getattr(view, '_sop_copy_sequence', 0)), *existing, 0) + 1
    view._sop_copy_sequence = number
    return number


def begin_handoff(view, intent):
    require_idle(view)
    bank = getattr(view, '_sop_compose_drafts', None)
    if bank is None:
        bank = view._sop_compose_drafts = {}
    key = draft_key(intent)
    previous = dict(getattr(view, '_compose_intent', {}) or {})
    current_key = draft_key(previous) if is_sop_intent(previous) else None
    needed = {value for value in (key, current_key) if value is not None and value not in bank}
    if len(bank) + len(needed) > MAX_DRAFTS:
        raise ValueError('SOP Compose draft limit reached; existing working copies are retained.')
    if is_sop_intent(previous):
        retain(view)
    elif hasattr(view, '_sop_previous_compose_draft'):
        # Never replace a second unrelated draft while an earlier one is
        # suspended. The explicit Restore previous draft route remains exposed.
        raise ValueError('Another Compose draft is active. Save it or use Restore previous draft before opening SOP work here.')
    else:
        if previous.get('source') == 'js8_ncs':
            from freqinout.gui.ncs_compose_handoff import retain as retain_ncs
            retain_ncs(view)
        view._sop_previous_compose_draft = capture(view)
    bank.setdefault(key, None)  # Reserve capacity before the new editor opens.
    return bank.get(key)


def prepare_new(view, intent):
    """Start a separate blank report, preserving the captured previous work."""
    view._compose_summary_context = None
    view._reset_compose_draft(status_text='SOP report draft opened. Review the wording and destination before staging or sending.')
    context = intent['sop_context']
    if context['tool'] == 'js8':
        view.compose_js8_target_edit.setText(context['target'])
        view.compose_js8_plain_text_edit.clear()
    else:
        entries = list(view._compose_family_entries_cache)
        if not any(entry.get('kind') == 'standard' for entry in entries):
            entries.insert(0, dict(kind='standard', key='STANDARD', label='Standard Blank'))
        view._apply_compose_family_entries(entries)
        for index in range(view.compose_family_combo.count()):
            entry = view.compose_family_combo.itemData(index)
            if isinstance(entry, dict) and entry.get('kind') == 'standard':
                view.compose_family_combo.setCurrentIndex(index)
                break
        if view._compose_template_kind != 'blank':
            view._on_compose_family_changed()
        view._compose_set_widget_value('TO', context['target'])
        view._compose_set_widget_value('SUBJECT', str(intent.get('title') or 'SOP report'))
        view._compose_set_widget_value('MESSAGE', '')
        view.compose_report_title_edit.setText('SOP_Report')
    view._compose_intent = deepcopy(intent)
    view._store_compose_form_draft()
    view._store_compose_mode_draft(str(view._compose_mode))
    view._update_compose_preview()


def restore_previous(view):
    previous = getattr(view, '_sop_previous_compose_draft', None)
    if previous is None:
        return False
    require_idle(view)
    transaction=capture_transaction(view)
    view._begin_compose_update();completed=False
    try:
        retain(view)
        restore(view, previous)
        del view._sop_previous_compose_draft
        view._refresh_compose_context_label()
        completed=True
    except Exception:
        rollback_transaction(view,transaction)
        raise
    finally:
        view._end_compose_update(flush=completed)
    return True


def return_to_work(view):
    intent = dict(getattr(view, '_compose_intent', {}) or {})
    if not is_sop_intent(intent):
        return False
    retain(view)
    callback = getattr(view.window(), 'return_to_sop_work', None)
    if callable(callback):
        result = callback(deepcopy(intent['sop_context']), return_key=str(intent.get('sop_return_key') or ''))
        if result is False:
            view._set_compose_status('The original SOP work window is closed or unavailable. Open SOP → SOP work; this report draft is retained.', role='warning')
    else:
        view._set_compose_status('SOP work is unavailable in this window; your working copy is retained.', role='warning')
    return True


def retained_label(snapshot):
    from datetime import datetime,timezone
    intent=snapshot['view']['intent'];context=intent['sop_context']
    try:
        stamp=datetime.fromisoformat(context['review']['reviewed_utc']).astimezone(timezone.utc).strftime('%d %b %H:%M:%S UTC')
    except (KeyError,TypeError,ValueError):
        stamp='Earlier review'
    return ' · '.join((_plain_display_text(str(intent.get('title') or 'SOP report')),
        _plain_display_text(str(context.get('target') or '')),
        'JS8Call' if context.get('tool')=='js8' else 'FLMsg / FLAmp',stamp))


def _grapheme_prefix(text, count):
    """Qt boundaries use UTF-16 offsets; Python slices count Unicode points."""
    encoded = text.encode('utf-16-le')
    boundary = QTextBoundaryFinder(QTextBoundaryFinder.Grapheme, text)
    boundary.setPosition(len(text[:count].encode('utf-16-le')) // 2)
    if not boundary.isAtBoundary():
        boundary.toPreviousBoundary()
    return encoded[:boundary.position() * 2].decode('utf-16-le')


def _plain_display_text(value):
    # Bound work before scanning and strip visual control/bidi formatting while
    # preserving emoji joiners. Do not truncate inside the last scanned cluster.
    safe = ''.join(' ' if unicodedata.category(char) in {'Cc', 'Cs'} or
                   (unicodedata.category(char) == 'Cf' and char not in '\u200c\u200d')
                   else char for char in value[:2048])
    if len(value) > 2048 and safe:
        boundary = QTextBoundaryFinder(QTextBoundaryFinder.Grapheme, safe)
        boundary.toEnd()
        boundary.toPreviousBoundary()
        safe = safe.encode('utf-16-le')[:boundary.position() * 2].decode('utf-16-le')
    return ' '.join(safe.split())


def retained_preview(snapshot):
    """Bounded plain-text excerpt from the retained editor, never source metadata."""
    state = snapshot.get('view') or {}
    if not isinstance(state, dict):
        return 'Preview unavailable'
    context = (state.get('intent') or {}).get('sop_context') or {}
    if context.get('tool') == 'js8':
        fields = state.get('draft') or {}
        value = fields.get('text') if isinstance(fields, dict) else None
    else:
        fields = state.get('fields') or {}
        value = fields.get('MESSAGE') if isinstance(fields, dict) else None
    if not isinstance(value, str):
        return 'Preview unavailable'
    text = _plain_display_text(value)
    if not text:
        return 'Empty report' if len(value) <= 2048 and not value.strip() else 'No readable preview'
    return _grapheme_prefix(text, min(95, len(text))).rstrip() + '…' if len(text) > 96 or len(value) > 2048 else text


def retained_description(snapshot, *, current=False):
    label = f"Copy {snapshot['copy_number']}" if snapshot.get('copy_number') else 'SOP copy'
    preview = 'Current copy · review the text in the editor' if current else retained_preview(snapshot)
    return label + ' · ' + retained_label(snapshot) + '\n' + preview


def restore_retained(view,key):
    """Explicit cached recovery, keeping the original proof and attempt."""
    snapshot=getattr(view,'_sop_compose_drafts',{}).get(key)
    if snapshot is None:
        raise ValueError('That retained SOP draft is no longer available. Your current editor is unchanged.')
    current=dict(getattr(view,'_compose_intent',{}) or {})
    if is_sop_intent(current) and draft_key(current)==key:
        return True
    require_idle(view)
    if not is_sop_intent(current) and hasattr(view,'_sop_previous_compose_draft'):
        raise ValueError('Another Compose draft is active. Save it or restore the previous draft before replacing it with a retained SOP copy.')
    transaction=capture_transaction(view)
    view._begin_compose_update();completed=False
    try:
        if is_sop_intent(current):
            retain(view)
        else:
            if current.get('source')=='js8_ncs':
                from freqinout.gui.ncs_compose_handoff import retain as retain_ncs
                retain_ncs(view)
            view._sop_previous_compose_draft=capture(view)
        restore(view,snapshot)
        view._refresh_compose_context_label()
        completed=True
    except Exception:
        rollback_transaction(view,transaction)
        raise
    finally:
        view._end_compose_update(flush=completed)
    view._set_compose_status('Retained SOP report restored. Its original contact review is checked before staging or sending.',role='info')
    return True


def discard_retained(view,key):
    current=dict(getattr(view,'_compose_intent',{}) or {})
    if is_sop_intent(current) and draft_key(current)==key:
        return discard_current(view)
    bank=getattr(view,'_sop_compose_drafts',{})
    if key not in bank:
        return False
    bank.pop(key)
    view._refresh_compose_context_label()
    view._set_compose_status('Selected retained SOP draft discarded. Saved, staged and current reports are unchanged.',role='info')
    return True


def refresh_retained_menu(view):
    menu=getattr(view,'_sop_retained_menu',None)
    if menu is None:return
    count=sum(snapshot is not None for snapshot in getattr(view,'_sop_compose_drafts',{}).values())
    menu.setTitle('SOP report drafts ('+str(count)+', this session)')
    menu.menuAction().setToolTip('Working copies kept while CommsPlan is open. Save a report to keep it after restarting.')
    menu.menuAction().setVisible(bool(count));menu.setEnabled(bool(count))


def populate_retained_menu(view):
    """At most sixteen cached entries; reuse menus instead of typing-time churn."""
    from PySide6.QtCore import Qt
    menu=view._sop_retained_menu
    snapshots={key:value for key,value in getattr(view,'_sop_compose_drafts',{}).items() if value is not None}
    slots=view._sop_retained_menu_slots
    for key in list(slots):
        if key not in snapshots:
            child=slots.pop(key);menu.removeAction(child.menuAction());child.deleteLater()
    current=dict(getattr(view,'_compose_intent',{}) or {})
    active=draft_key(current) if is_sop_intent(current) else None
    em=max(1,view.fontMetrics().horizontalAdvance('M'))
    screen=view.screen();limit=min(em*50,screen.availableGeometry().width()-em*4) if screen else em*50
    for key,snapshot in snapshots.items():
        if not snapshot.get('copy_number'):
            # Recover a legacy in-memory snapshot without touching its report,
            # proof, key or summary-context owner. Normal retain assigns this.
            snapshot = dict(snapshot, copy_number=_copy_number(view, snapshot))
            view._sop_compose_drafts[key] = snapshot
        child=slots.get(key)
        if child is None:
            child=menu.addMenu('');slots[key]=child
            child._restore_action=child.addAction('Restore copy',lambda checked=False,k=key:view._restore_retained_sop_copy(k))
            child.addAction('Discard copy…',lambda checked=False,k=key:view._discard_retained_sop_copy(k))
        selected = key == active
        full = retained_description(snapshot, current=selected)
        context = snapshot['view']['intent']['sop_context']
        title = _plain_display_text(str(snapshot['view']['intent'].get('title') or 'SOP report'))
        target = _plain_display_text(str(context.get('target') or ''))
        metadata = ' · '.join((title, target,
                              'JS8Call' if context.get('tool') == 'js8' else 'FLMsg / FLAmp'))
        preview = 'Current copy' if selected else retained_preview(snapshot)
        prefix = f"Copy {snapshot['copy_number']} · "
        separator = ' — '
        metrics = view.fontMetrics()
        remaining = max(em * 2, limit - metrics.horizontalAdvance(prefix + separator))
        # Reserve visible space for the beginning of the excerpt, even when
        # several copies have the same long title. Metadata can elide separately.
        preview_width = min(metrics.horizontalAdvance(preview) + em, max(em, remaining // 2))
        text = (prefix + metrics.elidedText(metadata, Qt.ElideMiddle, max(em, remaining - preview_width))
                + separator + (preview if selected else metrics.elidedText(preview, Qt.ElideRight, preview_width)))
        child.setTitle(text.replace('&','&&'))
        # QAction tooltips auto-detect rich text; escape all user wording rather
        # than interpreting markup or loading resources from a report excerpt.
        child.menuAction().setToolTip('<qt>' + escape(full).replace('\n', '<br/>') + '</qt>')
        menu.setToolTipsVisible(True)
        child._restore_action.setEnabled(key!=active)
    refresh_retained_menu(view)


def begin_navigation(host, work_view, intent):
    """Hide owned dialogs only after Compose confirms successful prefill."""
    import uuid
    import weakref
    from PySide6.QtCore import QTimer
    registry = getattr(host, '_sop_work_returns', None)
    if registry is None:
        registry = host._sop_work_returns = {}
    key = getattr(work_view, '_sop_return_key', None) or str(uuid.uuid4())
    registry[key] = weakref.ref(work_view)
    work_view._sop_return_key = key
    navigation_id = str(uuid.uuid4())
    work_view._sop_navigation_pending = navigation_id
    work_view.set_busy(True)
    incoming = deepcopy(intent)
    incoming['sop_return_key'] = key
    incoming['sop_navigation_id'] = navigation_id

    def resume():
        context = getattr(work_view, '_sop_return_context', None)
        if context is not None:
            resume_navigation(host, context, return_key=key)
        else:
            work_view.show(); work_view.raise_(); work_view.activateWindow()
    work_view._resume_sop_work = resume

    def remove(*_):
        reference = registry.get(key)
        if reference is not None and reference() is work_view:
            registry.pop(key, None)
    if not getattr(work_view, '_sop_return_cleanup_connected', False):
        work_view.finished.connect(remove)
        work_view._sop_return_cleanup_connected = True

    def timeout():
        if getattr(work_view, '_sop_navigation_pending', None):
            work_view._sop_navigation_pending = None
            work_view.set_busy(False)
            work_view.contacts.set_stale('Compose did not confirm opening. Your SOP drafts are retained; review again before retrying.')
    timer = getattr(work_view, '_sop_navigation_timer', None)
    if timer is None:
        timer = work_view._sop_navigation_timer = QTimer(work_view)
        timer.setSingleShot(True); timer.timeout.connect(timeout)
    timer.start(15000)
    try:
        host.open_messages_section('compose', compose_intent=incoming)
    except Exception:
        work_view._sop_navigation_pending = None
        timer.stop()
        work_view.set_busy(False)
        raise


def complete_navigation(host, intent):
    import weakref
    from shiboken6 import isValid
    from PySide6.QtWidgets import QDialog
    key = str(intent.get('sop_return_key') or '')
    reference = getattr(host, '_sop_work_returns', {}).get(key)
    view = reference() if reference else None
    if view is None or not isValid(view) or view._sop_work_controller.closed:
        return
    if getattr(view, '_sop_navigation_pending', None) != intent.get('sop_navigation_id'):
        return
    context = intent['sop_context']
    flow = view._sop_work_controller
    if (flow.profile != context['review']['profile_identity'] or flow.context != context['adoption_id']
            or view.selected_task_id() != context['occurrence_id'] or flow.route_review != context['review']):
        view._sop_navigation_pending = None; view.set_busy(False)
        view.contacts.set_stale('The selected SOP task changed while Compose opened. Its working copy is retained.')
        return
    ancestors = []
    owner = view.parent()
    while owner is not None and owner is not host:
        if isinstance(owner, QDialog) and owner.isVisible():
            ancestors.append(weakref.ref(owner))
        owner = owner.parent()
    view._sop_hidden_ancestors = ancestors
    view._sop_return_context = deepcopy(context)
    view._sop_navigation_pending = None
    view._sop_navigation_timer.stop()
    view.set_busy(False)
    view.hide()
    for reference in ancestors:
        owner = reference()
        if owner is not None and isValid(owner): owner.hide()


def resume_navigation(host, context, *, return_key=''):
    from shiboken6 import isValid
    reference = getattr(host, '_sop_work_returns', {}).get(str(return_key))
    view = reference() if reference else None
    if view is None or not isValid(view) or view._sop_work_controller.closed:
        return False
    original = getattr(view, '_sop_return_context', None)
    if original is None or any(context.get(key) != original.get(key) for key in
            ('adoption_id', 'occurrence_id', 'attempt_id', 'traffic_db_path', 'settings_db_path')):
        return False
    viewer = getattr(host, 'message_viewer_tab', None)
    if viewer is not None:
        retain(viewer)
    index = getattr(host, '_screen_index_by_label', {}).get('SOP', -1)
    if index >= 0 and callable(getattr(host, '_set_screen', None)):
        host._set_screen(index)
    for reference in reversed(getattr(view, '_sop_hidden_ancestors', ())):
        owner = reference()
        if owner is not None and isValid(owner): owner.show()
    view.show(); view.raise_(); view.activateWindow()
    view.set_status('Returned from Compose. The working copy is retained; record your own outcome only when appropriate.')
    return True


def accepts_navigation(host, intent):
    from shiboken6 import isValid
    reference = getattr(host, '_sop_work_returns', {}).get(str(intent.get('sop_return_key') or ''))
    view = reference() if reference else None
    return bool(view is not None and isValid(view) and not view._sop_work_controller.closed
        and getattr(view, '_sop_navigation_pending', None) == intent.get('sop_navigation_id')
        and view._sop_work_controller.route_review == intent.get('sop_context', {}).get('review'))


def failed_navigation(host, intent, reason):
    if not accepts_navigation(host, intent):
        return
    view = host._sop_work_returns[str(intent['sop_return_key'])]()
    view._sop_navigation_pending = None
    view._sop_navigation_timer.stop()
    view.set_busy(False)
    view.contacts.set_stale(str(reason or 'Compose did not open; your working copy is retained.'))


def discard_current(view):
    """Explicit confirmed discard only; saved/staged reports remain untouched."""
    intent = dict(getattr(view, '_compose_intent', {}) or {})
    if not is_sop_intent(intent):
        return False
    require_idle(view)
    transaction=capture_transaction(view)
    view._begin_compose_update();completed=False
    try:
        previous = getattr(view, '_sop_previous_compose_draft', None)
        if previous is not None:
            restore(view, previous)
            del view._sop_previous_compose_draft
        else:
            view._compose_intent = {}
            view._reset_compose_draft(status_text='SOP working copy discarded. Saved reports are unchanged.')
        getattr(view, '_sop_compose_drafts', {}).pop(draft_key(intent), None)
        view._refresh_compose_context_label()
        completed=True
    except Exception:
        rollback_transaction(view,transaction)
        raise
    finally:
        view._end_compose_update(flush=completed)
    callback = getattr(view.window(), 'return_to_sop_work', None)
    if callable(callback):
        if callback(intent['sop_context'], return_key=str(intent.get('sop_return_key') or '')) is False:
            view._set_compose_status('SOP copy discarded. The original work window is unavailable; open SOP → SOP work to continue.',role='info')
    return True
