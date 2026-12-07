"""Today routes/quiet cue in the existing shell; no scheduler command path."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import weakref

from PySide6.QtCore import QObject, Qt, QSize, QTimer
from PySide6.QtWidgets import QApplication, QPushButton
from shiboken6 import isValid

from freqinout.core.today_agenda import instant
from freqinout.gui.today_agenda_controller import TodayAgendaController
from freqinout.gui.today_agenda_view import TodayAgendaView
from freqinout.gui.theme import button_style, control_icon, fit_text_action_button, resolve_theme


class TodayAgendaHost(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.controller = TodayAgendaController(Path(window.settings.db_path).parent, self)
        self.controller.changed.connect(self._published)
        self.controller.inspectionReady.connect(self._open_verified)
        self.view = None
        self._cues = []
        self._navigation = None

    def start(self):
        self.controller.start()

    def register_cue(self, button):
        if button.property('todayHostBound'):
            return
        if button.property('todayFallback'):
            try:
                button.clicked.disconnect(self.window._open_today_agenda)
            except (RuntimeError, TypeError):
                pass
        button.setProperty('todayHostBound', True)
        self._cues.append(weakref.ref(button))
        button.clicked.connect(self.open)
        self._paint_cue(button, self.controller.snapshot())

    def _paint_cue(self, button, snapshot):
        now = self.controller.clock()
        candidates = [row for row in snapshot.get('items', ())
                      if row['kind'] in {'hf_net', 'local_net', 'sop'}
                      and (instant(row['end_utc']) > now or row.get('state') == 'overdue')]
        candidates.sort(key=lambda row: (row['start_utc'], row['id']))
        text, role = 'Today', 'muted'
        tooltip = 'Open today’s commitments. This never tunes, transmits or starts a net.'
        if candidates:
            row = candidates[0]
            minutes = max(0, int((instant(row['start_utc']) - now).total_seconds() // 60))
            kind = 'SOP' if row['kind'] == 'sop' else 'net'
            if instant(row['start_utc']) <= now:
                text, role = f'Today · {kind} now', 'eligible_info'
            elif minutes <= 30:
                text = f'Today · {kind} in {max(1, minutes)}m'
                role = 'eligible_warning' if minutes <= 15 else 'eligible_info'
            tooltip = f"{row['title']} · {row['what']}\nOpen Today to review the saved commitment."
        if snapshot.get('state') == 'error':
            text, role = 'Today · review', 'eligible_warning'
        if snapshot.get('state') != 'ready':
            tooltip += '\n' + (snapshot.get('message') or 'Refreshing saved commitments.')
        theme = resolve_theme(self.window.settings)
        # Keep healthy refreshes quiet. This cue reports saved commitments, never
        # fresh RF readiness; the details action verifies its source separately.
        for getter, setter, value in ((button.text, button.setText, text),
                                      (button.toolTip, button.setToolTip, tooltip)):
            if getter() != value:
                setter(value)
        style = button_style(role, theme)
        if button.styleSheet() != style:
            button.setStyleSheet(style)
        # A retained cue can still have the previous explicit app font.
        button.setFont(QApplication.font())
        button.ensurePolished()
        height = button.fontMetrics().height()
        button.setIcon(control_icon('calendar', theme, height, button.devicePixelRatioF()))
        button.setIconSize(QSize(height, height))
        # Fit after the icon and dynamic label are final; the awareness rail
        # wraps the complete cue at the operator's selected text size.
        fit_text_action_button(button)
        button.updateGeometry()
        button.setAccessibleName(text + '. Open commitments')

    def _published(self, snapshot):
        alive = []
        for ref in self._cues:
            button = ref()
            if button is not None and isValid(button):
                self._paint_cue(button, snapshot)
                alive.append(ref)
        self._cues = alive
        if self.view is not None and isValid(self.view):
            if self.view.isVisible():
                self.view.set_snapshot(snapshot)

    def apply_theme(self):
        self._published(self.controller.snapshot())
        if self.view is not None:
            self.view.apply_theme(resolve_theme(self.window.settings))

    def open(self, checked=False):
        win = self.window
        index = win._screen_index_by_label.get('ControlFreq', -1)
        if index < 0:
            return
        win._set_screen(index)
        tab = win._get_tab_by_label('ControlFreq')
        if tab is None or not hasattr(tab, 'dashboard'):
            return
        if self.view is None:
            self.view = TodayAgendaView(tab.dashboard)
            tab.attach_today_view(self.view)
            self.view.horizonChanged.connect(self.controller.request)
            self.view.refreshRequested.connect(self.controller.invalidate)
            self.view.openRequested.connect(self._inspect)
            self.view.overviewRequested.connect(lambda: tab.dashboard.select_page('overview'))
            self.view.list.currentItemChanged.connect(self._cancel_inspection)
        self.view.apply_theme(resolve_theme(win.settings))
        self.view.set_snapshot(self.controller.snapshot())
        tab.dashboard.select_page('today')
        self.controller.start()

    def _cancel_inspection(self, *args):
        self._navigation = None
        self.controller._inspection = None

    def _inspect(self, row):
        self._navigation = getattr(self.window, '_navigation_epoch', None)
        self.controller.inspect(row)

    def _hint(self, message):
        if self.view is not None:
            self.view.set_state('ready', message)

    def _source_hint(self, tab, message):
        # Reuse the shared inline review/return panel, never a popup or a new
        # configuration action. The existing editor and all drafts stay intact.
        from freqinout.gui.net_preparation_panel import NetPreparationPanel
        from PySide6.QtWidgets import QScrollArea
        panel = getattr(tab, '_today_source_hint', None)
        if panel is None:
            scroll = tab.findChild(QScrollArea)
            content = scroll.widget() if scroll is not None else tab
            layout = content.layout() if content is not None else None
            if layout is None:
                self._hint(message)
                return
            panel = NetPreparationPanel(self.window.settings, content)
            layout.insertWidget(0, panel)
            panel.action_requested.connect(lambda action, payload: self.open() if action == 'today' else None)
            tab._today_source_hint = panel
        panel.display('Today source review', message, actions=[('Return to Today', 'today', None, 'secondary')])

    def _after_source_load(self, tab, action):
        # Existing lazy owners retain their own source-load worker. Wait only on
        # cached readiness; never synchronously read storage from this route.
        import time
        epoch = getattr(self.window, '_navigation_epoch', None)
        deadline = time.monotonic() + 20
        def poll():
            if self.controller.closed or not isValid(tab) or getattr(self.window, '_navigation_epoch', None) != epoch:
                return
            readiness = getattr(tab, 'is_source_ready_for_focus', None)
            ready = readiness() if callable(readiness) else getattr(tab, '_initial_load_complete', True)
            if not ready:
                if time.monotonic() < deadline:
                    QTimer.singleShot(100, self, poll)
                else:
                    self._source_hint(tab, 'This source is still loading. Existing work was kept; return to Today and retry.')
                return
            action()
        QTimer.singleShot(0, self, poll)

    def _open_verified(self, row):
        win = self.window
        if (self.view is None or not self.view.isVisible()
                or self.view._selected_id != row['id']
                or getattr(win, '_navigation_epoch', None) != self._navigation
                or QApplication.activeModalWidget() is not None):
            return
        self._navigation = None
        route = deepcopy(row['route'])
        owner = route.get('owner')
        label = {'local_net': 'Local Nets', 'hf_net': 'Net Schedule', 'hf_daily': 'HF Schedule',
                 'plan': 'FreqPlanner', 'sop': 'SOP', 'sop_work': 'SOP'}.get(owner)
        index = win._screen_index_by_label.get(label, -1)
        if index < 0:
            self._hint('This source view is unavailable. The commitment and saved work were kept.')
            return
        win._set_screen(index)
        tab = win._get_tab_by_label(label)
        if tab is None:
            return
        if owner == 'local_net':
            # MainWindow activates this lazy owner on the next event turn. Its
            # existing activation refresh must finish before cached selection.
            # Keep the intent in our navigation-fenced callback, not on the
            # source tab where a later unrelated visit could consume it.
            key = route.get('schedule_key')
            self._after_source_load(tab, lambda: self._focus_local(tab, key))
        elif owner == 'plan':
            dirty = (getattr(tab, '_frequency_plan_layers_dirty', False)
                     or getattr(tab, '_sop_edit_draft', None) is not None
                     or getattr(tab, '_creating_new_frequency_plan', False)
                     or bool(getattr(tab, '_inline_draft_dirty', lambda: False)()))
            if dirty:
                tab.frequency_plan_action_hint_label.setText('Existing plan edits were kept. Save or resume them before selecting another commitment’s plan.')
            else:
                tab.focus_frequency_plan(int(route.get('plan_id') or 0), device_profile_id=int(route.get('radio_id') or 0))
        elif owner in {'hf_net', 'hf_daily'}:
            # Inspect the current cached editor only; never switch a source or
            # overwrite its draft on behalf of this navigation action.
            raw = route.get('source_row') or {}
            self._after_source_load(tab, lambda: self._focus_hf(tab, owner, raw))
        elif owner == 'sop':
            combo = tab.profile_combo
            wanted = combo.findData(int(route.get('profile_id') or 0))
            if wanted >= 0:
                combo.setCurrentIndex(wanted)  # Existing owner retains its dirty/cancel gate.
        elif owner == 'sop_work':
            from freqinout.gui.sop_workflow import open_work
            open_work(tab, preferred_entry=route.get('entry_id'), preferred_procedure=route.get('procedure_id'),
                      return_to_library=tab._open_procedure_library)

    def _focus_hf(self, tab, owner, raw):
        focused = False
        if owner == 'hf_net' and getattr(tab, '_selected_freqplanner_source_id', lambda: '__live__')() == '__live__':
            focused = tab.focus_live_source_row(raw) == 'focused'
        elif owner == 'hf_daily' and not getattr(tab, '_dirty', False):
            from types import SimpleNamespace
            focused = tab.focus_source_segment(SimpleNamespace(raw=raw))
        if not focused:
            self._source_hint(tab, 'The source editor’s selection or draft differs. It was kept; return to Today to review the saved commitment.')

    def _focus_local(self, tab, key):
        focused = tab.focus_cached_schedule(key)
        if getattr(tab, '_plan_canvas_focus_key', None) == key:
            tab._plan_canvas_focus_key = None
        if not focused:
            self._source_hint(tab, 'This commitment is outside the Local Nets filters or no longer available. Existing filters and work were kept; return to Today or adjust the Local Nets filters.')

    def close(self):
        self._navigation = None
        self.controller.close()

    def is_stopped(self):
        return self.controller.is_stopped()


def install_today(window, *, start=True):
    host = getattr(window, '_today_agenda_host', None)
    if host is None:
        host = TodayAgendaHost(window)
        window._today_agenda_host = host
        window._shutdown_registry.register('today_agenda', request_stop=host.close, is_stopped=host.is_stopped)
        # A header can exist before optional post-shell services start.
        for button in window.findChildren(QPushButton, 'todayAgendaCue'):
            host.register_cue(button)
    if start:
        host.start()
    return host
