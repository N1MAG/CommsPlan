"""Presentation-only shared operator edits; the owner previews and commits them."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from freqinout.core.group_utils import normalize_group_name
from freqinout.core.operator_roles import normalize_operator_role
from freqinout.gui.dropdown_checklist import DropdownChecklist
from freqinout.gui.theme import fit_child_combo_boxes


def _group(value: object) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in str(value or "")):
        return ""
    name = normalize_group_name(value)
    if not name or len(name) > 120 or not name.isprintable():
        return ""
    return name


class BulkOperatorForm(QWidget):
    """Collect independently enabled changes without reading or writing data."""

    changed = Signal()

    def __init__(self, context: dict, parent: QWidget | None = None):
        super().__init__(parent)
        self._operators = tuple(context.get("operators") or ())
        self.change_checks = {}
        group_values = list(context.get("groups") or ())
        for operator in self._operators:
            group_values.extend(operator.get("groups") or ())
        self._group_names = sorted({name for raw in group_values if (name := _group(raw))})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignTop)

        self.role_combo = QComboBox(self)
        self.role_combo.setEditable(True)
        self.role_combo.setInsertPolicy(QComboBox.NoInsert)
        self.role_combo.setAccessibleName("New operator role")
        self.role_combo.completer().setFilterMode(Qt.MatchContains)
        roles = {name for raw in tuple(context.get("roles") or ()) + ("HUB", "HUB-ALT", "NCS", "ANCS", "PEER")
                 if (name := normalize_operator_role(str(raw or "")))}
        self.role_combo.addItem("")
        self.role_combo.addItems(sorted(roles))
        role_values = {str(row.get("group_role") or "") for row in self._operators}
        self.role_combo.setCurrentText(next(iter(role_values)) if len(role_values) == 1 else "")
        self.role_combo.lineEdit().setPlaceholderText("Mixed" if len(role_values) > 1 else "Blank clears role")
        self._add_field(layout, "group_role", "Role", self.role_combo, self._current_text("group_role"))

        self.tier_edit = QLineEdit(self)
        self.tier_edit.setAccessibleName("New operator tier")
        tier_values = {str(row.get("tier") or "") for row in self._operators}
        self.tier_edit.setText(next(iter(tier_values)) if len(tier_values) == 1 else "")
        self.tier_edit.setPlaceholderText("Mixed" if len(tier_values) > 1 else "Blank clears tier")
        self._add_field(layout, "tier", "Tier", self.tier_edit, self._current_text("tier"))

        self.trust_combo = QComboBox(self)
        self.trust_combo.setAccessibleName("New operator trust")
        self.trust_combo.addItem("Mixed / choose trust", None)
        self.trust_combo.addItem("Trusted", 1)
        self.trust_combo.addItem("Untrusted", 0)
        self._add_field(layout, "trusted", "Trust", self.trust_combo, self._trust_current())

        group_controls = QWidget(self)
        group_layout = QVBoxLayout(group_controls)
        group_layout.setContentsMargins(0, 0, 0, 0)
        group_layout.setAlignment(Qt.AlignTop)
        self.group_mode = QComboBox(group_controls)
        self.group_mode.setAccessibleName("Group change method")
        for label, value in (("Add", "add"), ("Remove", "remove"), ("Replace", "replace")):
            self.group_mode.addItem(label, value)
        self.group_mode.setToolTip('Add keeps existing memberships. Remove drops only selected groups. Replace uses exactly the selected set. Review parent and region effects before applying.')
        group_layout.addWidget(self.group_mode)
        self.group_choices = DropdownChecklist("Groups", group_controls)
        self.group_choices.setAccessibleName("Groups to change")
        self.group_choices.set_options([(name, name) for name in self._group_names],
                                       selected_values=[], select_all_when_empty=False)
        group_layout.addWidget(self.group_choices)
        entry = QHBoxLayout()
        self.group_input = QLineEdit(group_controls)
        self.group_input.setAccessibleName("Find or enter group")
        self.group_input.setPlaceholderText("Find or enter group")
        self.group_input.setCompleter(QCompleter(self._group_names, self.group_input))
        self.group_add = QPushButton("Add group", group_controls)
        entry.addWidget(self.group_input, 1)
        entry.addWidget(self.group_add)
        group_layout.addLayout(entry)
        self.group_error = QLabel(group_controls)
        self.group_error.setWordWrap(True)
        self.group_error.hide()
        group_layout.addWidget(self.group_error)
        self.replace_warning = QLabel("Replacing with no groups will clear all memberships.", group_controls)
        self.replace_warning.setWordWrap(True)
        self.replace_warning.hide()
        group_layout.addWidget(self.replace_warning)
        self._add_field(layout, "groups", "Groups", group_controls, self._groups_current())

        self.role_combo.currentTextChanged.connect(self._changed)
        self.tier_edit.textChanged.connect(self._changed)
        self.trust_combo.currentIndexChanged.connect(self._changed)
        self.group_mode.currentIndexChanged.connect(self._changed)
        self.group_choices.selectionChanged.connect(self._changed)
        self.group_input.textChanged.connect(self._changed)
        self.group_input.returnPressed.connect(self._add_group)
        self.group_add.clicked.connect(self._add_group)
        fit_child_combo_boxes(self)
        self._update_warning()

    def _add_field(self, layout, key, title, control, current):
        check = QCheckBox(f"Change {title}", self)
        self.change_checks[key] = check
        layout.addWidget(check)
        label = QLabel(f"Current: {current}", self)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        control.setEnabled(False)
        layout.addWidget(control)
        check.toggled.connect(control.setEnabled)
        check.toggled.connect(self._changed)

    def _current_text(self, key):
        values = {str(row.get(key) or "") for row in self._operators}
        if len(values) > 1:
            return "Mixed"
        return next(iter(values), "") or "Not set"

    def _trust_current(self):
        values = {bool(row.get("trusted")) for row in self._operators}
        return "Mixed" if len(values) > 1 else ("Trusted" if values == {True} else "Untrusted")

    def _groups_current(self):
        if any(row.get("groups") is None or row.get("groups_error") for row in self._operators):
            return "Needs review"
        sets = {tuple(sorted({_group(g) for g in row.get("groups", ()) if _group(g)})) for row in self._operators}
        if len(sets) > 1:
            return "Mixed"
        values = next(iter(sets), ())
        shown = ", ".join(values[:4]) or "None"
        return shown + (f" and {len(values) - 4} more" if len(values) > 4 else "")

    def _add_group(self):
        name = _group(self.group_input.text())
        if not name:
            self.group_error.setText("Enter a printable group name of at most 120 characters.")
            self.group_error.show()
            return
        self.group_error.hide()
        selected = self.group_choices.selected_values() | {name}
        if name not in self._group_names:
            self._group_names.append(name)
            self._group_names.sort()
        with QSignalBlocker(self.group_choices):
            self.group_choices.set_options([(value, value) for value in self._group_names],
                                           selected_values=sorted(selected), select_all_when_empty=False)
        self.group_input.completer().model().setStringList(self._group_names)
        self.group_input.clear()
        self._changed()

    def _update_warning(self):
        self.replace_warning.setVisible(self.change_checks["groups"].isChecked()
            and self.group_mode.currentData() == "replace" and not self.group_choices.selected_values())

    def _changed(self, *_args):
        self._update_warning()
        self.changed.emit()

    def changes(self) -> dict:
        """Return enabled changes or raise ValueError for invalid enabled input."""
        result = {}
        if self.change_checks["group_role"].isChecked():
            raw = self.role_combo.currentText()
            role = normalize_operator_role(raw)
            if any(ord(char) < 32 or ord(char) == 127 for char in raw) or (raw.strip() and not role):
                raise ValueError("Enter a valid role of at most 120 characters.")
            result["group_role"] = role
        if self.change_checks["tier"].isChecked():
            result["tier"] = self.tier_edit.text().strip()
        if self.change_checks["trusted"].isChecked():
            trust = self.trust_combo.currentData()
            if trust is None:
                raise ValueError("Choose Trusted or Untrusted.")
            result["trusted"] = int(trust)
        if self.change_checks["groups"].isChecked():
            if self.group_input.text().strip():
                raise ValueError("Add or clear the entered group before continuing.")
            values = tuple(sorted(self.group_choices.selected_values()))
            mode = self.group_mode.currentData()
            if not values and mode != "replace":
                raise ValueError("Select at least one group to add or remove.")
            result["groups"] = {"mode": mode, "values": values}
        return result

    def draft(self):
        """Retain even incomplete text while explicitly reloading baselines."""
        return dict(enabled=tuple(key for key, check in self.change_checks.items() if check.isChecked()),
                    group_role=self.role_combo.currentText(), tier=self.tier_edit.text(),
                    trusted=self.trust_combo.currentData(), mode=self.group_mode.currentData(),
                    groups=tuple(self.group_choices.selected_values()), group_text=self.group_input.text())

    def restore_draft(self, draft):
        self.role_combo.setCurrentText(draft['group_role'])
        self.tier_edit.setText(draft['tier'])
        self.trust_combo.setCurrentIndex(self.trust_combo.findData(draft['trusted']))
        self.group_mode.setCurrentIndex(self.group_mode.findData(draft['mode']))
        self._group_names = sorted(set(self._group_names) | set(draft['groups']))
        self.group_choices.set_options([(name, name) for name in self._group_names],
                                       selected_values=draft['groups'], select_all_when_empty=False)
        self.group_input.completer().model().setStringList(self._group_names)
        self.group_input.setText(draft['group_text'])
        for key, check in self.change_checks.items():
            check.setChecked(key in draft['enabled'])
