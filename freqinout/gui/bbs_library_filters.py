"""Cached, operator-selected filters for the shared BBS publishing catalogue.

Radio is context only: no catalogue membership is inferred from a profile.
Group keys are (family, group), as stored in location access policy sources.
"""
from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QBoxLayout, QComboBox, QLabel, QLineEdit, QSizePolicy, QVBoxLayout, QWidget


def _value(record, key, default=None):
    return record.get(key, default) if isinstance(record, Mapping) else getattr(record, key, default)


def _groups(location):
    metadata = _value(location, 'metadata') or {}
    policy = metadata.get('access_policy_v1', {}) if isinstance(metadata, Mapping) else {}
    if not isinstance(policy, Mapping):
        return set()
    result = set()
    sources = policy.get('group_sources', ())
    if not isinstance(sources, (tuple, list)):
        return result
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        family = str(source.get('family') or '').strip()
        groups = source.get('groups', ())
        if not family or not isinstance(groups, (tuple, list)):
            continue
        result.update((family, str(group).strip()) for group in groups if isinstance(group, str) and group.strip())
    return result


class BbsLibraryFilters(QWidget):
    """Filter supplied display rows without reading storage or external state."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._location_groups = {}
        self.radio_combo = QComboBox()
        self.group_combo = QComboBox()
        self.search_edit = QLineEdit()
        self.sort_combo = QComboBox()
        self.radio_combo.setAccessibleName('Radio context')
        self.radio_combo.setToolTip('Review context for the shared catalogue. This does not change a radio’s serving scope or access rules.')
        self.group_combo.setAccessibleName('Location group')
        self.search_edit.setAccessibleName('Search catalogue')
        self.search_edit.setPlaceholderText('Search catalogue')
        self.sort_combo.setAccessibleName('Sort catalogue')
        self.sort_combo.addItem('Newest', 'newest')
        self.sort_combo.addItem('Oldest', 'oldest')
        self.sort_combo.addItem('Filename', 'filename')
        self.sort_combo.addItem('Remaining time', 'remaining')
        self._layout = QBoxLayout(QBoxLayout.TopToBottom, self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        for label, control in (('Radio view', self.radio_combo), ('Group', self.group_combo),
                               ('Search', self.search_edit), ('Sort', self.sort_combo)):
            field = QWidget()
            column = QVBoxLayout(field)
            column.setContentsMargins(0, 0, 0, 0)
            column.addWidget(QLabel(label))
            column.addWidget(control)
            self._layout.addWidget(field, 1)
        self.set_context((), ())
        for control in (self.radio_combo, self.group_combo, self.sort_combo):
            control.currentIndexChanged.connect(lambda _index: self.changed.emit())
        self.search_edit.textChanged.connect(lambda _text: self.changed.emit())

    @property
    def selected_radio_id(self):
        return self.radio_combo.currentData()

    @property
    def selected_group(self):
        value = self.group_combo.currentData()
        return tuple(value) if value is not None else None

    @property
    def group_location_ids(self):
        group = self.selected_group
        return None if group is None else tuple(key for key, groups in self._location_groups.items() if group in groups)

    @property
    def query(self):
        return self.search_edit.text().strip()

    @property
    def sort_mode(self):
        return self.sort_combo.currentData()

    def set_context(self, profiles, locations):
        """Replace snapshots without emitting changes or silently losing selections."""
        radio, group = self.selected_radio_id, self.selected_group
        self._location_groups = {str(_value(loc, 'location_id', '')): _groups(loc) for loc in locations}
        groups = sorted(set().union(*self._location_groups.values()) if self._location_groups else (),
                        key=lambda pair: (pair[1].casefold(), pair[0].casefold()))
        with QSignalBlocker(self.radio_combo), QSignalBlocker(self.group_combo):
            self.radio_combo.clear()
            self.radio_combo.addItem('All radios', None)
            for profile in profiles:
                ident = _value(profile, 'id')
                if ident is not None:
                    self.radio_combo.addItem(str(_value(profile, 'name') or f'Radio {ident}'), ident)
            index = self.radio_combo.findData(radio)
            if index < 0:
                self.radio_combo.addItem(f'Unavailable radio ({radio})', radio)
                index = self.radio_combo.count() - 1
            self.radio_combo.setCurrentIndex(index)
            self.group_combo.clear()
            self.group_combo.addItem('All groups', None)
            for family, name in groups:
                self.group_combo.addItem(f'{name} · {family}', (family, name))
            index = next((i for i in range(self.group_combo.count())
                          if (tuple(self.group_combo.itemData(i)) if self.group_combo.itemData(i) is not None else None) == group), -1)
            if index < 0:
                self.group_combo.addItem(f'{group[1]} · {group[0]} (unavailable)', group)
                index = self.group_combo.count() - 1
            self.group_combo.setCurrentIndex(index)

    def matches(self, display):
        """Match a cached _ArtifactDisplay; radio does not restrict shared rows."""
        rows = _value(display, 'rows', ())
        if self.selected_group is not None and not any(
                self.selected_group in self._location_groups.get(str(_value(row, 'location_id', '')), set())
                for row in rows):
            return False
        query = self.query.casefold()
        primary = _value(display, 'row')
        return not query or any(query in str(value or '').casefold() for value in (
            _value(primary, 'display_name', ''), _value(primary, 'artifact_id', ''), _value(primary, 'source_path', ''),
            *(_value(row, 'location_name', '') for row in rows)))

    def filtered(self, displays):
        """Return matching rows ordered by the selected cached sort key.

        Remaining time uses the earliest available expiry across linked locations;
        rows without an expiry follow expiring rows.
        """
        rows = [display for display in displays if self.matches(display)]
        mode = self.sort_mode
        if mode == 'filename':
            return sorted(rows, key=lambda d: str(_value(_value(d, 'row'), 'display_name', '')).casefold())
        if mode == 'remaining':
            def expiry(display):
                values = [str(_value(row, 'expires_utc', '') or '') for row in _value(display, 'rows', ())]
                values = [value for value in values if value]
                return (not bool(values), min(values) if values else '')
            return sorted(rows, key=expiry)
        return sorted(rows, key=lambda d: str(_value(_value(d, 'row'), 'modified_utc', '') or ''),
                      reverse=mode == 'newest')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        needed = sum(self._layout.itemAt(i).widget().sizeHint().width() for i in range(self._layout.count()))
        needed += max(0, self._layout.count() - 1) * max(0, self._layout.spacing())
        direction = QBoxLayout.LeftToRight if self.width() >= needed else QBoxLayout.TopToBottom
        if self._layout.direction() != direction:
            self._layout.setDirection(direction)
