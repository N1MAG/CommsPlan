"""Explicit incident review for a frozen collection of selected source items."""
from copy import deepcopy

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.theme import active_app_theme, button_height_for_font, button_style, control_height_for_font
from freqinout.gui.worker_completions import cancel_gui_completions, retain_widget_until_destroyed, submit_gui_work


class _Bridge(QObject):
    done = Signal(str, int, object, object)


def _read_incidents(path):
    from freqinout.core.intelligence_incident_store import read_incident_review
    return read_incident_review(path)


def _review(path, collection, **kwargs):
    from freqinout.core.intelligence_collection import review_collection_incident
    return review_collection_incident(path, collection, **kwargs)


class CollectionIncidentDialog(QDialog):
    """Review exactly the selected retained sources before creating/linking."""
    saved = Signal(object)

    def __init__(self, db_path, collection, action='create', parent=None, *, actor=''):
        super().__init__(parent)
        if action not in ('create', 'link'):
            raise ValueError('Choose create or link')
        if not isinstance(collection, dict):
            raise ValueError('Expected selected source collection')
        sources = collection.get('sources')
        keys = collection.get('expected_keys')
        if not isinstance(sources, (tuple, list)) or not 1 <= len(sources) <= 200 or not isinstance(keys, dict):
            raise ValueError('Select 1–200 current source items')
        if any(not isinstance(row, dict) or not isinstance(row.get('text'), str) or
               not isinstance(row.get('item_id'), str) or not row['item_id'] or
               not isinstance(row.get('key'), str) or not row['key'] for row in sources):
            raise ValueError('Selected source data is incomplete')
        ids = [row['item_id'] for row in sources]
        if len(set(ids)) != len(ids) or set(ids) != set(keys) or any(keys[row['item_id']] != row['key'] for row in sources):
            raise ValueError('Selected source identities do not match their reviewed revisions')
        if sum(len(row['text'].encode('utf-8')) for row in sources) > 4 * 1024 * 1024:
            raise ValueError('Selected source text exceeds 4 MiB; choose a smaller collection')
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        retain_widget_until_destroyed(self)
        self.db_path = str(db_path)
        self.collection = deepcopy(collection)
        self.action = action
        self._closed = False
        self._busy = False
        self._generation = {'list': 0, 'save': 0}
        self._reader = DaemonSerialExecutor(thread_name_prefix='collection-incident-read')
        self._writer = DaemonSerialExecutor(thread_name_prefix='collection-incident-write')
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._done, Qt.QueuedConnection)
        self.setWindowTitle('Create incident from selected sources' if action == 'create' else 'Link selected sources to incident')
        self.resize(900, 650)
        outer = QVBoxLayout(self)
        self.status = QLabel(f'Review {len(sources)} selected source items. No incident changes until you save.')
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        outer.addWidget(QLabel('Selected source evidence — exact collection'))
        self.sources = QPlainTextEdit()
        self.sources.setReadOnly(True)
        self.sources.setPlainText('\n\n'.join(f"Source {i} — {row.get('context', 'unknown')}\n{row['text']}" for i, row in enumerate(sources, 1)))
        outer.addWidget(self.sources, 1)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        self.incident = QComboBox()
        if action == 'link':
            self.incident.addItem('Loading incidents…', None)
            form.addRow('Incident', self.incident)
        self.name = QLineEdit()
        self.hazard = QLineEdit()
        self.place = QLineEdit()
        if action == 'create':
            form.addRow('Incident name', self.name)
            form.addRow('Hazard', self.hazard)
            form.addRow('Reported place', self.place)
        self.scope = QLineEdit()
        self.actor = QLineEdit(str(actor))
        self.reason = QLineEdit()
        form.addRow('Affected assertion/place for these sources', self.scope)
        form.addRow('Reviewer', self.actor)
        form.addRow('Review reason', self.reason)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form_widget)
        outer.addWidget(scroll, 1)
        self.acknowledge = QCheckBox('I reviewed these sources and their scope')
        outer.addWidget(self.acknowledge)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.save = QPushButton('Create incident' if action == 'create' else 'Link sources')
        self.save.setStyleSheet(button_style('primary', active_app_theme()))
        self.save.setMinimumHeight(button_height_for_font(self.save))
        self.save.clicked.connect(self._save)
        buttons.addWidget(self.save)
        self.close_button = QPushButton('Close')
        self.close_button.clicked.connect(self.close)
        buttons.addWidget(self.close_button)
        outer.addLayout(buttons)
        self.incident.setMinimumHeight(control_height_for_font(self.incident))
        for field in (self.name, self.hazard, self.place, self.scope, self.actor, self.reason):
            field.textChanged.connect(self._update_save)
        self.incident.currentIndexChanged.connect(self._update_save)
        self.acknowledge.toggled.connect(self._update_save)
        self._update_save()
        if action == 'link':
            self._submit('list', _read_incidents, self.db_path)

    def _submit(self, kind, function, *args, **kwargs):
        self._generation[kind] += 1
        executor = self._writer if kind == 'save' else self._reader
        submit_gui_work(self, executor, function, args, kwargs, kind, self._generation[kind])

    def _publish_completion(self, *values):
        self._bridge.done.emit(*values)

    def _update_save(self, *_):
        valid = bool(self.scope.text().strip() and self.actor.text().strip() and self.reason.text().strip() and self.acknowledge.isChecked())
        if self.action == 'create':
            valid = valid and bool(self.name.text().strip() and self.hazard.text().strip() and self.place.text().strip())
        else:
            valid = valid and bool(self.incident.currentData())
        self.save.setEnabled(bool(valid and not self._busy and not self._closed))

    def _save(self):
        self._update_save()
        if not self.save.isEnabled():
            return
        incident = self.incident.currentData() if self.action == 'link' else None
        kwargs = {'action': self.action, 'incident_id': incident[0] if incident else '',
                  'expected_revision': incident[1] if incident else 0,
                  'label': self.name.text().strip(), 'hazard': self.hazard.text().strip(),
                  'place': self.place.text().strip(), 'scope': self.scope.text().strip(),
                  'actor': self.actor.text().strip(), 'reason': self.reason.text().strip()}
        self._busy = True
        for widget in (self.incident, self.name, self.hazard, self.place, self.scope, self.actor, self.reason, self.acknowledge):
            widget.setEnabled(False)
        self._update_save()
        self.status.setText('Saving reviewed incident action…')
        self._submit('save', _review, self.db_path, deepcopy(self.collection), **kwargs)

    def _done(self, kind, generation, value, error):
        if self._closed or generation != self._generation.get(kind):
            return
        if kind == 'list':
            self.incident.clear()
            self.incident.addItem('Select an incident', None)
            if error:
                self.status.setText(f'Unable to load incidents: {error}')
            else:
                for row in value.get('rows', ()):
                    incident_id = row.get('incident_id')
                    revision = row.get('revision')
                    if incident_id and isinstance(revision, int) and revision > 0:
                        self.incident.addItem(f"{row.get('label', 'Incident')} — {row.get('partition', 'unknown')}", (incident_id, revision))
                self.status.setText('Select an incident and review the selected source scope.')
            self._update_save()
        elif kind == 'save':
            self._busy = False
            if error:
                for widget in (self.incident, self.name, self.hazard, self.place, self.scope, self.actor, self.reason, self.acknowledge):
                    widget.setEnabled(True)
                self.status.setText(f'Unable to save incident action: {error}')
                self._update_save()
            else:
                self.status.setText('Incident review saved.')
                self.saved.emit(value)
                self._shutdown()
                self.accept()

    def _shutdown(self):
        self._closed = True
        cancel_gui_completions(self)
        self._reader.shutdown(wait=False, cancel_futures=True)
        self._writer.shutdown(wait=False, cancel_futures=True)

    def closeEvent(self, event):
        self._shutdown()
        super().closeEvent(event)
