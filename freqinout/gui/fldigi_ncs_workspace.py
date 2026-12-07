"""Presentation-only arrangement of the existing FLDigi net-control widgets.

The tab remains the owner of every action, session, draft, and roster value.
Install after its original widget tree is built; call reflow on viewport changes
and refresh_readout after roster changes not reported by the table model.
"""
from __future__ import annotations

import weakref

from PySide6.QtCore import Qt, QObject, Slot
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QSizePolicy,
    QStyle, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from freqinout.gui.responsive_geometry import WrappingControlLayout


class _WorkspaceProjection(QObject):
    """Context-owned readout slots stop before the tab destroys its children."""
    def __init__(self, tab):
        super().__init__(tab)
        self._tab = weakref.ref(tab)
        self.closing = False
        tab.destroyed.connect(self.close)

    @Slot()
    def close(self):
        self.closing = True

    @Slot()
    def refresh(self):
        tab = self._tab()
        if not self.closing and tab is not None:
            refresh_readout(tab)

    @Slot()
    def scope(self):
        tab = self._tab()
        if not self.closing and tab is not None:
            refresh_scope(tab)

    @Slot()
    def resize(self):
        tab = self._tab()
        if not self.closing and tab is not None:
            reflow(tab)


def _lifecycle_group(tab):
    host = QWidget()
    row = QHBoxLayout(host)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    for widget in (tab.start_btn, tab.end_btn, tab.ad_hoc_btn):
        _move(widget, row)
    host.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
    return host


def _label(text):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    return label


def _retire_layout(tab, layout, former_owner):
    """Keep legacy layout references under a hidden Qt widget owner.

    Existing methods retain these layouts. Do not recursively take ownership of
    their QLayoutItems: Qt must retain exactly one owner throughout regrouping.
    """
    former_owner.removeItem(layout)
    layout.setParent(None)
    host = QWidget(tab._ncs_scroll_content)
    host.setLayout(layout)
    host.hide()
    tab._fldigi_retired_hosts.append(host)


def _move(widget, destination):
    # Preserve explicit role-dependent hidden state, not ancestor visibility.
    visible = widget.parent() is None or not widget.isHidden()
    destination.addWidget(widget)
    widget.setVisible(visible)


def _flow_moved(*widgets):
    host = QWidget()
    host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
    row = WrappingControlLayout(host, spacing=6, alignment=Qt.AlignLeft, constrain_width=True)
    for widget in widgets:
        _move(widget, row)
    return host


def install(tab):
    """Regroup existing widgets once. No handler, storage or radio changes."""
    if getattr(tab, '_fldigi_workspace_installed', False):
        return
    tab._fldigi_workspace_installed = True
    projection = _WorkspaceProjection(tab)
    tab._fldigi_workspace_projection = projection
    tab._fldigi_retired_hosts = []
    body = tab._ncs_scroll_content.layout()
    original_session = body.itemAt(0).widget()
    session = QFrame(tab._ncs_scroll_content)
    session_layout = QVBoxLayout(session)

    # The radio chip layout is updated in place by the existing session owner.
    old_radio_row = tab._session_context_row
    old_radio_row.removeItem(tab.ncs_session_chip_layout)
    tab.ncs_session_chip_layout.setParent(None)
    radio_host = QWidget()
    radio_host.setLayout(tab.ncs_session_chip_layout)
    radio_host.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Minimum)

    options = QToolButton()
    options.setText('Session options')
    options.setCheckable(True)
    options.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    options.setArrowType(Qt.RightArrow)
    tab._fldigi_session_options_button = options
    details = QWidget()
    detail_layout = QVBoxLayout(details)
    detail_layout.setContentsMargins(0, 0, 0, 0)
    detail_layout.setSpacing(4)
    detail_layout.addWidget(_flow_moved(_label('Radio:'), radio_host,
                                        _label('Role:'), tab.role_combo,
                                        _label('Net Name:'), tab.net_name_combo))
    details.setVisible(False)
    def toggle_options(checked):
        details.setVisible(checked)
        options.setArrowType(Qt.DownArrow if checked else Qt.RightArrow)
    options.toggled.connect(toggle_options)
    options.setChecked(not tab._net_in_progress)
    tab._fldigi_session_options = details

    tab.next_change_label.setMinimumWidth(0)
    tab.next_change_label.setMaximumWidth(16777215)
    tab.next_change_label.setWordWrap(True)
    tab.next_change_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
    tab.ncs_session_summary_label.setMinimumWidth(0)
    tab.ncs_session_summary_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
    title = _label('FLDigi / SSB Net Control')
    title.setStyleSheet('font-weight: bold;')
    session_rows = [
        _flow_moved(title, options, _lifecycle_group(tab)),
        tab.ncs_session_summary_label,
        details,
        tab.next_change_label,
        _flow_moved(tab.tx_coordination_js8_chk,
                    tab.partner_primary_label, tab.partner_primary_edit, tab.partner_primary_btn,
                    tab.joiner_ncs_label, tab.joiner_ncs_edit,
                    tab.joiner_ancs_label, tab.joiner_ancs_edit, tab.joiner_add_btn,
                    tab.log_assisted_enable_chk, tab.partner_status_label,
                    tab.net_tuning_btn, tab.help_btn),
        _flow_moved(tab.macro_profile_details_btn),
    ]
    # Moved controls keep their original signals; the old frame and layouts
    # retain their Qt ownership, hidden, rather than being recursively drained.
    original_session.hide()
    body.insertWidget(0, session)
    for row in session_rows:
        session_layout.addWidget(row)
    session_layout.setContentsMargins(4, 4, 4, 4)
    session.setFrameShape(QFrame.NoFrame)

    # Pull live intake controls/counts into the roster, leaving their callbacks
    # and role visibility owned by the original tab.
    roster_layout = tab.roster_frame.layout()
    heading = _label('Net roster')
    heading.setStyleSheet('font-weight: bold;')
    count_row = _flow_moved(heading, tab.roster_total_label, tab.roster_tfc_label,
                            tab.roster_qru_label, tab.roster_late_label, tab.save_btn)
    intake = _flow_moved(tab.known_op_edit, tab.add_known_tfc_btn,
                         tab.add_known_qru_btn, tab.add_known_late_btn,
                         tab.add_known_seen_locally_btn, tab.fcc_lookup_btn)
    scope = _flow_moved(_label('Managed by:'), *tab.roster_scope_buttons.values())
    actions = _flow_moved(tab.copy_needs_sync_btn, tab.next_tfc_btn,
                          tab.copy_tfc_btn, tab.copy_qru_btn, tab.copy_late_btn,
                          tab.copy_seen_locally_btn, tab.copy_roster_summary_btn,
                          tab.roster_compare_status_btn, tab.copy_roster_gap_btn,
                          tab.default_sort_btn)
    status = _flow_moved(tab.roster_action_status, tab.post_net_actions_label,
                         tab.copy_state_summary_btn)
    tab._fldigi_status_row = status

    # Retire the old header/scope/action layouts under explicit Qt owners.
    old_rows = [roster_layout.itemAt(index).layout() for index in range(3)]
    for old in old_rows:
        _retire_layout(tab, old, roster_layout)
    for index, row in enumerate((count_row, intake, scope, actions, status)):
        roster_layout.insertWidget(index, row)
    for old in (tab._known_operator_layout, tab._known_buttons_layout):
        _retire_layout(tab, old, body)

    # Reuse the actual table; the side panel is a readout with no save owner.
    work = QWidget()
    work.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
    work_layout = QBoxLayout(QBoxLayout.LeftToRight, work)
    work_layout.setContentsMargins(0, 0, 0, 0)
    work_layout.setSpacing(8)
    detail_host = QWidget()
    detail_box = QVBoxLayout(detail_host)
    detail_box.setContentsMargins(0, 0, 0, 0)
    detail_box.setSpacing(4)
    detail_title = _label('Selected station')
    detail_title.setStyleSheet('font-weight: bold;')
    detail_text = _label('Select a station to see its details.')
    detail_text.setWordWrap(True)
    detail_text.setTextInteractionFlags(Qt.TextSelectableByMouse)
    detail_box.addWidget(detail_title)
    detail_box.addWidget(detail_text)
    detail_box.addStretch(1)
    detail_host.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
    toggle = QToolButton()
    toggle.setCheckable(True)
    toggle.setText('Selected station details')
    toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    toggle.setArrowType(Qt.RightArrow)
    toggle.toggled.connect(lambda checked: toggle.setArrowType(Qt.DownArrow if checked else Qt.RightArrow))
    toggle.toggled.connect(projection.resize)
    tab._fldigi_readout_text = detail_text
    tab._fldigi_readout_title = detail_title
    tab._fldigi_readout_host = detail_host
    tab._fldigi_readout_toggle = toggle
    tab._fldigi_work_layout = work_layout
    tab._fldigi_work_host = work
    work_layout.addWidget(toggle)
    _move(tab.roster_table, work_layout)
    work_layout.addWidget(detail_host)
    roster_layout.addWidget(work, 1)
    tab.roster_table.itemSelectionChanged.connect(projection.refresh)
    model = tab.roster_table.model()
    model.dataChanged.connect(projection.refresh)
    model.rowsRemoved.connect(projection.refresh)
    model.modelReset.connect(projection.refresh)
    tab.role_combo.currentTextChanged.connect(projection.refresh)
    for button in tab.roster_scope_buttons.values():
        button.clicked.connect(projection.scope)
    refresh_scope(tab)
    refresh_readout(tab)
    refresh_notices(tab)
    reflow(tab)


def refresh_notices(tab):
    """Keep meaningful owner-published notices visible without empty rows."""
    if not getattr(tab, '_fldigi_workspace_installed', False):
        return
    text = tab.next_change_label.text().strip()
    tab.next_change_label.setVisible(bool(text) and text != 'Next Scheduled Net: (unknown)')
    has_status = bool(tab.roster_action_status.text().strip())
    tab.roster_action_status.setVisible(has_status)
    tab._fldigi_status_row.setVisible(has_status or not tab.copy_state_summary_btn.isHidden())


def refresh_scope(tab):
    """Add a text marker after the existing owner updates scope styling."""
    selected = tab._current_roster_action_scope()
    for key, button in tab.roster_scope_buttons.items():
        label = tab._roster_action_scope_label(key)
        button.setText(('✓ ' if key == selected else '') + label)
        button.setAccessibleName(f'Manage roster changes as {label}' +
                                 (', selected' if key == selected else ''))


def refresh_readout(tab):
    """Read only the selected row's already-presented values."""
    if not hasattr(tab, '_fldigi_readout_text'):
        return
    if tab._fldigi_workspace_projection.closing:
        return
    table = tab.roster_table
    # QTableWidget resets its model while tearing down its C++ children.
    if not isValid(table) or not isValid(tab._fldigi_readout_text):
        return
    row_count = table.rowCount()
    if getattr(tab, '_fldigi_readout_row_count', None) != row_count:
        # Custom header items move when rows are removed. Keep the ordinary
        # positional row numbers correct only on structural changes.
        tab._fldigi_readout_row_count = row_count
        for index in range(row_count):
            header = table.verticalHeaderItem(index)
            if header is not None:
                header.setText(str(index + 1))
    model = table.selectionModel()
    selection = model.selectedRows() if model is not None else []
    row = selection[0].row() if selection else -1
    previous = getattr(tab, '_fldigi_selected_header_item', None)
    if previous is not None and isValid(previous):
        from PySide6.QtGui import QIcon
        previous.setIcon(QIcon())
    tab._fldigi_selected_header_item = None
    if row >= 0:
        header = table.verticalHeaderItem(row)
        if header is None:
            header = QTableWidgetItem(str(row + 1))
            table.setVerticalHeaderItem(row, header)
        header.setIcon(table.style().standardIcon(QStyle.SP_ArrowRight))
        tab._fldigi_selected_header_item = header
    if row < 0:
        tab._fldigi_readout_title.setText('Selected station')
        tab._fldigi_readout_text.setText('Select a station to see its details.')
        tab._fldigi_readout_toggle.setText('Selected station details')
        return
    def cell(column):
        item = table.item(row, column)
        return item.text().strip() if item is not None else ''
    callsign = cell(tab.COL_CALLSIGN) or 'Unknown'
    category = table.cellWidget(row, tab.COL_CATEGORY)
    status = table.cellWidget(row, tab.COL_TFC_STATUS)
    lines = [
        f'Directed by: {tab._roster_side_value(row, tab.COL_HEARD) or "—"}',
        f'Acknowledged by: {tab._roster_side_value(row, tab.COL_ACKED) or "—"}',
        f'Name: {cell(tab.COL_NAME) or "—"}   State: {cell(tab.COL_STATE) or "—"}',
        f'Keyword: {cell(tab.COL_KEYWORD) or "—"}',
        f'Traffic: {cell(tab.COL_TRAFFIC) or "—"}',
    ]
    if not table.isColumnHidden(tab.COL_TFC_STATUS):
        lines.append(f'TFC status: {status.text() if status is not None else "—"}')
    if not table.isColumnHidden(tab.COL_CATEGORY):
        lines.append(f'Category: {category.currentText() if category is not None else "—"}')
    lines.append(f'Notes: {cell(tab.COL_NOTES) or "—"}')
    lines.append('Edit roster cells directly; Save Check-ins retains your changes.')
    tab._fldigi_readout_title.setText(f'Selected station · {callsign}')
    tab._fldigi_readout_toggle.setText(f'Selected station details · {callsign}')
    tab._fldigi_readout_text.setText('\n'.join(lines))


def reflow(tab):
    """Reflow from viewport geometry only; never reads a backing service."""
    if not hasattr(tab, '_fldigi_work_layout'):
        return
    width = tab._ncs_scroll_area.viewport().width()
    # Cocoa's native checkbox hint can undercount stylesheet indicator spacing.
    # Keep the full participation label readable before laying out its peers.
    for checkbox in (tab.tx_coordination_js8_chk, tab.log_assisted_enable_chk):
        metrics = checkbox.fontMetrics()
        style = checkbox.style()
        indicator = style.pixelMetric(QStyle.PM_IndicatorWidth, None, checkbox)
        gap = style.pixelMetric(QStyle.PM_CheckBoxLabelSpacing, None, checkbox)
        checkbox.setMinimumWidth(metrics.horizontalAdvance(checkbox.text()) + indicator
                                 + gap + 2 * metrics.horizontalAdvance('M'))
    # Reserve readable widths for both surfaces using the active font.
    wide = width >= tab.fontMetrics().horizontalAdvance("M") * 125
    layout = tab._fldigi_work_layout
    toggle, host, table = tab._fldigi_readout_toggle, tab._fldigi_readout_host, tab.roster_table
    # Reparent only on a real wide/compact transition, never routine refresh.
    if getattr(tab, '_fldigi_readout_wide', None) != wide:
        tab._fldigi_readout_wide = wide
        layout.setDirection(QBoxLayout.LeftToRight if wide else QBoxLayout.TopToBottom)
        for widget in (toggle, host, table):
            layout.removeWidget(widget)
        if wide:
            layout.addWidget(table, 4)
            layout.addWidget(host, 1)
        else:
            layout.addWidget(toggle)
            layout.addWidget(host)
            layout.addWidget(table, 1)
    toggle.setVisible(not wide)
    host.setVisible(wide or toggle.isChecked())
    # The existing macro controls retain their owner and simply stack when
    # their natural width does not fit.
    for row in (tab._macro_summary_row, tab._macro_path_row):
        width_needed = sum(row.itemAt(i).sizeHint().width() for i in range(row.count()))
        row.setDirection(QBoxLayout.TopToBottom if width < width_needed + 48 else QBoxLayout.LeftToRight)
    tab._ncs_scroll_content.updateGeometry()
