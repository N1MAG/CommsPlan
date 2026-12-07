"""Cached, explicit location assignments for a named BBS access policy."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QLabel, QLineEdit, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from freqinout.gui.theme import (
    ThemedItemCheckDelegate, active_app_theme, font_derived_widget_height,
    item_view_height_for_rows, label_style,
)


class PolicyLocationSelector(QWidget):
    """Choose zero or more locations from a caller-supplied snapshot.

    Programmatic loads do not emit ``changed``. The selector never reads or
    persists policy data; callers validate and save the returned identifiers.
    """

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = ()
        self._selected = set()
        self._read_only = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search locations")
        self.search_edit.setAccessibleName("Search locations")
        layout.addWidget(self.search_edit)
        self.tree = QTreeWidget(self)
        self.tree.setHeaderLabels(["Location", "Saved policies", "Current access"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setItemDelegateForColumn(0, ThemedItemCheckDelegate(self.tree, text_beside=True))
        self.tree.setMinimumSize(0, 0)
        self.tree.header().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.tree)
        self.status_label = QLabel(self)
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(label_style("muted", active_app_theme()))
        layout.addWidget(self.status_label)
        self.search_edit.textChanged.connect(self._apply_filter)
        self.tree.itemChanged.connect(self._item_changed)
        self._resize_tree()
        self._update_status()

    def set_locations(self, rows):
        """Replace the cached snapshot; preserve selected IDs that disappeared."""
        rows = tuple(dict(row) for row in rows)
        known = {str(row["id"]) for row in rows}
        missing = self._selected - known
        self._rows = rows
        self._selected = missing | {str(row["id"]) for row in rows if row.get("assigned", False)}
        self._rebuild()

    def selected_ids(self):
        # Preserve supplied row order; missing IDs follow deterministically.
        ordered = [str(row["id"]) for row in self._rows if str(row["id"]) in self._selected]
        return tuple(dict.fromkeys(ordered + sorted(self._selected - set(ordered))))

    def set_selected_ids(self, ids):
        self._selected = {str(ident) for ident in ids}
        self._rebuild()

    def set_read_only(self, read_only):
        self._read_only = bool(read_only)
        self._rebuild()

    def _rebuild(self):
        with QSignalBlocker(self.tree):
            self.tree.clear()
            for row in self._rows:
                ident = str(row["id"])
                name = str(row.get("name") or "")
                other = str(row["policy_label"]) if "policy_label" in row else ", ".join(str(value) for value in row.get("other_policies", ()))
                access = str(row.get("access_label") or "")
                warning = str(row.get("warning") or "")
                if not row.get("enabled", True):
                    access = f"{access} · Inactive" if access else "Inactive"
                if warning:
                    access = f"{access} · {warning}" if access else warning
                item = QTreeWidgetItem(self.tree, [name, other, access])
                item.setData(0, Qt.UserRole, ident)
                item.setData(0, Qt.UserRole + 1, " ".join((name, other, access)).casefold())
                item.setCheckState(0, Qt.Checked if ident in self._selected else Qt.Unchecked)
                if self._read_only:
                    item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
                for column, text in enumerate((name, other, access)):
                    item.setToolTip(column, text)
            known = {str(row["id"]) for row in self._rows}
            for ident in sorted(self._selected - known):
                item = QTreeWidgetItem(self.tree, ["Unavailable location", "", "Location unavailable; remove or repair assignment"])
                item.setData(0, Qt.UserRole, ident)
                item.setData(0, Qt.UserRole + 1, None)
                item.setCheckState(0, Qt.Checked)
                if self._read_only:
                    item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
        self._apply_filter()
        self._resize_tree()

    def _apply_filter(self, *_args):
        query = self.search_edit.text().strip().casefold()
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            searchable = item.data(0, Qt.UserRole + 1)
            # An unavailable assignment is safety-relevant even during search.
            item.setHidden(searchable is not None and bool(query) and query not in searchable)
        self._update_status()

    def _item_changed(self, item, column):
        if column != 0:
            return
        ident = item.data(0, Qt.UserRole)
        if item.checkState(0) == Qt.Checked:
            self._selected.add(ident)
        else:
            self._selected.discard(ident)
        self._update_status()
        self.changed.emit()

    def _update_status(self):
        hidden = sum(1 for i in range(self.tree.topLevelItemCount())
                     if self.tree.topLevelItem(i).isHidden()
                     and self.tree.topLevelItem(i).checkState(0) == Qt.Checked)
        text = f"{len(self._selected)} selected · {len(self._rows)} total locations"
        if hidden:
            text += f" · {hidden} selected hidden by search"
        self.status_label.setText(text)

    def _resize_tree(self):
        height = item_view_height_for_rows(self.tree, visible_rows=6, include_header=False)
        height += font_derived_widget_height(self.tree.header(), vertical_padding=10, floor=0)
        self.tree.setMaximumHeight(height)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange):
            if hasattr(self, "tree"):
                self._resize_tree()
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange):
            if hasattr(self, "status_label"):
                self.status_label.setStyleSheet(label_style("muted", active_app_theme()))
