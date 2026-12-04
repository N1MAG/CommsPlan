"""Cached report-first draft and contextual source reader; no I/O."""
from __future__ import annotations

from copy import deepcopy
import datetime as dt

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTreeWidget, QTreeWidgetItem, QListWidget, QListWidgetItem, QPlainTextEdit,
    QSplitter, QStackedWidget, QSizePolicy)

from freqinout.gui.collapsible_section import CollapsibleSection
from freqinout.gui.theme import active_app_theme, control_icon


class ReportPreviewView(QWidget):
    """Render a worker-built preview without parsing, storage, or source reads."""
    paragraphEdited = Signal(str, str)
    commentEdited = Signal(str, str)
    sourceToggled = Signal(str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._preview = {}; self._sources = {}; self._paragraphs = {}; self._sections = {}
        self._edits = {}; self._comments = {}; self._topic = ''; self._paragraph = ''; self._source = ''
        self._compact = None
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        self._stack = QStackedWidget(); outer.addWidget(self._stack, 1)
        self._wide = QSplitter(Qt.Horizontal); self._stack.addWidget(self._wide)

        self.draft_page = QWidget(); draft = QVBoxLayout(self.draft_page); draft.setContentsMargins(0, 0, 0, 0)
        heading = QLabel('Report draft by topic'); heading.setAccessibleName('Report draft by topic'); draft.addWidget(heading)
        self.topic_tree = QTreeWidget(); self.topic_tree.setHeaderHidden(True)
        self.topic_tree.setAccessibleName('Topics and report wording')
        self.topic_tree.setWordWrap(True); self.topic_tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.topic_tree.currentItemChanged.connect(self._selected_topic); draft.addWidget(self.topic_tree, 2)
        actions = QHBoxLayout(); self.sources_button = QPushButton('Sources used…')
        self.sources_button.setIcon(control_icon('document-open', active_app_theme(), max(12, self.fontMetrics().height())))
        self.sources_button.clicked.connect(self._open_sources); actions.addWidget(self.sources_button)
        self.edit_button = QPushButton('Edit wording'); self.edit_button.clicked.connect(self._edit_wording); actions.addWidget(self.edit_button)
        actions.addStretch(1); draft.addLayout(actions)
        self.wording_label = QLabel('Draft wording'); draft.addWidget(self.wording_label)
        self.wording = QPlainTextEdit(); self.wording.setAccessibleName('Draft wording')
        self.wording.setPlaceholderText('Select a report paragraph.'); self.wording.setReadOnly(True)
        self.wording.textChanged.connect(self._wording_changed); draft.addWidget(self.wording, 1)
        self.wording_label.hide(); self.wording.hide()
        self.references = QLabel(); self.references.setTextFormat(Qt.PlainText); self.references.setWordWrap(True)
        self.references.setAccessibleName('Protected source references'); draft.addWidget(self.references)
        self.comment_section = CollapsibleSection('Add analyst comment')
        self.comment = QPlainTextEdit(); self.comment.setAccessibleName('Operator commentary for selected topic')
        self.comment.setPlaceholderText('Operator commentary for the selected topic')
        self.comment.textChanged.connect(self._comment_changed); self.comment.hide()
        self.comment_section.layout().addWidget(self.comment); self.comment_section.toggled.connect(self.comment.setVisible)
        draft.addWidget(self.comment_section)

        self.reader_page = QWidget(); reader = QVBoxLayout(self.reader_page); reader.setContentsMargins(0, 0, 0, 0)
        self.back_button = QPushButton('Back to report'); self.back_button.clicked.connect(self._return_to_report); reader.addWidget(self.back_button)
        self.reader_title = QLabel('Sources used'); self.reader_title.setTextFormat(Qt.PlainText); self.reader_title.setWordWrap(True); reader.addWidget(self.reader_title)
        self.source_list = QListWidget(); self.source_list.setAccessibleName('Sources used')
        self.source_list.setWordWrap(True); self.source_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.source_list.currentItemChanged.connect(self._selected_source); reader.addWidget(self.source_list, 1)
        self.source_meta = QLabel(); self.source_meta.setTextFormat(Qt.PlainText); self.source_meta.setWordWrap(True)
        self.source_meta.setAccessibleName('Selected source identity'); reader.addWidget(self.source_meta)
        self.source_body = QPlainTextEdit(); self.source_body.setReadOnly(True); self.source_body.setAccessibleName('Readable source')
        reader.addWidget(self.source_body, 2)
        self.original_section = CollapsibleSection('Original retained source')
        self.original = QPlainTextEdit(); self.original.setReadOnly(True); self.original.setAccessibleName('Original retained source')
        self.original.hide(); self.original_section.layout().addWidget(self.original)
        self.original_section.toggled.connect(self._original_visibility); reader.addWidget(self.original_section)
        self.parent_section = CollapsibleSection('Parent bulletin')
        self.parent_source = QPlainTextEdit(); self.parent_source.setReadOnly(True); self.parent_source.setAccessibleName('Parent bulletin source')
        self.parent_source.hide(); self.parent_section.layout().addWidget(self.parent_source)
        self.parent_section.toggled.connect(self._parent_visibility); self.parent_section.hide(); reader.addWidget(self.parent_section)
        self.remove_button = QPushButton('Remove from report'); self.remove_button.clicked.connect(self._toggle_source)
        reader.addWidget(self.remove_button)
        self.draft_page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.reader_page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._set_compact(False)
        self._refresh_actions()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._set_compact(event.size().width() < 1000)

    def _set_compact(self, compact):
        if self._compact == compact: return
        was_reader = self._compact is True and self._stack.currentWidget() is self.reader_page
        self._compact = compact
        if compact:
            self._stack.addWidget(self.draft_page); self._stack.addWidget(self.reader_page)
            self._stack.setCurrentWidget(self.reader_page if was_reader else self.draft_page)
        else:
            self._wide.addWidget(self.draft_page); self._wide.addWidget(self.reader_page)
            self.draft_page.show(); self.reader_page.show()
            self._wide.setStretchFactor(0, 3); self._wide.setStretchFactor(1, 2)
            self._stack.setCurrentWidget(self._wide)
        self.back_button.setVisible(compact)

    def set_preview(self, preview):
        """Replace cached preview, retaining a still-present selection by ID."""
        self._preview = deepcopy(preview or {})
        self._sources = {str(s['item_id']): s for s in self._preview.get('sources', ()) if s.get('item_id')}
        self._sections = {str(s['topic']): s for s in self._preview.get('sections', ())}
        self._paragraphs = {str(p['id']): (str(s['topic']), p) for s in self._preview.get('sections', ()) for p in s.get('paragraphs', ())}
        prior_topic, prior_paragraph, prior_source = self._topic, self._paragraph, self._source
        self.topic_tree.blockSignals(True); self.topic_tree.clear(); chosen = None
        for topic, section in self._sections.items():
            parent = QTreeWidgetItem([topic]); parent.setData(0, Qt.UserRole, ('topic', topic)); self.topic_tree.addTopLevelItem(parent)
            for paragraph in section.get('paragraphs', ()):
                pid = str(paragraph['id']); item = QTreeWidgetItem([self._edits.get(pid, paragraph.get('text', ''))])
                item.setData(0, Qt.UserRole, ('paragraph', pid)); parent.addChild(item)
                if pid == prior_paragraph: chosen = item
            parent.setExpanded(True)
            if chosen is None and topic == prior_topic: chosen = parent
        if self._preview.get('computed_status'):
            parent = QTreeWidgetItem(['Reported station status (calculated)'])
            parent.setData(0, Qt.UserRole, ('status', '')); self.topic_tree.addTopLevelItem(parent)
            for line in self._preview['computed_status']:
                child = QTreeWidgetItem([line]); child.setData(0, Qt.UserRole, ('status', '')); parent.addChild(child)
            parent.setExpanded(True)
        if self._preview.get('inventory_ids') or any(s.get('removed') or s.get('report_blockers') for s in self._sources.values()):
            item = QTreeWidgetItem(['Source detail — no narrative assertion'])
            item.setData(0, Qt.UserRole, ('inventory', '')); self.topic_tree.addTopLevelItem(item)
        if chosen is None and self.topic_tree.topLevelItemCount(): chosen = self.topic_tree.topLevelItem(0)
        if chosen: self.topic_tree.setCurrentItem(chosen)
        self.topic_tree.blockSignals(False)
        self._source = prior_source
        self._selected_topic(chosen, None)

    def update_edits(self, edits, comments=None):
        """Apply caller-owned edits/comments without emitting user-edit signals."""
        self._edits = dict(edits or {})
        if comments is not None: self._comments = dict(comments)
        for index in range(self.topic_tree.topLevelItemCount()):
            parent = self.topic_tree.topLevelItem(index)
            for row in range(parent.childCount()):
                child = parent.child(row); _, pid = child.data(0, Qt.UserRole)
                if pid in self._paragraphs: child.setText(0, self._edits.get(pid, self._paragraphs[pid][1].get('text', '')))
        self._set_editors()

    def _selected_topic(self, item, _previous):
        kind, key = item.data(0, Qt.UserRole) if item else ('', '')
        self._paragraph = key if kind == 'paragraph' else ''
        self._topic = self._paragraphs[key][0] if kind == 'paragraph' and key in self._paragraphs else key if kind == 'topic' else ''
        self._inventory = kind == 'inventory'
        self._status_selected = kind == 'status'
        self.wording.setReadOnly(True); self._set_editors(); self._populate_sources(); self._refresh_actions()
        self.wording_label.hide(); self.wording.hide(); self.topic_tree.show(); self.edit_button.setText('Edit wording')

    def _set_editors(self):
        paragraph = self._paragraphs.get(self._paragraph, ('', {}))[1]
        if self._paragraph:
            wording = str(self._edits.get(self._paragraph, paragraph.get('text', '')))
            ids = paragraph.get('source_ids', ())
            references = f"Finding {paragraph.get('finding_id', '')} · {len(ids)} source(s)"
        elif self._topic:
            section = self._sections.get(self._topic, {})
            wording = '\n\n'.join(str(self._edits.get(str(p['id']), p.get('text', ''))) for p in section.get('paragraphs', ()))
            references = f"{len(section.get('source_ids', ()))} source(s) in this topic"
        else:
            wording = ''; references = 'Select a paragraph to see its sources.'
        self.wording.blockSignals(True); self.wording.setPlainText(wording); self.wording.blockSignals(False)
        self.references.setText(references)
        self.comment.blockSignals(True); self.comment.setPlainText(str(self._comments.get(self._topic, ''))); self.comment.blockSignals(False)

    def _populate_sources(self):
        if getattr(self, '_status_selected', False):
            ids = list(self._preview.get('status_source_ids', ()))
            self.reader_title.setText('Sources used for calculated station status')
        elif getattr(self, '_inventory', False):
            ids = list(self._preview.get('inventory_ids', ()))
            ids.extend(k for k, source in self._sources.items() if source.get('report_blockers') and k not in ids)
            self.reader_title.setText('Source detail — these sources have no generated narrative assertion.')
        elif self._paragraph:
            ids = list(self._paragraphs[self._paragraph][1].get('source_ids', ()))
            self.reader_title.setText('Sources used for selected paragraph')
        else:
            ids = list(self._sections.get(self._topic, {}).get('source_ids', ()))
            self.reader_title.setText('Sources used for ' + self._topic if self._topic else 'Sources used')
        # Removed sources are available across topic views, even after the
        # rebuilt narrative no longer references them.
        ids.extend(k for k, s in self._sources.items() if s.get('removed') and k not in ids)
        self.source_list.blockSignals(True); self.source_list.clear(); selected = None
        for sid in ids:
            source = self._sources.get(str(sid))
            if not source: continue
            label = ' · '.join(str(source.get(k) or '') for k in ('source_label', 'from_call', 'summary') if source.get(k)) or 'Source'
            if source.get('removed'): label = 'Removed from report · ' + label
            elif source.get('report_blockers'): label = 'Unavailable / ineligible · ' + label
            row = QListWidgetItem(label); row.setData(Qt.UserRole, str(sid)); self.source_list.addItem(row)
            if str(sid) == self._source: selected = row
        if selected is None and self.source_list.count(): selected = self.source_list.item(0)
        if selected: self.source_list.setCurrentItem(selected)
        self.source_list.blockSignals(False); self._selected_source(selected, None)

    def _selected_source(self, item, _previous):
        self._source = str(item.data(Qt.UserRole)) if item else ''
        source = self._sources.get(self._source, {})
        labels = [label + ': ' + str(source.get(key)) for key, label in
                  (('source_label', 'Source'), ('kind_label', 'Kind'), ('from_call', 'From')) if source.get(key)]
        for key, label in (('received_ts', 'Received'), ('event_ts', 'Event')):
            try:
                stamp = float(source.get(key) or 0)
                if stamp > 0:
                    labels.append(label + ': ' + dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'))
            except (ValueError, TypeError, OverflowError, OSError):
                pass
        states = source.get('reported_states') or ()
        if isinstance(states, str): states = (states,)
        if states: labels.append('Reported area: ' + ', '.join(str(value) for value in states if value))
        if source.get('signature_state') and source['signature_state'] != 'Not reported':
            labels.append('Signature: ' + str(source['signature_state']))
        labels.extend(str(value) for value in source.get('limitations', ()) if value)
        self.source_meta.setText(' · '.join(labels))
        self.source_body.setPlainText(str(source.get('body') or source.get('load_error') or ''))
        self.original.setPlainText(str(source.get('original') or ''))
        self.original_section.setChecked(False)
        self.parent_section.setChecked(False)
        self.parent_source.setPlainText(str(source.get('parent_text') or ''))
        self.parent_section.setVisible(bool(source.get('parent_text')))
        self._refresh_actions()

    def _refresh_actions(self):
        self.sources_button.setEnabled(bool(self.source_list.count()))
        self.edit_button.setEnabled(bool(self._paragraph)); self.comment.setEnabled(bool(self._topic))
        source = self._sources.get(self._source, {})
        self.remove_button.setEnabled(bool(source) and not source.get('report_blockers') and not source.get('load_error'))
        removed = bool(source.get('removed'))
        self.remove_button.setText('Restore to report' if removed else 'Remove from report')
        self.remove_button.setAccessibleName(self.remove_button.text())
        self.remove_button.setIcon(control_icon('resume' if removed else 'list-x', active_app_theme(), max(12, self.fontMetrics().height())))

    def _open_sources(self):
        if self._compact and self.source_list.count(): self._stack.setCurrentWidget(self.reader_page)
        self.source_list.setFocus()

    def _original_visibility(self, expanded):
        if expanded: self.parent_section.setChecked(False)
        self.original.setVisible(expanded)
        self.source_body.setVisible(not expanded and not self.parent_section.isChecked())

    def _parent_visibility(self, expanded):
        if expanded: self.original_section.setChecked(False)
        self.parent_source.setVisible(expanded)
        self.source_body.setVisible(not expanded and not self.original_section.isChecked())

    def _return_to_report(self):
        if self._compact: self._stack.setCurrentWidget(self.draft_page)
        self.topic_tree.setFocus()

    def _edit_wording(self):
        if self._paragraph:
            editing = self.wording.isHidden()
            self.wording_label.setVisible(editing); self.wording.setVisible(editing)
            self.topic_tree.setVisible(not editing)
            self.edit_button.setText('Done editing' if editing else 'Edit wording')
            self.wording.setReadOnly(not editing)
            if editing: self.wording.setFocus()

    def _wording_changed(self):
        if self._paragraph and not self.wording.isReadOnly():
            text = self.wording.toPlainText()
            previous = self._edits.get(self._paragraph, self._paragraphs[self._paragraph][1].get('text', ''))
            if text == previous: return
            self._edits[self._paragraph] = text
            item = self.topic_tree.currentItem()
            if item and item.data(0, Qt.UserRole) == ('paragraph', self._paragraph): item.setText(0, text)
            self.paragraphEdited.emit(self._paragraph, text)

    def _comment_changed(self):
        if self._topic:
            text = self.comment.toPlainText(); self._comments[self._topic] = text
            self.commentEdited.emit(self._topic, text)

    def _toggle_source(self):
        if self._source in self._sources:
            self.sourceToggled.emit(self._source, bool(self._sources[self._source].get('removed')))

    def apply_theme(self, theme=None):
        theme = theme or active_app_theme()
        size = max(12, self.fontMetrics().height())
        self.sources_button.setIcon(control_icon('document-open', theme, size))
        source = self._sources.get(self._source, {})
        self.remove_button.setIcon(control_icon('resume' if source.get('removed') else 'list-x', theme, size))
