from __future__ import annotations

"""Presentation-only workspace for the Local Nets reminder list.

The owner supplies snapshots, labels and callbacks; this module never reads
settings, persistence, resources, occurrence state or radio services.
"""

from collections.abc import Iterable, Mapping
from html import escape

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout, QCheckBox, QComboBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from freqinout.gui.resource_record_rows import ResourceRecordRows
from freqinout.gui.responsive_geometry import NaturalWrapLabel, WrappingControlLayout, soft_wrap_display_text
from freqinout.gui.theme import button_style, label_style


class LocalNetsWorkspace(QWidget):
    """Reusable controls for a cached reminder projection and its owner.

    ``set_selected_details`` accepts display strings only; callers decide all
    status, occurrence readiness and action authority. Public controls retain
    the names used by the owning tab for signal connections and accessibility.
    """

    def __init__(self, parent: QWidget | None = None, *, theme: Mapping[str, str] | None = None,
                 groups: Iterable[tuple[str, str]] = ()) -> None:
        super().__init__(parent)
        self._theme = None
        self._reflow_timer = QTimer(self)
        self._reflow_timer.setSingleShot(True)
        self._reflow_timer.timeout.connect(self._reflow)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(max(4, self.fontMetrics().lineSpacing() // 3))
        header = QHBoxLayout()
        self.title = QLabel("Local Nets · reminders", self)
        self.title.setTextFormat(Qt.PlainText)
        header.addWidget(self.title)
        header.addStretch(1)
        self.add_btn = QPushButton("Add Local Net…", self)
        self.help_btn = QPushButton("Help", self)
        self.help_btn.setAccessibleName("Open Local Nets help")
        self.help_btn.setToolTip("Open Local Nets help.")
        header.addWidget(self.add_btn)
        header.addWidget(self.help_btn)
        outer.addLayout(header)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setAccessibleName("Local Nets workspace")
        self.body = QWidget(self.scroll)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(max(4, self.fontMetrics().lineSpacing() // 3))
        self.reminder_label = self._label("Reminder only — CommsPlan will not tune a radio.")
        body.addWidget(self.reminder_label)
        self.summary_label = self._label("")
        self.summary_label.setObjectName("localNetsSummary")
        body.addWidget(self.summary_label)
        self.split = QBoxLayout(QBoxLayout.TopToBottom)
        self.split.setContentsMargins(0, 0, 0, 0)
        self.split.setSpacing(max(6, self.fontMetrics().lineSpacing() // 2))
        body.addLayout(self.split, 1)

        self.list_panel = QWidget(self.body)
        listing = QVBoxLayout(self.list_panel)
        listing.setContentsMargins(0, 0, 0, 0)
        listing.setSpacing(max(4, self.fontMetrics().lineSpacing() // 3))
        self.list_title = self._label("Local reminders")
        listing.addWidget(self.list_title)
        self.reminder_rows = ResourceRecordRows(
            ("Net", "Where", "Next", "Status"), self.list_panel, stretch_columns=(0, 1, 2, 3),
        )
        self.reminder_rows.setObjectName("localNetsReminders")
        self.reminder_rows.setAccessibleName("Local Net reminders")
        self.reminder_rows.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.reminder_rows.geometryChanged.connect(self._request_reflow)
        listing.addWidget(self.reminder_rows, 1)

        self.more_btn = QPushButton("Filters and resources…", self.list_panel)
        self.more_btn.setAccessibleName("Local Net filters and resources")
        menu = QMenu(self.more_btn)
        self.filters_action = menu.addAction("Search and filters…")
        self.filters_action.setCheckable(True)
        self.refresh_action = menu.addAction("Refresh reminders")
        self.resources_action = menu.addAction("Frequency catalog…")
        self.settings_action = menu.addAction("Manage groups…")
        self.more_btn.setMenu(menu)
        listing.addWidget(self.more_btn, 0, Qt.AlignLeft)

        self.filters_panel = QWidget(self.list_panel)
        filters = QGridLayout(self.filters_panel)
        filters.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit(self.filters_panel)
        self.search.setPlaceholderText("Search local net, group, or frequency")
        self.search.setAccessibleName("Search Local Nets")
        self.group_filter = QComboBox(self.filters_panel)
        self.group_filter.setAccessibleName("Filter Local Nets by group")
        self.service_filter = QComboBox(self.filters_panel)
        self.service_filter.setAccessibleName("Filter Local Nets by service")
        self.service_filter.addItems(["All services", "AMATEUR", "GMRS", "MESH"])
        self.enabled_filter = QComboBox(self.filters_panel)
        self.enabled_filter.setAccessibleName("Filter Local Nets by enabled state")
        self.enabled_filter.addItems(["All", "Enabled", "Paused"])
        for combo in (self.group_filter, self.service_filter, self.enabled_filter):
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
            combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.review_filter = QCheckBox("Needs review", self.filters_panel)
        self.review_filter.setAccessibleName("Show Local Nets needing review")
        self.refresh_btn = QPushButton("Refresh", self.filters_panel)
        self.refresh_btn.setAccessibleName("Refresh Local Nets")
        filters.addWidget(self.search, 0, 0, 1, 2)
        filters.addWidget(self.group_filter, 0, 2)
        filters.addWidget(self.service_filter, 1, 0)
        filters.addWidget(self.enabled_filter, 1, 1)
        filters.addWidget(self.review_filter, 1, 2)
        filters.addWidget(self.refresh_btn, 2, 0, 1, 3, Qt.AlignLeft)
        listing.addWidget(self.filters_panel)
        self.filters_panel.hide()
        self.filters_action.toggled.connect(self.filters_panel.setVisible)
        self.refresh_action.triggered.connect(self.refresh_btn.click)
        # The retained owner exposes QPushButton-based routes. Menu actions
        # forward clicks to these hidden controls, without owning navigation.
        self.resources_btn = QPushButton("Frequency catalog…", self)
        self.settings_btn = QPushButton("Manage groups…", self)
        self.resources_btn.hide()
        self.settings_btn.hide()
        self.resources_action.triggered.connect(self.resources_btn.click)
        self.settings_action.triggered.connect(self.settings_btn.click)
        self.populate_groups(groups)
        self.split.addWidget(self.list_panel, 3)

        self.inspector = QWidget(self.body)
        details = QVBoxLayout(self.inspector)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(max(4, self.fontMetrics().lineSpacing() // 3))
        self.inspector_title = self._label("Selected reminder")
        details.addWidget(self.inspector_title)
        self.detail_label = self._label("Select a Local Net to review its reminder details.")
        self.detail_label.setObjectName("localNetReadOnlyDetail")
        details.addWidget(self.detail_label)
        self.selected_name_label = self._label("")
        self.group_label = self._label("")
        self.where_label = self._label("")
        self.when_label = self._label("")
        self.why_label = self._label("")
        for label in (self.selected_name_label, self.group_label, self.where_label, self.when_label, self.why_label):
            label.hide()
            details.addWidget(label)
        # Keep selection actions available while long reminder details scroll.
        actions = QWidget(self)
        self.actions = actions
        action_layout = WrappingControlLayout(actions, alignment=Qt.AlignLeft)
        self.edit_btn = QPushButton("Edit…", actions)
        self.enable_btn = QPushButton("Pause", actions)
        self.dismiss_btn = QPushButton("Dismiss occurrence", actions)
        self.source_details_btn = QPushButton("Source details…", actions)
        for button in (self.edit_btn, self.enable_btn, self.dismiss_btn, self.source_details_btn):
            button.setEnabled(False)
        for button in (self.edit_btn, self.enable_btn, self.dismiss_btn, self.source_details_btn):
            action_layout.addWidget(button)
        details.addStretch(1)
        self.split.addWidget(self.inspector, 2)
        self.status = self._label("")
        body.addWidget(self.status)
        self.scroll.setWidget(self.body)
        outer.addWidget(self.scroll, 1)
        outer.addWidget(actions)
        if theme is not None:
            self.apply_theme(theme)
        self._request_reflow()

    @staticmethod
    def _label(text: str) -> NaturalWrapLabel:
        label = NaturalWrapLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    def populate_groups(self, groups: Iterable[tuple[str, str]]) -> None:
        """Refresh changed group choices while retaining the current key."""
        options = (("All groups", None), ("Community / Unassigned", "__unassigned__"),
                   *((str(name), key) for key, name in groups))
        current = tuple((self.group_filter.itemText(index), self.group_filter.itemData(index))
                        for index in range(self.group_filter.count()))
        if options == current:
            return
        selected = self.group_filter.currentData()
        blocked = self.group_filter.blockSignals(True)
        try:
            self.group_filter.clear()
            for name, key in options:
                self.group_filter.addItem(name, key)
            index = self.group_filter.findData(selected)
            self.group_filter.setCurrentIndex(max(0, index))
        finally:
            self.group_filter.blockSignals(blocked)

    def set_selected_details(self, *, name: str = "", group: str = "", where: str = "",
                             when: str = "", why: str = "") -> None:
        """Show caller-supplied text without inferring readiness or authority."""
        values = (name, group, where, when, why)
        self.detail_label.setVisible(not any(values))
        for label, value in zip((self.selected_name_label, self.group_label, self.where_label,
                                 self.when_label, self.why_label), values):
            raw = str(value or "")
            label.setText(soft_wrap_display_text(raw))
            label.setToolTip('<qt>' + escape(raw) + '</qt>')
            label.setAccessibleName(raw)
            label.setVisible(bool(raw))

    def apply_theme(self, theme: Mapping[str, str]) -> None:
        self._theme = theme
        self.reminder_rows.apply_theme(theme)
        for label in (self.title, self.list_title, self.inspector_title, self.selected_name_label):
            label.setStyleSheet(label_style("text", theme, weight=700))
        for label in (self.reminder_label, self.why_label, self.status):
            label.setStyleSheet(label_style("text_muted", theme))
        self.add_btn.setStyleSheet(button_style("primary", theme))
        for button in (self.help_btn, self.more_btn, self.refresh_btn, self.edit_btn,
                       self.enable_btn, self.dismiss_btn, self.source_details_btn):
            button.setStyleSheet(button_style("muted", theme))
        self._request_reflow()

    def _request_reflow(self) -> None:
        if not self._reflow_timer.isActive():
            self._reflow_timer.start(0)

    def _reflow(self) -> None:
        em = max(1, self.fontMetrics().horizontalAdvance("M"))
        wide = self.scroll.viewport().width() >= em * 120
        direction = QBoxLayout.LeftToRight if wide else QBoxLayout.TopToBottom
        if self.split.direction() != direction:
            self.split.setDirection(direction)
        self.inspector.setMaximumWidth(em * 52 if wide else 16777215)
        self.reminder_rows.setMinimumHeight(self.reminder_rows.header_height() + self.reminder_rows.row_height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._request_reflow()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) and hasattr(self, "_reflow_timer"):
            self._request_reflow()
