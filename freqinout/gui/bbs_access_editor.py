"""Reviewed, draft-only access policy editor shared by BBS and inbound Guard."""
from __future__ import annotations

from pathlib import Path
import json
from copy import deepcopy
import weakref

from shiboken6 import isValid

from PySide6.QtCore import QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from freqinout.core.bbs_access_policy import (
    effective_callsigns, group_refresh_preview, load_access_families, load_access_lookup, normalize_access_policy, refresh_access_policy,
)
from freqinout.core.config_paths import get_config_dir
from freqinout.gui.theme import ThemedCheckBox, ThemedItemCheckDelegate
from freqinout.gui.responsive_geometry import CompactActionRow
from freqinout.gui.identity_collection import IdentityCollection


# A running loader outlives its editor safely. Queued results target typed
# slots on the GUI-affine loader, which checks a weak editor reference before
# publishing. Direct queued Python-object delivery to a deleted QWidget can
# crash the PySide QtQml error-handler path; do not reconnect that receiver.
_ROSTER_JOBS: set[QThread] = set()


class _RosterLoader(QThread):
    loaded = Signal(int, str, object)
    failed = Signal(int, str)

    def __init__(self, generation: int, action: str, path: Path, editor):
        super().__init__()
        self.generation, self.action, self.path = generation, action, path
        self._editor = weakref.ref(editor)
        self.loaded.connect(self.dispatch_loaded)
        self.failed.connect(self.dispatch_failed)

    @Slot(int, str, object)
    def dispatch_loaded(self, generation, action, families):
        editor = self._editor()
        if editor is not None and isValid(editor):
            editor._roster_loaded(generation, action, families)

    @Slot(int, str)
    def dispatch_failed(self, generation, error):
        editor = self._editor()
        if editor is not None and isValid(editor):
            editor._roster_failed(generation, error)

    def run(self):
        try:
            families = load_access_lookup(self.path) if self.action.startswith("lookup") else load_access_families(self.path)
        except Exception as exc:
            self.failed.emit(self.generation, str(exc))
            return
        self.loaded.emit(self.generation, self.action, families)

    @Slot()
    def release(self):
        _ROSTER_JOBS.discard(self)
        self.deleteLater()


class BbsAccessEditor(QWidget):
    changed = Signal()

    def __init__(self, parent=None, *, operator_db_path=None):
        super().__init__(parent)
        self._operator_db_path = Path(operator_db_path) if operator_db_path else get_config_dir() / "config" / "freqinout_nets.db"
        self._policy = normalize_access_policy(None)
        self._generation = 0
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel("Manual callsigns"))
        self.manual_edit = QLineEdit()
        self.manual_edit.setPlaceholderText("Callsign; add more with commas")
        self.manual_edit.setAccessibleName("Manually allowed callsigns")
        layout.addWidget(self.manual_edit)
        self.source_summary = QLabel()
        self.source_summary.setWordWrap(True)
        self.source_summary.setTextFormat(Qt.PlainText)
        self.source_summary.hide()
        self.snapshot_count = QLabel()
        self.snapshot_count.hide()
        self.membership_display = QLabel()
        self.membership_display.setWordWrap(True)
        self.membership_display.setTextFormat(Qt.PlainText)
        self.membership_display.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.membership_display.setAccessibleName("Reviewed group callsigns")
        self.membership_display.hide()
        self.group_identities = IdentityCollection('Groups', preview_limit=6, empty_text='Choose groups to use trusted roster members')
        layout.addWidget(self.group_identities)
        # Retain the existing read-only field API for consumers; the visible
        # label wraps the same snapshot instead of clipping it to one line.
        self.derived_summary = QLineEdit(self)
        self.derived_summary.setReadOnly(True)
        self.derived_summary.setAccessibleName("Reviewed group callsigns")
        self.derived_summary.hide()
        self.choose_button = QPushButton("Choose groups…")
        self.refresh_button = QPushButton("Refresh members…")
        self.refresh_button.setToolTip("Refresh selected groups from HF Operators, then review membership changes.")
        self.group_actions = CompactActionRow(self.choose_button, self.refresh_button)
        layout.addWidget(self.group_actions)
        self.callsign_identities = IdentityCollection('Reviewed group callsigns', empty_text='No reviewed group members')
        self.callsign_identities.setToolTip('Saved group snapshot. Manual callsigns above are retained separately.')
        layout.addWidget(self.callsign_identities)
        self.status_label = QLabel("Group membership changes apply only after review.")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setToolTip("Only explicit reviewed changes update the draft. Save the owning section to apply it.")
        layout.addWidget(self.status_label)
        self.manual_edit.textChanged.connect(self._manual_changed)
        self.choose_button.clicked.connect(lambda: self._load_roster("choose"))
        self.refresh_button.clicked.connect(lambda: self._load_roster("refresh"))
        self._render()

    def set_policy(self, value, legacy_callsigns=()):
        self._generation += 1
        self._invalid_policy = None
        self._policy_error = ''
        try:
            self._policy = normalize_access_policy(value, legacy_callsigns=legacy_callsigns)
        except ValueError as exc:
            # Presentation may be empty, but never return that empty view as
            # authorization or overwrite damaged source data during retention.
            self._invalid_policy = deepcopy(value)
            self._policy_error = str(exc)
            self._policy = normalize_access_policy(None)
        self.manual_edit.blockSignals(True)
        self.manual_edit.setText(", ".join(self._policy["manual_callsigns"]))
        self.manual_edit.blockSignals(False)
        self._busy = False
        self.choose_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self._render()

    def policy(self):
        if getattr(self, '_policy_error', ''):
            raise ValueError(self._policy_error)
        return normalize_access_policy(self._policy)

    def serialized_policy(self):
        if getattr(self, '_policy_error', ''):
            return deepcopy(self._invalid_policy)
        return json.dumps(self.policy(), sort_keys=True, separators=(',', ':'))

    def draft_policy(self):
        """Retain source data without treating an invalid draft as access intent."""
        return deepcopy(self._invalid_policy) if getattr(self, '_policy_error', '') else self.policy()

    def hideEvent(self, event):
        # A delayed roster read must never open a review over another workspace.
        self._generation += 1
        self._busy = False
        editable = not getattr(self, '_policy_error', '') and not (self._policy.get('role_sources') and type(self) is BbsAccessEditor)
        self.choose_button.setEnabled(editable)
        self.refresh_button.setEnabled(editable)
        super().hideEvent(event)

    def _manual_changed(self):
        policy = dict(self._policy)
        policy["manual_callsigns"] = self.manual_edit.text()
        self._policy = normalize_access_policy(policy)
        self.changed.emit()

    def _render(self):
        sources = self._policy["group_sources"]
        self.source_summary.setText("Selected groups: " + (
            "; ".join(f"{row['family']} / {', '.join(row['groups'])}" for row in sources) or "none"
        ))
        # The legacy Guard editor has no role selector. Preserve an imported
        # role-bearing scope visibly and read-only rather than silently editing
        # just its groups/manual projection. BBS uses the role-capable subclass.
        invalid = bool(getattr(self, '_policy_error', ''))
        role_readonly = bool(self._policy.get('role_sources')) and type(self) is BbsAccessEditor
        self.manual_edit.setReadOnly(role_readonly or invalid)
        if role_readonly:
            self.source_summary.setText(self.source_summary.text() + '\nRetained roles: ' +
                ', '.join(self._policy['role_sources']) +
                f" · {len(self._policy['resolved_role_callsigns'])} reviewed role callsigns")
            self.status_label.setText('Retained roles: ' + ', '.join(self._policy['role_sources']) +
                f" · {len(self._policy['resolved_role_callsigns'])} reviewed role callsigns. "
                'This scope is read-only in File RX Guard; membership is preserved without changes.')
            self.choose_button.setEnabled(False)
            self.refresh_button.setEnabled(False)
        elif self.status_label.text().startswith(('Retained roles:', 'Saved membership is invalid')):
            self.status_label.setText('Group membership changes apply only after review.')
        if invalid:
            self.status_label.setText('Saved membership is invalid and retained unchanged. ' + self._policy_error)
            self.choose_button.setEnabled(False)
            self.refresh_button.setEnabled(False)
        resolved = self._policy["resolved_group_callsigns"]
        self.group_identities.set_entries((group, row['family']) for row in sources for group in row['groups'])
        self.callsign_identities.set_entries((call, '') for call in resolved)
        self.snapshot_count.setText(f"Reviewed group members: {len(resolved)}")
        self.membership_display.setText(", ".join(resolved) or "None")
        self.derived_summary.setText(f"Reviewed group callsigns ({len(resolved)}): " + (", ".join(resolved) or "none"))

    def _load_roster(self, action):
        if getattr(self, '_policy_error', ''):
            self._render()
            return
        if self._policy.get('role_sources') and type(self) is BbsAccessEditor:
            self._render()
            return
        if self._busy:
            return
        self._busy = True
        self._generation += 1
        self.choose_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.status_label.setText("Loading HF Operators…")
        job = _RosterLoader(self._generation, action, self._operator_db_path, self)
        _ROSTER_JOBS.add(job)
        job.finished.connect(job.release)
        job.start()

    @Slot(int, str)
    def _roster_failed(self, generation, error):
        if generation != self._generation:
            return
        self._busy = False
        self.choose_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.status_label.setText("Could not load HF Operators; saved access remains unchanged. " + error)

    @Slot(int, str, object)
    def _roster_loaded(self, generation, action, families):
        if generation != self._generation:
            return
        self._busy = False
        self.choose_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        if not families and action == "choose" and not self._policy["group_sources"]:
            self.status_label.setText("No HF Operator groups are available. Add group assignments in HF Operators, or refresh saved sources to review removals.")
            return
        candidate = self.policy()
        if action == "choose":
            sources = self._choose_sources(families)
            if sources is None:
                self.status_label.setText("Group selection cancelled; access remains unchanged.")
                return
            candidate["group_sources"] = sources
        candidate = refresh_access_policy(candidate, families)
        self._review_missing_families = sorted({row["family"] for row in candidate["group_sources"] if row["family"] not in families})
        if self._review_policy(candidate):
            self._policy = candidate
            self._render()
            self.changed.emit()
            self.status_label.setText("Reviewed access draft updated. Save to apply.")
        else:
            self.status_label.setText("Review cancelled; access remains unchanged.")

    def _choose_sources(self, families):
        dialog = QDialog(self)
        dialog.setWindowTitle("Choose trusted HF Operator groups")
        layout = QVBoxLayout(dialog)
        hint = QLabel("Select a whole family or individual subgroups. Only trusted roster members are included; a group is not a trust credential. Selected empty or unavailable groups remain visible.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        show_empty = ThemedCheckBox("Show groups with no trusted members")
        layout.addWidget(show_empty)
        tree = QTreeWidget()
        tree.setHeaderLabels(["Family / subgroup", "Trusted members"])
        tree.setItemDelegateForColumn(0, ThemedItemCheckDelegate(tree, text_beside=True))
        tree.header().setSectionResizeMode(QHeaderView.Interactive)
        selected = {(row["family"], group) for row in self._policy["group_sources"] for group in row["groups"]}
        parents = set(families) | {parent for parent, _group in selected}
        ordered_parents = sorted(parents, key=lambda parent: (
            not bool(families.get(parent) and families[parent].trusted_callsigns), parent))
        for parent in ordered_parents:
            family = families.get(parent)
            counts = dict(family.trusted_callsigns_by_group) if family else {}
            parent_count = len(family.trusted_callsigns) if family else 0
            members = set(family.members) if family else set()
            members.update(group for selected_parent, group in selected if selected_parent == parent)
            root = QTreeWidgetItem(tree, [parent + " (family)", str(parent_count) if family else "Unavailable"])
            root.setData(0, Qt.UserRole, (parent, parent))
            root.setCheckState(0, Qt.Checked if (parent, parent) in selected else Qt.Unchecked)
            root.setToolTip(0, parent + " (family)" + (" — unavailable in the current roster" if not family else ""))
            for group in sorted(members - {parent}, key=lambda group: (
                    not bool(counts.get(group)), group)):
                available = bool(family and group in family.members)
                count = len(counts.get(group, ()))
                item = QTreeWidgetItem(root, [group, str(count) if available else "Unavailable"])
                item.setData(0, Qt.UserRole, (parent, group))
                item.setCheckState(0, Qt.Checked if (parent, group) in selected else Qt.Unchecked)
                item.setToolTip(0, parent + " / " + group + (" — unavailable in the current roster" if not available else ""))
                item.setData(0, Qt.UserRole + 1, count)
            root.setData(0, Qt.UserRole + 1, parent_count)
            root.setExpanded(True)

        def update_visibility():
            for index in range(tree.topLevelItemCount()):
                root = tree.topLevelItem(index)
                visible_child = False
                for child_index in range(root.childCount()):
                    item = root.child(child_index)
                    visible = show_empty.isChecked() or item.data(0, Qt.UserRole + 1) > 0 or item.checkState(0) == Qt.Checked
                    item.setHidden(not visible)
                    visible_child |= visible
                root.setHidden(not (show_empty.isChecked() or root.data(0, Qt.UserRole + 1) > 0
                                    or root.checkState(0) == Qt.Checked or visible_child))

        show_empty.toggled.connect(update_visibility)
        tree.itemChanged.connect(lambda *_args: update_visibility())
        update_visibility()
        layout.addWidget(tree)
        # Use the active font and the actual labels. Keep a horizontal scrollbar
        # available when content is wider than the available screen.
        tree.resizeColumnToContents(0)
        tree.resizeColumnToContents(1)
        metrics = tree.fontMetrics()
        tree.setColumnWidth(0, tree.columnWidth(0) + metrics.height() + 10)
        width = tree.columnWidth(0) + tree.columnWidth(1) + 6 * metrics.height()
        screen = dialog.screen()
        available = screen.availableGeometry() if screen else None
        max_width = int(available.width() * 0.9) if available else width
        max_height = int(available.height() * 0.85) if available else 24 * metrics.height()
        dialog.resize(min(max_width, max(width, 32 * metrics.averageCharWidth())),
                      min(max_height, 24 * metrics.height()))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return None
        sources = []
        for index in range(tree.topLevelItemCount()):
            root = tree.topLevelItem(index)
            items = [root] + [root.child(i) for i in range(root.childCount())]
            groups = [item.data(0, Qt.UserRole)[1] for item in items if item.checkState(0) == Qt.Checked]
            if groups:
                sources.append({"family": root.data(0, Qt.UserRole)[0], "groups": groups})
        return sources

    def _review_policy(self, candidate):
        preview = group_refresh_preview(self._policy, candidate)
        dialog = QDialog(self)
        dialog.setWindowTitle("Review access changes")
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText("\n\n".join([
            "Unavailable selected families: " + (", ".join(getattr(self, "_review_missing_families", ())) or "none") + ". Their derived callsigns will be removed.",
            "Added: " + (", ".join(preview["added"]) or "none"),
            "Removed: " + (", ".join(preview["removed"]) or "none"),
            "Unchanged: " + (", ".join(preview["unchanged"]) or "none"),
            "Manually allowed (retained): " + (", ".join(candidate["manual_callsigns"]) or "none"),
            "Resulting allowed callsigns: " + (", ".join(effective_callsigns(candidate)) or "none"),
        ]))
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Apply | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Apply).clicked.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.Accepted
