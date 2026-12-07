"""Presentation for the Ops Center search draft and applied context."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QBoxLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .responsive_geometry import WrappingControlLayout
from .theme import active_app_theme, button_style, font_derived_widget_height, label_style


class OpsSearchToolbar(QWidget):
    """Send operator intent to the host without changing its published scope."""

    searchRequested = Signal(str)
    draftChanged = Signal(str)
    clearRequested = Signal()
    clearFiltersRequested = Signal()
    filtersToggled = Signal(bool)
    refreshRequested = Signal()

    def __init__(self, parent: QWidget | None = None, *, filter_widgets: Sequence[QWidget] = ()) -> None:
        super().__init__(parent)
        self._loading = False
        self._dirty = False
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        self._query = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        root.addLayout(self._query)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Search Ops Center…")
        self.edit.setAccessibleName("Search Ops Center")
        self.edit.setMaxLength(120)
        self.edit.setToolTip("Results match all words. Press Enter or choose Search to apply.")
        self.edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._query.addWidget(self.edit, 1)

        self._actions = QWidget()
        self._action_layout = WrappingControlLayout(self._actions, alignment=Qt.AlignmentFlag.AlignLeft)
        self._query.addWidget(self._actions)
        self.group_combo = self.source_combo = self.age_combo = None
        self._filter_widgets: tuple[QWidget, ...] = ()
        self._filter_hosts = []
        self._filter_labels = []
        for name in ("Group", "Source", "Received"):
            host = QWidget()
            host.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            row = QHBoxLayout(host)
            row.setContentsMargins(0, 0, 0, 0)
            label = QLabel(name)
            row.addWidget(label)
            self._filter_hosts.append(host)
            self._filter_labels.append(label)
            self._action_layout.addWidget(host)
            host.hide()

        self.search_button = QPushButton("Search")
        # Older hosts still reference this button while moving their selectors.
        self.filters_button = QPushButton("Filters", self)
        self.filters_button.setCheckable(True)
        self.filters_button.hide()
        self.refresh_button = QPushButton("Refresh")
        self.clear_filters_button = QPushButton("Clear filters")
        self._query_buttons = (self.search_button, self.refresh_button, self.clear_filters_button)
        for button in self._query_buttons:
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._action_layout.addWidget(button)
        self.clear_filters_button.hide()

        self._context_row = QWidget()
        context = QHBoxLayout(self._context_row)
        context.setContentsMargins(0, 0, 0, 0)
        self.context_label = QLabel()
        self.context_label.setTextFormat(Qt.TextFormat.PlainText)
        self.context_label.setWordWrap(True)
        self.context_label.setAccessibleName("Applied search context")
        context.addWidget(self.context_label, 1)
        self.clear_button = QPushButton("Clear search")
        self.clear_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        context.addWidget(self.clear_button)
        root.addWidget(self._context_row)

        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_controls)
        self.edit.textChanged.connect(self._draft_changed)
        self.edit.returnPressed.connect(self._search)
        self.search_button.clicked.connect(self._search)
        self.clear_button.clicked.connect(self.clearRequested)
        self.clear_filters_button.clicked.connect(self.clearFiltersRequested)
        self.filters_button.toggled.connect(self.filtersToggled)
        self.refresh_button.clicked.connect(self.refreshRequested)
        if filter_widgets:
            self.configure_filters(filter_widgets)
        self.set_context("", False)
        self.set_state("")
        self.apply_theme()

    def set_context(self, text: str, can_clear: bool) -> None:
        self.context_label.setText(text)
        self.clear_button.setVisible(can_clear)
        self._context_row.setVisible(bool(text) or can_clear)

    def set_filter_count(self, count: int) -> None:
        self.filters_button.setText(f"Filters · {count}" if count > 0 else "Filters")

    def configure_filters(self, widgets: Sequence[QWidget]) -> None:
        """Place the host's Group, Source and Received selectors in query order."""
        filters = tuple(widgets)
        if len(filters) != len(self._filter_hosts) or len(set(filters)) != len(self._filter_hosts):
            raise ValueError("Supply distinct Group, Source and Received selectors.")
        if filters == self._filter_widgets:
            return
        for widget in self._filter_widgets:
            widget.hide()
            widget.setParent(None)
        self._filter_widgets = filters
        self.group_combo, self.source_combo, self.age_combo = filters
        for host, label, widget in zip(self._filter_hosts, self._filter_labels, filters):
            host.layout().addWidget(widget)
            label.setBuddy(widget)
            widget.show()
            host.show()
        self.clear_filters_button.show()
        order = (self.edit, *filters, *self._query_buttons, self.clear_button)
        for first, second in zip(order, order[1:]):
            QWidget.setTabOrder(first, second)
        self._fit_controls()
        self._sync_search_enabled()

    def set_state(self, status: str, loading: bool = False, dirty: bool = False) -> None:
        self._loading = loading
        self._dirty = dirty
        if not status:
            status = "Searching…" if loading else "Search to apply your draft." if dirty else ""
        self.status_label.setText(status)
        self.status_label.setVisible(bool(status))
        self._sync_search_enabled()
        self.refresh_button.setEnabled(not loading)

    def apply_theme(self, theme: dict[str, str] | None = None) -> None:
        colors = theme or active_app_theme()
        self.search_button.setStyleSheet(button_style("primary", colors))
        self.filters_button.setStyleSheet(button_style("secondary", colors))
        self.refresh_button.setStyleSheet(button_style("secondary", colors))
        self.clear_button.setStyleSheet(button_style("muted", colors))
        self.clear_filters_button.setStyleSheet(button_style("muted", colors))
        for label in (self.context_label, self.status_label):
            label.setStyleSheet(label_style("muted", colors))
        self._fit_controls()

    def _draft_changed(self, text: str) -> None:
        self.draftChanged.emit(text)
        self._sync_search_enabled()

    def _sync_search_enabled(self) -> None:
        self.search_button.setEnabled((bool(self.edit.text().strip()) or bool(self._filter_widgets)) and (not self._loading or self._dirty))

    def _search(self) -> None:
        if not self.edit.text().strip() and not self._filter_widgets:
            self.set_state("Enter a callsign, group, topic, place, band, source or search words.",
                           loading=self._loading, dirty=self._dirty)
            return
        if self.search_button.isEnabled():
            self.searchRequested.emit(self.edit.text().strip())

    def _queue_fit(self) -> None:
        if not self._fit_timer.isActive():
            self._fit_timer.start(0)

    def _fit_controls(self) -> None:
        if self._fit_timer.isActive():
            self._fit_timer.stop()
        controls = (self.edit, *self._filter_widgets, *self._query_buttons, self.clear_button)
        height = max(
            font_derived_widget_height(widget, vertical_padding=12, include_size_hints=False)
            for widget in controls
        )
        for widget in controls:
            if widget.minimumHeight() != height:
                widget.setMinimumHeight(height)
        self._reflow(self.width())

    def _reflow(self, width: int) -> None:
        visible_actions = [widget for widget in (*self._filter_hosts, *self._query_buttons) if not widget.isHidden()]
        action_width = sum(widget.sizeHint().width() for widget in visible_actions)
        action_width += self._action_layout.spacing() * max(0, len(visible_actions) - 1)
        # Give the field useful query space before placing actions beside it.
        query_width = max(self.edit.sizeHint().width(), self.edit.fontMetrics().horizontalAdvance("M") * (28 if self._filter_widgets else 48))
        compact = width < query_width + action_width + self._query.spacing()
        direction = QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        if direction != self._query.direction():
            self._query.setDirection(direction)
            self._query.setStretch(0, 0 if compact else 1)
        action_minimum = 0 if compact else action_width
        if self._actions.minimumWidth() != action_minimum:
            self._actions.setMinimumWidth(action_minimum)

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        size = super().minimumSizeHint()
        size.setWidth(max(
            self.edit.minimumSizeHint().width(),
            self._action_layout.minimumSize().width(),
            self._context_row.minimumSizeHint().width() if not self._context_row.isHidden() else 0,
        ))
        return size

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._reflow(event.size().width())

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.ApplicationFontChange) and hasattr(self, "_fit_timer"):
            self._queue_fit()
