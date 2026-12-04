"""Cache-only presentation of the operator's outgoing report and its sources."""
from __future__ import annotations

import datetime as dt
import re

from PySide6.QtCore import Qt, QSignalBlocker, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QHBoxLayout,
    QLabel, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from freqinout.gui.collapsible_section import CollapsibleSection
from freqinout.gui.current_page_stack import CurrentPageTabs
from freqinout.gui.intelligence_report_criteria import ReportCriteriaWidget
from freqinout.gui.responsive_geometry import WrappingControlLayout
from freqinout.gui.theme import active_app_theme, button_style, control_icon

_SOURCE_PAGE_SIZE = 200


class _ScopeLabel(QLabel):
    """Prefer a single line when space permits, but wrap in a narrow panel."""
    def sizeHint(self):
        hint = super().sizeHint()
        hint.setWidth(self.fontMetrics().horizontalAdvance(self.text()) + self.contentsMargins().left() + self.contentsMargins().right())
        return hint


class _ReportHeaderLayout(WrappingControlLayout):
    """Give the last scope label the unused space in its wrapping row."""
    def setGeometry(self, rect):  # noqa: N802 - Qt override
        super().setGeometry(rect)
        label = getattr(self, 'scope_label', None)
        if label is not None and not label.isHidden():
            bounds = label.geometry()
            bounds.setRight(rect.right())
            label.setGeometry(bounds)


class OperatorReportView(QWidget):
    """Display a host-owned snapshot and emit operator intent; never perform I/O."""
    reportTextEdited = Signal(str)
    groupInclusionRequested = Signal(str, bool)
    receiptInclusionRequested = Signal(str, bool)
    undoRequested = Signal()
    startNewRequested = Signal()
    retryRequested = Signal()
    revertRequested = Signal()
    composeRequested = Signal()
    saveRequested = Signal()
    filtersCommitted = Signal()

    def __init__(self, parent=None, *, criteria=None, header_controls=()):
        super().__init__(parent)
        self.criteria = criteria if criteria is not None else ReportCriteriaWidget(operator_builder=True)
        self._snapshot = {}; self._groups = []; self._compact = None; self._reader_identity = None
        self._source_page = 0
        self._show_report_when_ready = False
        self._finding = None; self._finding_sources = None; self._all_sources_override = False
        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        toolbar_widget = QWidget(); toolbar = _ReportHeaderLayout(toolbar_widget, alignment=Qt.AlignLeft, constrain_width=True)
        for control in header_controls:
            toolbar.addWidget(control)
        self.scope_label = _ScopeLabel(); self.scope_label.setWordWrap(True)
        self.scope_label.setTextFormat(Qt.PlainText)
        self.undo_button = QPushButton('Undo'); self.undo_button.clicked.connect(self.undoRequested)
        toolbar.addWidget(self.undo_button)
        self.new_report_button = QPushButton('Start new…'); self.new_report_button.clicked.connect(self.startNewRequested)
        self.new_report_button.setAccessibleName('Start a new report')
        toolbar.addWidget(self.new_report_button)
        self.filters_button = QPushButton('Filters'); self.filters_button.clicked.connect(self.show_filters)
        toolbar.addWidget(self.filters_button)
        self.sources_button = QPushButton('Review sources'); self.sources_button.clicked.connect(self.show_sources)
        toolbar.addWidget(self.sources_button); toolbar.addWidget(self.scope_label)
        toolbar.scope_label = self.scope_label; outer.addWidget(toolbar_widget)
        self.rebuilding_progress = QProgressBar(); self.rebuilding_progress.setRange(0, 0)
        self.rebuilding_progress.setTextVisible(False); self.rebuilding_progress.setAccessibleName('Rebuilding report')
        self.rebuilding_progress.hide(); outer.addWidget(self.rebuilding_progress)

        self.layout_stack = QStackedWidget(); outer.addWidget(self.layout_stack, 1)
        self.layout_stack.currentChanged.connect(self._update_navigation_buttons)
        self.splitter = QSplitter(Qt.Horizontal); self.layout_stack.addWidget(self.splitter)
        self.report_page = QWidget(); report = QVBoxLayout(self.report_page)
        report.setContentsMargins(0, 0, 0, 0)
        self.report_title = QLabel('Outgoing report'); self.report_title.setTextFormat(Qt.PlainText)
        report.addWidget(self.report_title)
        self.report_editor = QPlainTextEdit(); self.report_editor.setAccessibleName('Editable outgoing report')
        self.report_editor.setPlaceholderText('Choose a time frame and build a report.')
        self.report_editor.setToolTip('Edit wording; retain [F...] references. Add commentary under OPERATOR NOTES.')
        self.report_editor.textChanged.connect(lambda: self.reportTextEdited.emit(self.report_editor.toPlainText()))
        self.report_editor.cursorPositionChanged.connect(self._editor_cursor_changed)
        report.addWidget(self.report_editor, 1)
        guidance = QLabel('Edit wording; retain [F...] references. Add commentary under OPERATOR NOTES.')
        guidance.setWordWrap(True); report.addWidget(guidance)
        self.comment_button = QPushButton('Add optional operator note'); self.comment_button.clicked.connect(self._add_comment)
        report.addWidget(self.comment_button, 0, Qt.AlignLeft)
        self.panel_page = QWidget(); panel = QVBoxLayout(self.panel_page); panel.setContentsMargins(0, 0, 0, 0)
        panel_header = QHBoxLayout(); panel_header.addStretch(1)
        self.back_button = QPushButton('Return to report'); self.back_button.clicked.connect(self._return_to_report)
        panel_header.addWidget(self.back_button); panel.addLayout(panel_header)
        self.panel_stack = CurrentPageTabs(); self.panel_stack.setAccessibleName('Report filters and sources'); panel.addWidget(self.panel_stack, 1)
        self.filter_page = QWidget(); filters = QVBoxLayout(self.filter_page); filters.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(self.criteria); filters.addWidget(scroll, 1)
        filter_actions_widget = QWidget()
        filter_actions = WrappingControlLayout(filter_actions_widget, constrain_width=True)
        self.clear_button = QPushButton('Clear filters'); self.clear_button.clicked.connect(self.criteria.clear)
        filter_actions.addWidget(self.clear_button)
        self.apply_button = QPushButton('Build report'); self.apply_button.clicked.connect(self._build_requested)
        filter_actions.addWidget(self.apply_button); filters.addWidget(filter_actions_widget); self.panel_stack.addTab(self.filter_page, 'Filters')
        self.source_page = QWidget(); source_layout = QVBoxLayout(self.source_page); source_layout.setContentsMargins(0, 0, 0, 0)
        self.source_stack = QStackedWidget(); source_layout.addWidget(self.source_stack, 1)
        self.source_list_page = QWidget(); source_list_layout = QVBoxLayout(self.source_list_page)
        source_list_layout.setContentsMargins(0, 0, 0, 0); self.source_stack.addWidget(self.source_list_page)
        self.source_scope_label = QLabel('All sources'); self.source_scope_label.setWordWrap(True)
        self.source_scope_label.setTextFormat(Qt.PlainText); source_list_layout.addWidget(self.source_scope_label)
        self.all_sources_button = QPushButton('All sources'); self.all_sources_button.clicked.connect(self._show_all_sources)
        self.all_sources_button.hide()
        source_list_layout.addWidget(self.all_sources_button)
        pager_widget = QWidget(); pager = WrappingControlLayout(pager_widget, alignment=Qt.AlignLeft, constrain_width=True)
        self.source_previous_button = QPushButton('Previous'); self.source_previous_button.clicked.connect(lambda: self._change_source_page(-1))
        self.source_page_label = QLabel(); self.source_page_label.setWordWrap(True)
        self.source_next_button = QPushButton('Next'); self.source_next_button.clicked.connect(lambda: self._change_source_page(1))
        for control in (self.source_previous_button, self.source_page_label, self.source_next_button): pager.addWidget(control)
        source_list_layout.addWidget(pager_widget)
        self.source_list = QTreeWidget(); self.source_list.setHeaderHidden(True); self.source_list.setWordWrap(True)
        self.source_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.source_list.setAccessibleName('Included report sources and received copies')
        self.source_list.currentItemChanged.connect(self._selected_source); source_list_layout.addWidget(self.source_list, 1)
        self.read_button = QPushButton('Read selected source'); self.read_button.clicked.connect(self._read_source)
        self.read_button.setEnabled(False)
        self.source_list.itemDoubleClicked.connect(lambda *_: self._read_source())
        source_list_layout.addWidget(self.read_button)
        self.exclude_button = QPushButton('Exclude from report'); self.exclude_button.clicked.connect(self._toggle_selected)
        self.exclude_button.setEnabled(False)
        source_list_layout.addWidget(self.exclude_button)
        self.excluded_section = CollapsibleSection('Excluded (0)')
        self.excluded_list = QTreeWidget(); self.excluded_list.setHeaderHidden(True); self.excluded_list.setWordWrap(True)
        self.excluded_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.excluded_list.setAccessibleName('Excluded report sources and copies')
        self.excluded_list.currentItemChanged.connect(self._selected_source)
        self.excluded_list.hide(); self.excluded_section.layout().addWidget(self.excluded_list)
        self.restore_button = QPushButton('Restore to report'); self.restore_button.clicked.connect(self._restore_selected)
        self.restore_button.hide(); self.excluded_section.layout().addWidget(self.restore_button)
        self.excluded_section.toggled.connect(self.excluded_list.setVisible)
        self.excluded_section.toggled.connect(self.restore_button.setVisible)
        source_list_layout.addWidget(self.excluded_section)
        self.source_reader_page = QWidget(); reader = QVBoxLayout(self.source_reader_page)
        reader.setContentsMargins(0, 0, 0, 0); self.source_stack.addWidget(self.source_reader_page)
        self.return_sources_button = QPushButton('Return to sources')
        self.return_sources_button.clicked.connect(lambda: self.source_stack.setCurrentWidget(self.source_list_page))
        reader.addWidget(self.return_sources_button)
        self.source_meta = QLabel(); self.source_meta.setTextFormat(Qt.PlainText); self.source_meta.setWordWrap(True)
        self.source_meta.setAccessibleName('Selected source identity'); reader.addWidget(self.source_meta)
        self.source_body = QPlainTextEdit(); self.source_body.setReadOnly(True)
        self.source_body.setAccessibleName('Readable source'); reader.addWidget(self.source_body, 1)
        self.raw_section = CollapsibleSection('Original retained source')
        self.raw_source = QPlainTextEdit(); self.raw_source.setReadOnly(True)
        self.raw_source.setAccessibleName('Original retained source'); self.raw_source.hide()
        self.raw_section.layout().addWidget(self.raw_source); self.raw_section.toggled.connect(self._show_raw)
        reader.addWidget(self.raw_section, 1)
        self.reader_action_button = QPushButton('Exclude from report')
        self.reader_action_button.clicked.connect(self._reader_action); reader.addWidget(self.reader_action_button)
        self.panel_stack.addTab(self.source_page, 'Sources')
        self.report_page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.panel_page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.report_page.setMinimumWidth(0); self.panel_page.setMinimumWidth(0)
        self.splitter.addWidget(self.report_page); self.splitter.addWidget(self.panel_page)
        self.splitter.setStretchFactor(0, 3); self.splitter.setStretchFactor(1, 1)
        footer_widget = QWidget(); footer = WrappingControlLayout(footer_widget, constrain_width=True)
        self.duration_label = QLabel(); self.duration_label.setWordWrap(True)
        footer.addWidget(self.duration_label); self.status_label = QLabel(); self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText); footer.addWidget(self.status_label)
        self.retry_button = QPushButton('Retry'); self.retry_button.clicked.connect(self.retryRequested); footer.addWidget(self.retry_button)
        self.revert_button = QPushButton('Revert'); self.revert_button.clicked.connect(self.revertRequested); footer.addWidget(self.revert_button)
        self.compose_button = QPushButton('Review in Compose'); self.compose_button.clicked.connect(self.composeRequested)
        self.save_button = QPushButton('Save draft'); self.save_button.clicked.connect(self.saveRequested)
        footer.addWidget(self.save_button)
        footer.addWidget(self.compose_button); outer.addWidget(footer_widget)
        self.apply_theme(); self._set_compact(True)
        self.set_presentation({})

    def set_presentation(self, snapshot):
        """Replace presentation atomically without emitting user-edit signals."""
        prior_groups = self._groups; prior_sections = self._snapshot.get('sections')
        self._snapshot = dict(snapshot or {}); self._groups = list(self._snapshot.get('groups') or ())
        text = str(self._snapshot.get('text') or '')
        if self.report_editor.toPlainText() != text:
            cursor = self.report_editor.textCursor(); position = cursor.position(); anchor = cursor.anchor()
            with QSignalBlocker(self.report_editor): self.report_editor.setPlainText(text)
            cursor = self.report_editor.textCursor(); limit = self.report_editor.document().characterCount() - 1
            cursor.setPosition(min(anchor, limit)); cursor.setPosition(min(position, limit), QTextCursor.KeepAnchor)
            self.report_editor.setTextCursor(cursor)
        self.report_title.setText(str(self._snapshot.get('report_label') or 'Outgoing report'))
        self.new_report_button.setEnabled(bool(self._snapshot.get('new_report_enabled')))
        self.new_report_button.setToolTip(str(self._snapshot.get('new_report_reason') or 'Start a new working report.'))
        self.scope_label.setText(str(self._snapshot.get('scope_summary') or 'Choose filters, then build a report.'))
        self.duration_label.setText(str(self._snapshot.get('duration') or ''))
        self.status_label.setText(str(self._snapshot.get('status') or ''))
        self.undo_button.setEnabled(bool(self._snapshot.get('can_undo')))
        state = self._snapshot.get('state', 'empty')
        self.report_editor.setReadOnly(state == 'empty' and not text)
        self.comment_button.setEnabled(not self.report_editor.isReadOnly())
        if state == 'ready' and self._show_report_when_ready:
            self._show_report_when_ready = False
            if self._compact: self._return_to_report()
        elif state == 'error': self._show_report_when_ready = False
        self.retry_button.setVisible(state == 'error'); self.revert_button.setVisible(state == 'error')
        self.compose_button.setEnabled(bool(self._snapshot.get('compose_enabled')))
        self.save_button.setEnabled(bool(self._snapshot.get('save_enabled')))
        self.compose_button.setToolTip(str(self._snapshot.get('compose_reason') or ''))
        self.apply_button.setText('Build report' if state == 'empty' else 'Refresh report')
        self.rebuilding_progress.setVisible(state == 'loading' or bool(self._snapshot.get('rebuilding')))
        self.apply_button.setEnabled(bool(self._snapshot.get('build_enabled',True)))
        self.apply_button.setToolTip(self.criteria.validation_error())
        theme=active_app_theme()
        self.apply_button.setStyleSheet(button_style('primary' if not text or self._snapshot.get('pending_changes') else 'secondary',theme))
        if self._groups != prior_groups or self._snapshot.get('sections') != prior_sections:
            self._sync_finding(force=True)
            self._populate_sources()

    def reset_report_navigation(self):
        """Clear transient reader/history context without touching saved data."""
        self._show_report_when_ready=False;self._source_page=0;self._reader_identity=None
        self._finding=None;self._finding_sources=None;self._all_sources_override=False
        self.source_stack.setCurrentWidget(self.source_list_page)
        self.raw_section.setChecked(False);self.excluded_section.setChecked(False)
        self.source_body.clear();self.raw_source.clear();self.source_meta.clear()
        self.source_list.clear();self.excluded_list.clear()

    def _populate_sources(self):
        selected = self._reader_identity
        scrolls = {}; expanded = {}
        for tree in (self.source_list, self.excluded_list):
            scrolls[tree] = tree.verticalScrollBar().value()
            expanded[tree] = {tree.topLevelItem(i).data(0, Qt.UserRole): tree.topLevelItem(i).isExpanded()
                for i in range(tree.topLevelItemCount()) if tree.topLevelItem(i).data(0, Qt.UserRole)}
        blockers = [QSignalBlocker(self.source_list), QSignalBlocker(self.excluded_list)]
        self.source_list.clear(); self.excluded_list.clear(); chosen = None; excluded_count = 0
        self.source_scope_label.setText(f'Sources for {self._finding[0]} [{self._finding[1]}]' if self._finding and self._finding_sources is not None else 'All sources')
        self.all_sources_button.setVisible(self._finding_sources is not None)
        grouped = []; flat = []
        for group in self._groups:
            gid = str(group.get('id', '')); sources = list(group.get('sources') or [])
            ids = {str(i) for i in group.get('item_ids', ())} | {str(s.get('item_id', '')) for s in sources}
            if self._finding_sources is not None and not ids.intersection(self._finding_sources): continue
            included_ids = set(str(i) for i in group.get('included_ids', ()))
            if 'included_ids' not in group:
                included_ids = {str(s.get('item_id', '')) for s in sources if s.get('included', True)}
            active = [s for s in sources if str(s.get('item_id', '')) in included_ids and not s.get('report_blockers')]
            removed = [s for s in sources if str(s.get('item_id', '')) not in included_ids and not s.get('report_blockers')]
            unavailable = [s for s in sources if s.get('report_blockers')]
            title = str(group.get('title') or group.get('summary') or 'Report source')
            grouped.append((gid, title, active, removed, unavailable))
            flat.extend((len(grouped) - 1, kind, source) for kind, entries in
                        (('active', active), ('removed', removed), ('unavailable', unavailable)) for source in entries)
            excluded_count += (1 if not active and removed else len(removed))
        total = len(flat)
        self._source_page = min(self._source_page, max(0, (total - 1) // _SOURCE_PAGE_SIZE))
        start = self._source_page * _SOURCE_PAGE_SIZE
        page_groups = {}
        for group_index, kind, source in flat[start:start + _SOURCE_PAGE_SIZE]:
            page_groups.setdefault(group_index, {'active': [], 'removed': [], 'unavailable': []})[kind].append(source)
        self.source_page_label.setText(f'{start + 1 if total else 0}–{min(start + _SOURCE_PAGE_SIZE, total)} of {total} received sources')
        self.source_previous_button.setEnabled(self._source_page > 0)
        self.source_next_button.setEnabled(start + _SOURCE_PAGE_SIZE < total)
        for index, (gid, title, active, removed, unavailable) in enumerate(grouped):
            page = page_groups.get(index, {})
            page_active = page.get('active', []); page_removed = page.get('removed', []); page_unavailable = page.get('unavailable', [])
            if page_active:
                root = QTreeWidgetItem([f'{title} · {len(active)} received {"copy" if len(active) == 1 else "copies"}'])
                root.setData(0, Qt.UserRole, ('group', gid)); self.source_list.addTopLevelItem(root)
                for source in page_active: self._add_receipt(root, source)
                root.setExpanded(expanded[self.source_list].get(('group', gid), True))
            if not active and page_removed:
                root = QTreeWidgetItem([title]); root.setData(0, Qt.UserRole, ('group', gid))
                self.excluded_list.addTopLevelItem(root)
                for source in page_removed: self._add_receipt(root, source)
                root.setExpanded(expanded[self.excluded_list].get(('group', gid), False))
            elif page_removed:
                root = QTreeWidgetItem([title]); root.setFlags(root.flags() & ~Qt.ItemIsSelectable)
                self.excluded_list.addTopLevelItem(root)
                for source in page_removed: self._add_receipt(root, source)
                root.setExpanded(True)
            for source in page_unavailable:
                root = QTreeWidgetItem([title + ' · Unavailable / ineligible'])
                root.setFlags(root.flags() & ~Qt.ItemIsSelectable)
                self.excluded_list.addTopLevelItem(root); self._add_receipt(root, source, unavailable=True)
                root.setExpanded(True)
        self.excluded_section._base_title = f'Excluded ({excluded_count})'
        self.excluded_section._header.setText(self.excluded_section._base_title)
        self.excluded_section._header.setAccessibleName(self.excluded_section._base_title)
        for tree in (self.source_list, self.excluded_list):
            for row in range(tree.topLevelItemCount()):
                root = tree.topLevelItem(row)
                for item in [root] + [root.child(i) for i in range(root.childCount())]:
                    if item.data(0, Qt.UserRole) == selected: chosen = (tree, item)
            tree.verticalScrollBar().setValue(scrolls[tree])
        del blockers
        if chosen: chosen[0].setCurrentItem(chosen[1]); self._selected_source(chosen[1], None)
        elif self.source_list.topLevelItemCount(): self.source_list.setCurrentItem(self.source_list.topLevelItem(0))
        else: self._selected_source(None, None)

    def _change_source_page(self, direction):
        self._source_page = max(0, self._source_page + direction)
        self._reader_identity = None
        self._populate_sources()

    def _editor_cursor_changed(self):
        self._all_sources_override = False
        if self._sync_finding():
            self._source_page = 0
            self._populate_sources()

    def _sync_finding(self, *, force=False):
        match = re.search(r'\[(F\d+)\]\s*$', self.report_editor.textCursor().block().text())
        finding_id = match.group(1) if match else ''
        finding = None; source_ids = None
        if finding_id and not self._all_sources_override:
            for section in self._snapshot.get('sections') or ():
                for paragraph in section.get('paragraphs') or ():
                    if str(paragraph.get('finding_id', '')) == finding_id:
                        finding = (str(section.get('topic') or 'report'), finding_id)
                        source_ids = {str(i) for i in paragraph.get('source_ids') or ()}
                        break
                if finding: break
        changed = (finding, source_ids) != (self._finding, self._finding_sources)
        self._finding, self._finding_sources = finding, source_ids
        return changed or force

    def _show_all_sources(self):
        self._all_sources_override = True; self._finding = None; self._finding_sources = None
        self._source_page = 0
        self._populate_sources()

    def _add_comment(self):
        if self.report_editor.isReadOnly(): return
        document = self.report_editor.document()
        existing = document.find('OPERATOR NOTES')
        if not existing.isNull() and existing.block().text().strip() == 'OPERATOR NOTES':
            existing.movePosition(QTextCursor.EndOfBlock)
            if existing.block().next().isValid(): existing.movePosition(QTextCursor.NextBlock)
            else: existing.insertText('\n')
            self.report_editor.setTextCursor(existing); self.report_editor.setFocus(); return
        insertion = document.find('[COMPUTED COUNTS]')
        if insertion.isNull(): insertion = document.find('end report de')
        if insertion.isNull():
            insertion = QTextCursor(document); insertion.movePosition(QTextCursor.End)
            prefix = '' if not document.toPlainText() or document.toPlainText().endswith('\n') else '\n'
        else:
            insertion.movePosition(QTextCursor.StartOfBlock); prefix = ''
        insertion.insertText(prefix + 'OPERATOR NOTES\n\n')
        insertion.movePosition(QTextCursor.PreviousCharacter)
        self.report_editor.setTextCursor(insertion); self.report_editor.setFocus()

    @staticmethod
    def _add_receipt(root, source, unavailable=False):
        label = ' · '.join(filter(None, (str(source.get('source_type') or source.get('source_label') or ''),
            str(source.get('from_call') or ''),str(source.get('traffic_label') or ''), OperatorReportView._received(source)))) or str(source.get('title') or 'Received copy')
        item = QTreeWidgetItem([label]); item.setData(0, Qt.UserRole, ('unavailable' if unavailable else 'receipt', str(source.get('item_id', ''))))
        root.addChild(item)

    @staticmethod
    def _received(source):
        if source.get('received_utc'): return str(source['received_utc'])
        try:
            stamp = float(source.get('received_ts') or 0)
            return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if stamp > 0 else ''
        except (ValueError, TypeError, OverflowError, OSError): return ''

    def _source_for(self, kind, identity):
        for group in self._groups:
            if kind == 'group' and str(group.get('id', '')) == identity:
                sources = group.get('sources') or []
                included = set(map(str, group.get('included_ids', ())))
                eligible = [s for s in sources if not s.get('report_blockers')]
                return next((s for s in eligible if str(s.get('item_id', '')) in included), eligible[0] if eligible else {})
            for source in group.get('sources') or []:
                if kind in ('receipt', 'unavailable') and str(source.get('item_id', '')) == identity: return source
        return {}

    def _selected_source(self, item, _previous):
        data = item.data(0, Qt.UserRole) if item else None
        source = self._source_for(*data) if data else {}
        self.source_meta.setText(' · '.join(filter(None, (str(source.get('title') or ''),
            str(source.get('source_type') or source.get('source_label') or ''), str(source.get('from_call') or ''),str(source.get('traffic_label') or ''), self._received(source)))))
        body = str(source.get('readable_text') or source.get('body') or source.get('text') or '')
        raw = str(source.get('parent_text') or source.get('original') or source.get('text') or '')
        if self.source_body.toPlainText() != body: self.source_body.setPlainText(body)
        if self.raw_source.toPlainText() != raw: self.raw_source.setPlainText(raw)
        if data != self._reader_identity: self.raw_section.setChecked(False)
        self._reader_identity = data
        self.exclude_button.setEnabled(bool(self.source_list.currentItem() and self.source_list.currentItem().data(0, Qt.UserRole)))
        excluded_item = self.excluded_list.currentItem()
        excluded_data = excluded_item.data(0, Qt.UserRole) if excluded_item else None
        self.restore_button.setEnabled(bool(excluded_data and excluded_data[0] != 'unavailable'))
        self.read_button.setEnabled(bool(data))
        self.reader_action_button.setEnabled(bool(data and data[0] != 'unavailable'))
        group = bool(data and data[0] == 'group')
        self.exclude_button.setText('Exclude all copies from report' if group and item.treeWidget() is self.source_list else 'Exclude from report')
        self.restore_button.setText('Restore all copies to report' if group and item.treeWidget() is self.excluded_list else 'Restore to report')
        self.reader_action_button.setText(('Restore all copies to report' if group else 'Restore to report') if item and item.treeWidget() is self.excluded_list else ('Exclude all copies from report' if group else 'Exclude from report'))

    def _read_source(self):
        if self.read_button.isEnabled(): self.source_stack.setCurrentWidget(self.source_reader_page)

    def _reader_action(self):
        if not self._reader_identity: return
        excluded = self.reader_action_button.text().startswith('Restore')
        tree = self.excluded_list if excluded else self.source_list
        self._change_inclusion(tree.currentItem(), excluded)
        self.source_stack.setCurrentWidget(self.source_list_page)

    def _change_inclusion(self, item, included):
        data = item.data(0, Qt.UserRole) if item else None
        if not data: return
        kind, identity = data
        # Optimistic presentation only: authoritative worker snapshot replaces this state.
        for index, group in enumerate(self._groups):
            sources = group.get('sources') or []
            ids = set(map(str, group.get('included_ids', [s.get('item_id') for s in sources if s.get('included', True)])))
            affected = {str(s.get('item_id', '')) for s in sources if not s.get('report_blockers')} if kind == 'group' and str(group.get('id', '')) == identity else ({identity} if any(str(s.get('item_id', '')) == identity and not s.get('report_blockers') for s in sources) else set())
            if affected:
                ids = ids | affected if included else ids - affected
                self._groups[index] = {**group, 'included_ids': list(ids)}; break
        self._populate_sources()
        (self.groupInclusionRequested if kind == 'group' else self.receiptInclusionRequested).emit(identity, included)

    def _toggle_selected(self): self._change_inclusion(self.source_list.currentItem(), False)
    def _restore_selected(self): self._change_inclusion(self.excluded_list.currentItem(), True)
    def _build_requested(self):
        self._show_report_when_ready = True
        self.filtersCommitted.emit()
    def _show_raw(self, expanded):
        self.raw_source.setVisible(expanded); self.source_body.setVisible(not expanded)
    def show_filters(self):
        self.panel_stack.setCurrentWidget(self.filter_page)
        if self._compact: self.layout_stack.setCurrentWidget(self.panel_page)
    def show_sources(self):
        self.panel_stack.setCurrentWidget(self.source_page)
        if self._compact: self.layout_stack.setCurrentWidget(self.panel_page)
    def _return_to_report(self):
        self.layout_stack.setCurrentWidget(self.report_page if self._compact else self.splitter)
        self.report_editor.setFocus()
    def resizeEvent(self, event):
        super().resizeEvent(event)
        # The breakpoint scales with the selected application font.
        self._set_compact(event.size().width() < max(1000, self.fontMetrics().averageCharWidth() * 110))
    def _set_compact(self, compact):
        if self._compact == compact: return
        panel_open = self._compact and self.layout_stack.currentWidget() is self.panel_page
        self._compact = compact
        if compact:
            self.layout_stack.addWidget(self.report_page); self.layout_stack.addWidget(self.panel_page)
            self.layout_stack.setCurrentWidget(self.panel_page if panel_open or self._snapshot.get('state', 'empty') == 'empty' else self.report_page)
        else:
            self.splitter.addWidget(self.report_page); self.splitter.addWidget(self.panel_page)
            self.layout_stack.setCurrentWidget(self.splitter)
            self.report_page.show(); self.panel_page.show(); self.splitter.show()
        self.back_button.setVisible(compact)
        self._update_navigation_buttons()
    def _update_navigation_buttons(self, *_):
        # The tabs are navigation while the panel is visible. Compact report
        # view retains shortcuts to open either tab.
        shortcuts = bool(self._compact and self.layout_stack.currentWidget() is self.report_page)
        self.filters_button.setVisible(shortcuts); self.sources_button.setVisible(shortcuts)

    def apply_theme(self, theme=None):
        theme = theme or active_app_theme(); size = max(12, self.fontMetrics().height())
        self.sources_button.setIcon(control_icon('document-open', theme, size))
        self.exclude_button.setIcon(control_icon('list-x', theme, size))
        self.restore_button.setIcon(control_icon('resume', theme, size))
        self.compose_button.setStyleSheet(button_style('primary', theme))
