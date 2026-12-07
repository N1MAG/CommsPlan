"""Presentation-only station activity facets for the existing map filters."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from freqinout.gui.dropdown_checklist import DropdownChecklist


class MapActivityFilters(QWidget):
    """Report activity selections without owning data access or map policy."""

    selectionChanged = Signal()

    app_choices = (
        ("varac", "VarAC / VARA family"),
        ("js8call", "JS8Call / JS8"),
        ("fldigi", "FLDigi / mode unknown"),
    )
    event_choices = (
        ("beacon", "Beacon"),
        ("cq", "CQ"),
        ("message", "Message / broadcast"),
        ("qso", "QSO"),
        ("checkin", "Recorded check-in"),
        ("unknown", "Unknown"),
    )
    _app_tip = (
        "Filter recorded station activity by application or mode family. "
        "A mode family is not a decoded mode; activity does not establish "
        "that a station is online or reachable."
    )
    _event_tip = (
        "Filter recorded station activity by event type. Recorded check-ins "
        "are distinct from heard observations; activity does not establish "
        "that a station is online or reachable."
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.app_filter = DropdownChecklist("", self)
        self.event_filter = DropdownChecklist("", self)
        for label_text, button, choices, tip in (
            ("Activity via", self.app_filter, self.app_choices, self._app_tip),
            ("Event type", self.event_filter, self.event_choices, self._event_tip),
        ):
            label = QLabel(label_text, self)
            label.setBuddy(button)
            layout.addWidget(label)
            button.set_options(choices)
            button.setAccessibleName(label_text)
            button.setAccessibleDescription(tip)
            button.setToolTip(tip)
            button.selectionChanged.connect(self._on_selection_changed)
            layout.addWidget(button)
        self.hint = QLabel("Station activity only; traffic reports use the filters above.", self)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

    def _on_selection_changed(self) -> None:
        # DropdownChecklist updates its own tooltip when its summary changes.
        self._restore_tooltips()
        self.selectionChanged.emit()

    def _restore_tooltips(self) -> None:
        self.app_filter.setToolTip(self._app_tip)
        self.event_filter.setToolTip(self._event_tip)

    def selections(self) -> dict[str, tuple[str, ...] | None]:
        def selection(button: DropdownChecklist) -> tuple[str, ...] | None:
            return None if button.all_selected() else tuple(sorted(button.selected_values()))

        return {"apps": selection(self.app_filter), "events": selection(self.event_filter)}

    def set_selections(
        self, apps: Iterable[str] | None = None, events: Iterable[str] | None = None
    ) -> None:
        """Set both facets silently; None means all and an empty iterable means none."""
        with QSignalBlocker(self.app_filter), QSignalBlocker(self.event_filter):
            self.app_filter.set_selected_values(
                [value for value, _ in self.app_choices] if apps is None else list(apps)
            )
            self.event_filter.set_selected_values(
                [value for value, _ in self.event_choices] if events is None else list(events)
            )
        self._restore_tooltips()

    def clear(self) -> None:
        changed = self.active()
        self.set_selections()
        if changed:
            self.selectionChanged.emit()

    def active(self) -> bool:
        return any(value is not None for value in self.selections().values())


__all__ = ["MapActivityFilters"]
