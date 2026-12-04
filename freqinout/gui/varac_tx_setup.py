"""Cached presentation for guided VarAC transmit coordination setup.

The caller owns configuration, endpoint verification and the setup lifecycle.
This widget emits operator intent and does not perform I/O.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import button_style, get_theme, label_style


@dataclass(frozen=True)
class VaracTxMemberState:
    member_id: str
    radio_name: str
    instance_name: str
    instance_number: int
    backend: str
    proxy_host: str = ""
    proxy_port: int | None = None
    direct_host: str = ""
    direct_port: int | None = None
    status: str = "Waiting for VarAC"
    detail: str = ""
    action: str = ""
    action_label: str = ""
    selected: bool = False


@dataclass(frozen=True)
class VaracTxSetupState:
    cluster_name: str
    members: tuple[VaracTxMemberState, ...]
    scope: str = ""
    status: str = ""
    detail: str = ""
    busy: bool = False
    can_choose_scope: bool = True
    ports_published: bool = False
    primary_action: str = ""
    primary_label: str = ""
    can_continue_later: bool = True
    can_restore: bool = False
    can_select_members: bool = False
    primary_enabled: bool = True


class _MemberCard(QGroupBox):
    action_requested = Signal(str, str)
    selection_changed = Signal(str, bool)

    def __init__(self, member: VaracTxMemberState, parent: QWidget | None = None, *, theme):
        super().__init__(parent)
        self._member_id = member.member_id
        self.setObjectName("varacTxMemberCard")
        layout = QVBoxLayout(self)
        self.identity = QLabel(self)
        self.identity.setWordWrap(True)
        layout.addWidget(self.identity)
        self.include = QCheckBox("Include this radio", self)
        self.include.clicked.connect(lambda checked: self.selection_changed.emit(self._member_id, checked))
        self.include.hide()
        layout.addWidget(self.include)
        self.action = QPushButton(self)
        self.action.setStyleSheet(button_style("primary", theme))
        self.action.clicked.connect(self._request_action)
        layout.addWidget(self.action, alignment=Qt.AlignmentFlag.AlignLeft)
        self.detail = QLabel(self)
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.form = form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.proxy_host = self._value_field("VarAC host")
        self.proxy_port = self._value_field("VarAC port")
        self.direct_host = self._value_field("Original host")
        self.direct_port = self._value_field("Original port")
        form.addRow("VarAC host", self.proxy_host)
        form.addRow("VarAC port", self.proxy_port)
        form.addRow("Original host", self.direct_host)
        form.addRow("Original port", self.direct_port)
        layout.addLayout(form)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self._action_name = ""
        self.update_member(member, False)

    def _value_field(self, accessible_name: str) -> QLineEdit:
        field = QLineEdit(self)
        field.setReadOnly(True)
        field.setAccessibleName(accessible_name)
        return field

    def _request_action(self) -> None:
        if self._action_name:
            self.action_requested.emit(self._action_name, self._member_id)

    def update_member(self, member: VaracTxMemberState, busy: bool) -> None:
        self.setTitle(member.radio_name)
        self.identity.setText(
            f"{member.instance_name} · Instance {member.instance_number} · {member.backend}"
        )
        self.proxy_host.setText(member.proxy_host)
        self.proxy_port.setText(str(member.proxy_port) if member.proxy_port is not None else "")
        self.direct_host.setText(member.direct_host)
        self.direct_port.setText(str(member.direct_port) if member.direct_port is not None else "")
        self.status.setText(member.status)
        self.detail.setText(member.detail)
        self.detail.setVisible(bool(member.detail))
        self._action_name = member.action
        self.action.setText(member.action_label)
        self.action.setAccessibleName(f"{member.action_label} for {member.radio_name}" if member.action else "")
        self.action.setVisible(bool(member.action and member.action_label))
        self.action.setEnabled(not busy)

    def set_selection(self, member: VaracTxMemberState, *, visible: bool, editable: bool) -> None:
        self.include.setAccessibleName(f"Include {member.radio_name} in VarAC port setup")
        self.include.setChecked(member.selected)
        self.include.setVisible(visible)
        self.include.setEnabled(editable)

    def show_proxy_fields(self, visible: bool) -> None:
        for field in (self.proxy_host, self.proxy_port):
            self.form.setRowVisible(field, visible)


class VaracTxSetupWidget(QWidget):
    """Show a caller-supplied immutable setup snapshot and emit user actions."""

    scope_changed = Signal(str)
    member_selection_changed = Signal(str, bool)
    action_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None, *, theme=None, stock_test_mode=False,
                 stock_ptt_mode=False):
        super().__init__(parent)
        self.setObjectName("varacTxSetup")
        self._state: VaracTxSetupState | None = None
        self._cards: dict[str, _MemberCard] = {}
        self._theme = theme or get_theme("light")
        self._next_style = button_style("primary", self._theme)
        self._blocked_style = label_style("danger", self._theme, weight=600)
        layout = QVBoxLayout(self)
        self.heading = QLabel(self)
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        self.all_members = QRadioButton("All VarAC instances in this cluster", self)
        self.busy_radio = QRadioButton("Per-radio TX coordination", self)
        self.all_members.setAccessibleDescription(
            "Protected activity can hold every VarAC instance listed below."
        )
        radio_description = "Connection setup only. Net-based holds are still being verified."
        if stock_test_mode or stock_ptt_mode:
            mode = "Stock FLRig PTT." if stock_ptt_mode else "Stock FLRig test with RF disabled."
            radio_description = (
                f"{mode} A net or NCS waits for the current VarAC connection to finish, "
                "then holds new VarAC transmit requests on that radio."
            )
        self.busy_radio.setAccessibleDescription(radio_description)
        self.scope_buttons = QButtonGroup(self)
        self.scope_buttons.addButton(self.all_members)
        self.scope_buttons.addButton(self.busy_radio)
        self.all_members.clicked.connect(lambda: self.scope_changed.emit("cluster"))
        self.busy_radio.clicked.connect(lambda: self.scope_changed.emit("radio"))
        layout.addWidget(self.all_members)
        self.cluster_explanation = QLabel(
            "Enable Cluster PTT Lock in each VarAC instance. A busy VarAC instance "
            "can also hold its peers.", self
        )
        self.cluster_explanation.setWordWrap(True)
        layout.addWidget(self.cluster_explanation)
        layout.addWidget(self.busy_radio)
        self.radio_explanation = QLabel(radio_description, self)
        self.radio_explanation.setWordWrap(True)
        layout.addWidget(self.radio_explanation)
        notice = (
            "Connection test ports are read-only. For normal VarAC operation, use direct control. "
            "CommsPlan must be running while VarAC uses them."
        )
        if stock_test_mode or stock_ptt_mode:
            notice = (
                "Once the route is ready, VarAC can transmit and change frequency outside the net hold. "
                "CommsPlan must be running while VarAC uses these ports. During crash recovery, "
                "leave other apps on the same radio idle."
            )
            if stock_test_mode:
                notice = "Keep RF physically inhibited for this test. " + notice
        self.notice = QLabel(notice, self)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.summary_detail = QLabel(self)
        self.summary_detail.setWordWrap(True)
        layout.addWidget(self.summary_detail)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.member_container = QWidget(self.scroll)
        self.member_layout = QVBoxLayout(self.member_container)
        self.member_layout.setContentsMargins(0, 0, 0, 0)
        self.member_layout.addStretch(1)
        self.scroll.setWidget(self.member_container)
        layout.addWidget(self.scroll, 1)
        self.apply_instruction = QLabel(
            "Close the selected VarAC instances, then click Apply in VarAC.", self
        )
        self.apply_instruction.setWordWrap(True)
        layout.addWidget(self.apply_instruction)
        actions = WrappingControlLayout(alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(actions)
        self.primary = QPushButton(self)
        self.primary.clicked.connect(self._primary_requested)
        actions.addWidget(self.primary)
        self.verify = QPushButton("Verify connections", self)
        self.verify.clicked.connect(lambda: self.action_requested.emit("verify", ""))
        actions.addWidget(self.verify)
        self.restore = QPushButton("Restore direct control", self)
        self.restore.setStyleSheet(button_style("eligible_warning", self._theme))
        self.restore.clicked.connect(lambda: self.action_requested.emit("restore", ""))
        actions.addWidget(self.restore)
        self.later = QPushButton("Later", self)
        self.later.clicked.connect(lambda: self.action_requested.emit("later", ""))
        actions.addWidget(self.later)

    def _primary_requested(self) -> None:
        if self._state and self._state.primary_action:
            self.action_requested.emit(self._state.primary_action, "")

    def set_state(self, state: VaracTxSetupState) -> None:
        """Render a saved snapshot without emitting operator-intent signals."""
        self._state = state
        self.heading.setText(f"VarAC hold · {state.cluster_name}")
        self.scope_buttons.setExclusive(False)
        self.all_members.setChecked(state.scope == "cluster")
        self.busy_radio.setChecked(state.scope == "radio")
        self.scope_buttons.setExclusive(True)
        self.all_members.setEnabled(state.can_choose_scope and not state.busy)
        self.busy_radio.setEnabled(state.can_choose_scope and not state.busy)
        self.radio_explanation.setVisible(state.scope == "radio")
        self.cluster_explanation.setVisible(state.scope == "cluster")
        self.notice.setVisible(state.scope == "radio" and state.ports_published)
        self.summary.setText(state.status)
        self.summary.setStyleSheet(self._blocked_style if state.status == "Apply blocked" else "")
        self.summary.setVisible(bool(state.status))
        self.summary_detail.setText(state.detail)
        self.summary_detail.setVisible(bool(state.detail))
        show_primary = bool(state.primary_action and state.primary_label)
        self.apply_instruction.setText(
            f"Close the selected VarAC instances, then click {state.primary_label}."
        )
        self.apply_instruction.setVisible(show_primary and state.primary_action == "apply")
        self.primary.setText(state.primary_label)
        start_available = state.primary_action == "verify" and any(member.action == "start" for member in state.members)
        self.primary.setStyleSheet("" if start_available else self._next_style)
        self.primary.setVisible(show_primary)
        self.primary.setEnabled(not state.busy and state.primary_enabled)
        self.verify.setVisible(state.primary_action == "apply")
        self.verify.setEnabled(not state.busy)
        self.restore.setVisible(state.can_restore)
        self.restore.setEnabled(not state.busy)
        self.later.setVisible(state.can_continue_later)
        self.later.setEnabled(not state.busy)
        ids = tuple(member.member_id for member in state.members)
        if len(set(ids)) != len(ids):
            raise ValueError("VarAC member IDs must be unique")
        for member_id in tuple(self._cards):
            if member_id not in ids:
                card = self._cards.pop(member_id)
                self.member_layout.removeWidget(card)
                card.deleteLater()
        for index, member in enumerate(state.members):
            card = self._cards.get(member.member_id)
            if card is None:
                card = _MemberCard(member, self.member_container, theme=self._theme)
                card.action_requested.connect(self.action_requested.emit)
                card.selection_changed.connect(self.member_selection_changed.emit)
                self._cards[member.member_id] = card
            self.member_layout.insertWidget(index, card)
            card.update_member(member, state.busy)
            card.set_selection(member, visible=state.scope == "radio",
                               editable=state.can_select_members and not state.busy)
            show_proxy = state.ports_published and state.scope == "radio" and member.proxy_port is not None
            card.show_proxy_fields(show_proxy)
            if not show_proxy:
                card.proxy_host.clear()
                card.proxy_port.clear()
            card.proxy_host.setEnabled(show_proxy)
            card.proxy_port.setEnabled(show_proxy)
