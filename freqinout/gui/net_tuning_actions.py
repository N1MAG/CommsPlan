"""Cache-only operator actions for the active NET FLDigi tuning preset.

The scheduler owns all hardware work.  This module only renders the published
snapshot and submits an explicitly requested action to the scheduler.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import math
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QWidget,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from freqinout.gui.theme import active_app_theme, button_height_for_font, button_style
from freqinout.gui.responsive_geometry import NaturalWrapLabel, WrappingControlLayout


DEFAULT_LABEL = "Center + Narrow"


def _format_observed(value: Any) -> str:
    try:
        observed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if observed.tzinfo is None:
            return "unavailable"
        return observed.astimezone(timezone.utc).strftime("%d %b %H:%M:%S UTC")
    except (TypeError, ValueError):
        return "unavailable"


def _format_hz(value: Any, *, unavailable: str = "Unknown") -> str:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return unavailable
    return f"{number:,} Hz"


def show_net_tuning_dialog(
    parent,
    scheduler: object,
    radio_id: int,
    *,
    radio_name: str = "",
    net_name: str = "",
) -> NetTuningActionDialog | None:
    """Show or focus one dialog per parent/radio without performing I/O."""

    ident = int(radio_id or 0)
    if ident <= 0:
        return None
    dialogs = getattr(parent, "_net_tuning_dialogs", None)
    if not isinstance(dialogs, dict):
        dialogs = {}
        setattr(parent, "_net_tuning_dialogs", dialogs)
    existing = dialogs.get(ident)
    if existing is not None:
        try:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            existing.request_preview()
            return existing
        except RuntimeError:
            dialogs.pop(ident, None)
    dialog = NetTuningActionDialog(
        scheduler,
        ident,
        radio_name=radio_name,
        net_name=net_name,
        parent=parent,
    )
    dialogs[ident] = dialog
    dialog.finished.connect(lambda _result, key=ident, owner=parent: getattr(owner, "_net_tuning_dialogs", {}).pop(key, None))
    dialog.show()
    dialog.request_preview()
    dialog.raise_()
    dialog.activateWindow()
    return dialog


class NetTuningReviewPanel(QWidget):
    """Inline, cache-only review; endpoint reads happen only on explicit request."""

    closeRequested = Signal()

    def __init__(self, scheduler: object, radio_id: int, *, radio_name: str = "",
                 net_name: str = "", parent=None) -> None:
        super().__init__(parent)
        self.scheduler = scheduler
        self.radio_id = int(radio_id or 0)
        self.radio_name = str(radio_name or f"Radio {self.radio_id}")
        self.net_name = str(net_name or "").strip()
        self._snapshot: dict[str, Any] = {}
        self._review_context = None
        self._review_token = None
        self._request_id = None
        self._prior_token = None
        self._awaiting_read = False
        self._action_pending = False
        self._show_action_result = False
        self._status_message = "Read current tuning to review a change."
        self._connections = []
        self._build_review_ui()
        self._connect_review_signal("net_tuning_changed", self._tuning_changed)
        self._connect_review_signal("active_entry_changed", self._active_changed)
        self.refresh_from_cache()

    def _build_review_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(max(3, self.fontMetrics().lineSpacing() // 3))
        self.title_label = QLabel("NET controls · Tuning review", self)
        font = QFont(self.title_label.font()); font.setWeight(QFont.Weight.Bold)
        self.title_label.setFont(font)
        layout.addWidget(self.title_label)
        self.context_label = QLabel(self); self.context_label.setWordWrap(True)
        self.observed_label = QLabel(self); self.observed_label.setWordWrap(True)
        self.mode_label = QLabel(self); self.mode_label.setWordWrap(True)
        for label in (self.context_label, self.observed_label, self.mode_label):
            label.setTextFormat(Qt.PlainText); layout.addWidget(label)
        layout.addWidget(QLabel("Radio dial", self))
        self.frequency_label = NaturalWrapLabel(self)
        self.frequency_label.setTextFormat(Qt.PlainText)
        self.frequency_label.setWordWrap(True)
        layout.addWidget(self.frequency_label)
        form = QFormLayout()
        self.audio_label = QLabel(self); self.filter_label = QLabel(self)
        for caption, label in (("Audio offset", self.audio_label), ("Receiver filter width", self.filter_label)):
            label.setTextFormat(Qt.PlainText); label.setWordWrap(True); form.addRow(caption, label)
        layout.addLayout(form)
        self.result_label = QLabel(self); self.result_label.setTextFormat(Qt.PlainText)
        self.result_label.setWordWrap(True); self.result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.result_label)
        self.restore_reason_label = QLabel(self); self.restore_reason_label.setWordWrap(True)
        layout.addWidget(self.restore_reason_label)
        row = QWidget(self); actions = WrappingControlLayout(row, alignment=Qt.AlignLeft)
        self.read_button = QPushButton("Read current tuning", row)
        self.restore_button = QPushButton("Restore previous tuning", row)
        self.close_button = QPushButton("Close review", row)
        self.apply_button = QPushButton("Apply selected change", row)
        for button in (self.read_button, self.restore_button, self.close_button, self.apply_button):
            button.setMinimumHeight(button_height_for_font(button))
            actions.addWidget(button)
        layout.addWidget(row)
        self.read_button.clicked.connect(self.request_preview)
        self.apply_button.clicked.connect(self._apply_reviewed)
        self.restore_button.clicked.connect(self._restore_previous)
        self.close_button.clicked.connect(self.closeRequested.emit)
        self.apply_theme()

    def apply_theme(self, theme=None) -> None:
        theme = theme or active_app_theme()
        for button in (self.read_button, self.restore_button, self.close_button, self.apply_button):
            button.setStyleSheet(button_style("primary" if button is self.apply_button else "muted", theme))

    def _connect_review_signal(self, name: str, callback) -> None:
        signal = getattr(self.scheduler, name, None)
        if hasattr(signal, "connect"):
            try:
                signal.connect(callback); self._connections.append((signal, callback))
            except (RuntimeError, TypeError):
                pass

    def _cancel_owned_preview(self) -> None:
        request_id, self._request_id = self._request_id, None
        cancel = getattr(self.scheduler, "cancel_net_tuning_preview", None)
        if request_id and callable(cancel):
            try: cancel(self.radio_id, request_id)
            except Exception: pass

    def dispose(self) -> None:
        self._cancel_owned_preview()
        for signal, callback in self._connections:
            try: signal.disconnect(callback)
            except (RuntimeError, TypeError): pass
        self._connections.clear()
        self._review_token = None
        self._awaiting_read = False

    def closeEvent(self, event) -> None:  # noqa: N802
        self.dispose()
        super().closeEvent(event)

    def _cached_review_snapshot(self) -> dict[str, Any]:
        getter = getattr(self.scheduler, "net_tuning_snapshot", None)
        if not callable(getter):
            return {"available": False, "detail": "NET tuning is unavailable."}
        try:
            value = getter(self.radio_id)
        except Exception as exc:
            return {"available": False, "detail": f"NET tuning is unavailable: {exc}"}
        return dict(value) if isinstance(value, Mapping) else {"available": False}

    def _context(self, snapshot: Mapping[str, Any]):
        try: radio = int(snapshot.get("radio_id") or 0)
        except (TypeError, ValueError): radio = 0
        return radio, str(snapshot.get("net_name") or "").strip(), str(snapshot.get("context_id") or "").strip()

    def refresh_from_cache(self) -> None:
        self._snapshot = self._cached_review_snapshot()
        self._render_review()

    def _tuning_changed(self, radio_id: int) -> None:
        try:
            if int(radio_id) != self.radio_id: return
        except (TypeError, ValueError): return
        self._action_pending = False
        self.refresh_from_cache()

    def _active_changed(self, *_args) -> None:
        # An active NET transition invalidates a displayed review even when a
        # replacement happens to share the same human-readable name.
        self._cancel_owned_preview()
        self._review_context = None; self._review_token = None; self._awaiting_read = False
        self._show_action_result = False
        self._status_message = "Active context changed. Read current tuning again."
        self.refresh_from_cache()

    @staticmethod
    def _number(value: Any) -> float | int | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value): return None
        return value if value >= 0 else None

    def _valid_preview(self, preview: Mapping[str, Any]) -> bool:
        before, target = preview.get("before"), preview.get("target")
        if not isinstance(before, Mapping) or not isinstance(target, Mapping): return False
        if not str(preview.get("token") or "").strip() or not str(preview.get("observed_utc") or "").strip(): return False
        for state in (before, target):
            if self._number(state.get("frequency_hz")) in (None, 0) or self._number(state.get("audio_offset_hz")) is None:
                return False
            if str(state.get("vfo") or "").upper() not in {"A", "B"}: return False
            if self._snapshot.get("preserve_signal", True) and str(state.get("sideband") or "").upper() not in {"USB", "LSB"}: return False
        return True

    def _render_review(self) -> None:
        snapshot = self._snapshot
        context = self._context(snapshot)
        context_ok = context[0] == self.radio_id and bool(context[1]) and bool(context[2]) and (not self.net_name or context[1] == self.net_name)
        self.context_label.setText(f"Radio: {self.radio_name} · Net: {context[1] or self.net_name or 'Unavailable'}")
        preview = snapshot.get("preview") if isinstance(snapshot.get("preview"), Mapping) else {}
        state = str(preview.get("status") or "").lower()
        token = str(preview.get("token") or "")
        request_id = str(preview.get("request_id") or "")
        if context_ok and not snapshot.get("available"):
            self._review_token = None
            self._status_message = str(snapshot.get("detail") or "NET tuning is unavailable.")
        if not context_ok or (self._review_context is not None and context != self._review_context):
            self._review_token = None; self._awaiting_read = False; self._review_context = None
            self._show_action_result = False
            self._status_message = "Active radio or net is unavailable or changed."
        if self._awaiting_read and self._request_id and request_id == self._request_id and state == "ready" and token and token != self._prior_token and self._valid_preview(preview):
            if context_ok and context == self._review_context:
                self._review_token = token; self._awaiting_read = False; self._status_message = "Review the current and selected values before applying."
        elif self._awaiting_read and self._request_id and not request_id:
            self._review_token = None; self._awaiting_read = False
            self._status_message = "Tuning review is no longer current. Read current tuning again."
        elif self._awaiting_read and self._request_id and request_id and request_id != self._request_id:
            self._review_token = None; self._awaiting_read = False
            self._status_message = "Tuning review was replaced. Read current tuning again."
        elif self._awaiting_read and self._request_id and request_id == self._request_id and state == "ready":
            self._review_token = None; self._awaiting_read = False
            self._status_message = "Current tuning is incomplete. Read current tuning again."
        elif self._awaiting_read and self._request_id and request_id == self._request_id and state in {"error", "stale"}:
            self._review_token = None; self._awaiting_read = False
            self._status_message = str(preview.get("detail") or "Current tuning is unavailable. Read again.")
        if self._review_token and (state != "ready" or request_id != self._request_id or token != self._review_token or not self._valid_preview(preview)):
            self._review_token = None
            self._status_message = "Tuning review is no longer current. Read current tuning again."
        ready = bool(context_ok and self._review_context == context and self._review_token and not self._awaiting_read)
        result = snapshot.get("result")
        has_readback = (self._show_action_result and not snapshot.get("pending") and not self._action_pending
                        and isinstance(result, Mapping) and isinstance(result.get("before"), Mapping)
                        and isinstance(result.get("after"), Mapping))
        before = preview.get("before") if ready else result.get("before") if has_readback else {}
        target = preview.get("target") if ready else result.get("after") if has_readback else {}
        self.observed_label.setText(f"Observed: {_format_observed(preview.get('observed_utc'))}" if ready else "Last action readback" if has_readback else "Observed: unavailable")
        self.mode_label.setText(f"{before.get('sideband') or 'Mode unknown'} · VFO {before.get('vfo') or 'unknown'}" if ready or has_readback else "Mode and VFO: unknown")
        old, new = self._number(before.get("frequency_hz")), self._number(target.get("frequency_hz"))
        if old is not None and new is not None:
            self.frequency_label.setText(f"{old / 1_000_000:.6f} → {new / 1_000_000:.6f} MHz ({new-old:+,.0f} Hz)")
        else:
            self.frequency_label.setText("Unknown current dial" if not has_readback else f"{_format_hz(old)} → {_format_hz(new)}")
        if ready or has_readback:
            self.audio_label.setText(f"{_format_hz(before.get('audio_offset_hz'))} → {_format_hz(target.get('audio_offset_hz'))}")
            target_width = "Unchanged" if ready and target.get("filter_width_hz") is None else _format_hz(target.get("filter_width_hz"))
            self.filter_label.setText(f"{_format_hz(before.get('filter_width_hz'))} → {target_width}")
        else:
            self.audio_label.setText("Unknown current audio")
            self.filter_label.setText("Unknown current filter")
        pending = bool(snapshot.get("pending")) or self._action_pending
        self.apply_button.setEnabled(ready and bool(snapshot.get("available")) and not pending)
        self.read_button.setEnabled(context_ok and bool(snapshot.get("available")) and not pending and not self._awaiting_read)
        self.read_button.setText("Refresh current tuning" if ready else "Read current tuning")
        self.read_button.setToolTip("Read current tuning." if self.read_button.isEnabled() else self._status_message)
        self.restore_button.setEnabled(context_ok and bool(snapshot.get("available")) and bool(snapshot.get("can_restore")) and not pending and not self._awaiting_read)
        restore_target = snapshot.get("restore_target")
        if self.restore_button.isEnabled() and isinstance(restore_target, Mapping):
            frequency = _format_hz(restore_target.get("frequency_hz"))
            audio = _format_hz(restore_target.get("audio_offset_hz"))
            width = _format_hz(restore_target.get("filter_width_hz"))
            restore_reason = f"Restore previous tuning: dial {frequency}; audio {audio}; filter {width}."
        else:
            restore_reason = "Restore previous tuning." if self.restore_button.isEnabled() else "No restorable previous tuning is available."
        self.restore_button.setToolTip(restore_reason)
        self.restore_reason_label.setText("" if self.restore_button.isEnabled() else restore_reason)
        self.restore_reason_label.setVisible(not self.restore_button.isEnabled())
        result = snapshot.get("result")
        result_text = ""
        if self._show_action_result and isinstance(result, Mapping) and result:
            outcome = "Applied and verified." if result.get("ok") is True else "The action did not complete." if result.get("ok") is False else "Action status unavailable."
            result_text = f"{outcome} {str(result.get('detail') or '')}".strip()
        self.result_label.setText("Applying; waiting for endpoint readback…" if pending else "Reading current tuning…" if self._awaiting_read else result_text or self._status_message)

    def request_preview(self) -> None:
        if self._awaiting_read or self._action_pending: return
        self._show_action_result = False
        snapshot = self._cached_review_snapshot(); context = self._context(snapshot)
        if context[0] != self.radio_id or not context[1] or not context[2] or (self.net_name and context[1] != self.net_name) or not snapshot.get("available"):
            self._snapshot = snapshot; self._review_token = None; self._status_message = "Active radio or net is unavailable or changed."; self._render_review(); return
        action = getattr(self.scheduler, "preview_net_tuning", None)
        if not callable(action):
            self._status_message = "Reading current tuning is unavailable."; self._review_token = None; self._snapshot = snapshot; self._render_review(); return
        old = snapshot.get("preview") if isinstance(snapshot.get("preview"), Mapping) else {}
        prior_request_id = str(old.get("request_id") or "")
        self._prior_token = str(old.get("token") or "")
        self._cancel_owned_preview()
        self._review_context = context; self._review_token = None; self._awaiting_read = True
        try: result = str(action(self.radio_id) or "").lower()
        except Exception as exc:
            self._awaiting_read = False; self._status_message = f"Current tuning could not be read: {exc}"; self.refresh_from_cache(); return
        if result == "queued":
            latest = self._cached_review_snapshot()
            current = latest.get("preview") if isinstance(latest.get("preview"), Mapping) else {}
            new_id = str(current.get("request_id") or "")
            if new_id and new_id != prior_request_id and self._context(latest) == context:
                self._request_id = new_id
            else:
                self._awaiting_read = False; self._status_message = "Current tuning request could not be confirmed. Read again."
        else:
            latest = self._cached_review_snapshot()
            current = latest.get("preview") if isinstance(latest.get("preview"), Mapping) else {}
            self._awaiting_read = False
            self._status_message = str(current.get("detail") or "Reading current tuning was blocked.") if result == "blocked" and current.get("status") == "error" else "Reading current tuning was blocked. Try again." if result == "blocked" else f"Reading current tuning: {result or 'unavailable'}."
        self.refresh_from_cache()

    def _apply_reviewed(self) -> None:
        self.refresh_from_cache()
        if not self.apply_button.isEnabled() or not self._review_token: return
        token = self._review_token
        self._review_token = None; self._action_pending = True; self._show_action_result = True; self._render_review()
        action = getattr(self.scheduler, "apply_net_tuning", None)
        try: result = action(self.radio_id, restore=False, automatic=False, preview_token=token) if callable(action) else "blocked"
        except Exception as exc:
            self._action_pending = False; self._show_action_result = False; self._status_message = f"Tuning request failed: {exc}"; self.refresh_from_cache(); return
        if str(result or "").lower() != "queued":
            self._action_pending = False; self._show_action_result = False; self._status_message = "Tuning was blocked. Read current tuning again."
        self.refresh_from_cache()

    def _restore_previous(self) -> None:
        self.refresh_from_cache()
        if not self.restore_button.isEnabled(): return
        self._review_token = None; self._action_pending = True; self._show_action_result = True; self._render_review()
        action = getattr(self.scheduler, "apply_net_tuning", None)
        try: result = action(self.radio_id, restore=True) if callable(action) else "blocked"
        except Exception as exc:
            self._action_pending = False; self._show_action_result = False; self._status_message = f"Restore request failed: {exc}"; self.refresh_from_cache(); return
        if str(result or "").lower() != "queued":
            self._action_pending = False; self._show_action_result = False; self._status_message = "Restore was blocked."
        self.refresh_from_cache()


def create_net_tuning_review_panel(scheduler: object, radio_id: int, *, radio_name: str = "", net_name: str = "", parent=None) -> NetTuningReviewPanel:
    """Construct an inline review without reading hardware or starting a job."""
    return NetTuningReviewPanel(scheduler, radio_id, radio_name=radio_name, net_name=net_name, parent=parent)


class NetTuningActionDialog(QDialog):
    """Compatibility host for the same token-gated inline review panel."""

    def __init__(self, scheduler: object, radio_id: int, *, radio_name: str = "", net_name: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("netTuningActionDialog")
        self.setWindowTitle("NET FLDigi Tuning")
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.scheduler, self.radio_id = scheduler, int(radio_id or 0)
        self.radio_name, self.net_name = radio_name, net_name
        layout = QVBoxLayout(self)
        self.panel = create_net_tuning_review_panel(scheduler, self.radio_id, radio_name=radio_name, net_name=net_name, parent=self)
        layout.addWidget(self.panel)
        self.panel.closeRequested.connect(self.close)
        for name in ("title_label", "context_label", "result_label", "apply_button", "restore_button", "close_button"):
            setattr(self, name, getattr(self.panel, name))
        self.offset_label = self.panel.audio_label
        self.width_label = self.panel.filter_label

    def request_preview(self) -> None:
        self.panel.request_preview()

    def _refresh_from_cache(self) -> None:
        self.panel.refresh_from_cache()

    def _apply(self) -> None:
        self.panel._apply_reviewed()

    def _restore(self) -> None:
        self.panel._restore_previous()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.panel.dispose()
        super().closeEvent(event)
