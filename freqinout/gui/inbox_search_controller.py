"""Inbox saved-search snapshots and one bounded worker lane."""
from __future__ import annotations

from contextlib import ExitStack

from PySide6.QtCore import QObject, QSignalBlocker, QThread, Signal, Qt
from freqinout.core.inbox_search_profiles import manage_inbox_searches, normalize_search
from freqinout.gui.qt_worker_retirement import manage_worker_lifetime


def capture_search(tab):
    if getattr(tab, '_ops_traffic_message_ids', None) is not None:
        raise ValueError('Leave the Ops traffic view before saving an Inbox search.')
    conditions, keywords, mode = tab._content_filter_values()
    return normalize_search(dict(
        focus=tab._inbox_focus, age=tab.received_filter.currentData(),
        groups=(sorted(v) if (v := tab._selected_message_groups()) is not None else None),
        sources=(sorted(v) if (v := tab._selected_message_sources()) is not None else None),
        show_all_groups=tab._show_all_message_groups_enabled(), search=tab.rcv_search.text(),
        type=tab.type_filter.currentText(), status=tab.status_filter.currentText(),
        **{'from': tab.from_filter.currentText(), 'to': tab.to_filter.currentText()},
        hide_types=sorted(tab._excluded_msg_types), watch=tab.watch_filter.selection(),
        conditions=list(conditions), keywords=list(keywords), keyword_mode=mode,
        intel_status=tab._intel_status_filter or '', intel_topic=tab._intel_topic_filter or '',
        traffic_action=tab._traffic_action_filter or '',
        map_context={k: v for k, v in (getattr(tab, '_map_context_filter', {}) or {}).items()
                     if k in ('state_filter', 'grid_filter', 'fema_region_filter', 'concern_only')}))


def apply_search(tab, criteria):
    value = normalize_search(criteria)
    if value['watch'] is not None and not tab._projection_primary_enabled:
        raise ValueError('Watch filtering is unavailable in this Inbox mode. Previous filters are retained.')
    # Validate before any mutation. A missing exact watch remains an unavailable
    # ID and matches no traffic; it is never converted to All/Any active.
    controls = [tab.received_filter, tab.rcv_search, tab.type_filter, tab.status_filter,
                tab.from_filter, tab.to_filter, tab.operating_group_filter, tab.source_filter,
                tab.show_all_message_groups_chk, tab.watch_filter, tab.content_filters]
    with ExitStack() as stack:
        for control in controls:
            stack.enter_context(QSignalBlocker(control))
        tab._filter_timer.stop()
        tab._leave_ops_traffic_scope()
        tab._close_message_reader_for_scope_change()
        tab._inbox_focus = value['focus']
        age = tuple(value['age']) if isinstance(value['age'], list) else value['age']
        index = tab.received_filter.findData(age)
        if index < 0:
            # Retain legacy/custom exact periods rather than substituting a new age.
            label = (f'Saved age band: {age[0]}–{age[1]} seconds' if isinstance(age, tuple)
                     else f'Saved received period: {age} seconds')
            tab.received_filter.addItem(label, age); index = tab.received_filter.count() - 1
        tab.received_filter.setCurrentIndex(index)
        tab.show_all_message_groups_chk.setChecked(value['show_all_groups'])
        tab.rcv_search.setText(value['search'])
        for key, combo in [('type', tab.type_filter), ('status', tab.status_filter),
                           ('from', tab.from_filter), ('to', tab.to_filter)]:
            text = value[key] or {'type': 'MSG Type...', 'status': 'Status...'}.get(key, '')
            index = combo.findText(text)
            if index < 0:
                combo.addItem(text); index = combo.count() - 1
            combo.setCurrentIndex(index)
        for key, control in [('groups', tab.operating_group_filter), ('sources', tab.source_filter)]:
            selected = value[key]
            options = list(control._options)
            existing = {v for v, _ in options}
            for item in selected or ():
                if item not in existing:
                    options.append((item, item + ' (saved selection)'))
            control.set_options(options)
            control.set_selected_values([v for v, _ in options] if selected is None else selected)
            # Keep exact constraints even when current options collapse to the saved
            # set or omit an old group. The user's next change to that control clears
            # its override. This prevents silent broadening on refreshed discovery.
            setattr(tab, '_saved_search_' + key, None if selected is None else tuple(selected))
        tab._excluded_msg_types = set(value['hide_types'])
        tab.watch_filter.set_selection(value['watch'])
        tab.content_filters.set_filters(value['conditions'], value['keywords'], value['keyword_mode'],
                                        pending=tab.content_filters.pending_text())
        tab._intel_status_filter = value['intel_status']
        tab._intel_topic_filter = value['intel_topic']
        tab._traffic_action_filter = value['traffic_action']
        tab._map_context_filter = dict(value['map_context'])
        tab._sync_inbox_focus_buttons()
        tab._update_excluded_types_button_state()
        tab._refresh_basic_filter_button_texts()
    tab._arrange_inbox_advanced_filters()
    for combo in (tab.type_filter, tab.status_filter, tab.from_filter, tab.to_filter):
        tab._fit_filter_combo_popup(combo)
    tab._on_content_filter_changed()  # One dispatch, including legacy preparation.


class _SearchWorker(QObject):
    finished = Signal(object)

    def __init__(self, db, action, arguments):
        super().__init__()
        self.db, self.action, self.arguments = db, action, arguments

    def run(self):
        try:
            result = manage_inbox_searches(self.db, self.action, **self.arguments)
            self.finished.emit(dict(result=result, error=''))
        except Exception as exc:
            self.finished.emit(dict(result=None, error=str(exc)))


class InboxSearchController(QObject):
    def __init__(self, tab, ui):
        super().__init__(tab)
        self.tab, self.ui = tab, ui
        self.records = {}
        self.current = ''
        self.thread = self.worker = None
        self.stopping = False
        self.action = ''
        self.loaded = False
        ui.applyRequested.connect(self.apply)
        ui.saveRequested.connect(self.save)
        ui.renameRequested.connect(self.rename)
        ui.deleteRequested.connect(self.delete)
        ui.reloadRequested.connect(self.reload)
        for key, control in [('groups', tab.operating_group_filter), ('sources', tab.source_filter)]:
            control._menu.triggered.connect(lambda action, k=key: self.scope_menu_action(k, action))

    def start(self, action, **arguments):
        if self.stopping or self.thread is not None:
            return
        db = self.tab._db_path()
        if db is None:
            self.ui.set_error('The active profile database is unavailable.'); return
        self.action = action
        self.ui.set_busy(True)
        self.thread = QThread(self)
        self.worker = _SearchWorker(str(db), action, arguments)
        self.worker.moveToThread(self.thread)
        manage_worker_lifetime(self.thread, self.worker)
        self.worker.finished.connect(self.complete, Qt.QueuedConnection)
        self.thread.finished.connect(self.finished)
        self.thread.start()

    def ensure_loaded(self):
        if not self.loaded:
            self.reload()

    def reload(self):
        if not self.ui._operation:
            self.start('list')

    def complete(self, data):
        if self.stopping:
            return
        if data['error']:
            self.ui.set_error(data['error']); return
        result = data['result']
        self.loaded = True
        self.records = {row['id']: row for row in result['searches']}
        self.ui.set_records(tuple(self.records.values()))
        if self.action != 'list':
            self.current = result['selected_id']
            self.ui.finish_edit()
        if self.current not in self.records:
            self.current = ''
        self.refresh_state()
        self.ui.set_error('')

    def finished(self):
        self.tab._retain_finished_worker_refs(self.thread, self.worker)
        self.thread = self.worker = None
        if not self.stopping:
            self.ui.set_busy(False)
            self.refresh_state()

    def refresh_state(self):
        if self.stopping:
            return
        try:
            snapshot = capture_search(self.tab)
            modified = bool(self.current and snapshot != self.records[self.current]['criteria'])
            self.ui.set_current(self.current, modified)
            self.tab._reflow_inbox_search()
            self.ui.save_button.setEnabled(self.thread is None and not self.ui._operation)
        except (ValueError, KeyError):
            self.ui.save_button.setEnabled(False)

    def apply(self, identity):
        if self.ui._operation:
            return
        record = self.records.get(identity)
        if not record:
            self.ui.set_error('This saved search is unavailable. Reload saved searches.'); return
        try:
            apply_search(self.tab, record['criteria'])
        except Exception as exc:
            self.ui.set_error(str(exc)); return
        self.current = identity
        self.ui.set_error('')
        self.refresh_state()

    def save(self, identity, name):
        try:
            snapshot = capture_search(self.tab)
        except ValueError as exc:
            self.ui.set_error(str(exc)); return
        record = self.records.get(identity)
        self.start('save', search_id=identity, name=name, criteria=snapshot,
                   expected_revision=record['revision'] if record else None)

    def rename(self, identity, name):
        record = self.records.get(identity)
        if record:
            self.start('rename', search_id=identity, name=name, expected_revision=record['revision'])

    def delete(self, identity):
        record = self.records.get(identity)
        if record:
            self.start('delete', search_id=identity, expected_revision=record['revision'])

    def changed(self, sender=None):
        if sender is self.tab.operating_group_filter:
            self.tab._saved_search_groups = None
        elif sender is self.tab.source_filter:
            self.tab._saved_search_sources = None
        self.refresh_state()

    def scope_menu_action(self, key, action):
        # Choosing All can be a no-op for the menu's currently materialized
        # checkboxes while still intentionally replacing an exact saved scope.
        if (action.text() in ('All', 'None') and
                getattr(self.tab, '_saved_search_' + key, None) is not None):
            setattr(self.tab, '_saved_search_' + key, None)
            self.tab._on_content_filter_changed()

    def decorate_constraints(self):
        for key, control, label in [('groups', self.tab.operating_group_filter, 'Groups'),
                                     ('sources', self.tab.source_filter, 'Sources')]:
            exact = getattr(self.tab, '_saved_search_' + key, None)
            if exact is not None:
                text = ', '.join(exact) if exact else 'None'
                control.setText(f'{label}: {text}')
                control.setToolTip(f'Exact saved selection: {text}. Change this control to replace it.')

    def shutdown(self):
        self.stopping = True
        if self.thread is not None:
            self.thread.quit()
            self.thread.wait(2000)  # SQLite busy timeout is bounded at 0.5 seconds.
