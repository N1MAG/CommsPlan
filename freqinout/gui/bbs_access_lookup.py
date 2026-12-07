"""Inline BBS roster lookup; all list and membership preparation runs on workers."""
import re
from copy import deepcopy
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QComboBox, QCompleter, QLabel, QLineEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget
from freqinout.core.bbs_access_policy import normalize_access_policy
from freqinout.gui.bbs_access_editor import BbsAccessEditor
from freqinout.gui.bbs_access_preparation import AccessPreparationJob
from freqinout.gui.callsign_list import CallsignList, GroupMembershipView
from freqinout.gui.responsive_geometry import CompactActionRow

_EMPTY_SNAPSHOT = dict(_empty=True, families={}, roles={}, operators=(), prepared=dict(
    operators={}, operator_labels={}, operator_options=(), roster_group_labels={}, group_members={}, role_members={}, role_labels={}, role_options=()))
_EMPTY_LIST = dict(callsigns=(), text='', preview_text='')


class BbsAccessLookupEditor(BbsAccessEditor):
    pending_changed = Signal(bool)

    def __init__(self, parent=None, *, operator_db_path=None, compact_sources=False):
        self._compact_sources = bool(compact_sources)
        self._refresh_pending = self._lookup_ready = False
        self._candidate = self._requested_pairs = self._requested_roles = None
        self._snapshot = None
        self._operators = self._operator_labels = self._group_labels = self._role_labels = {}
        self._view = None
        self._prep_revision = 0
        self._prep_job = self._prep_request = None
        self._preparing = self._reload_requested = False
        self._resolve_blocked = self._preparation_error = False
        self._lookup_error = ''
        super().__init__(parent, operator_db_path=operator_db_path)
        layout = self.layout()
        layout.itemAt(0).widget().hide()
        self.manual_edit.hide()
        self.group_actions.hide()
        self.group_identities.hide()
        self.callsign_identities.hide()
        self.lookup_panel = QWidget()
        panel = QVBoxLayout(self.lookup_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.addWidget(QLabel('Individual operators'))
        self.operator_query = QLineEdit()
        self.operator_query.setPlaceholderText('Find by callsign, name or state; or enter a callsign')
        self.operator_query.setAccessibleName('Find HF Operator')
        self.operator_query.setClearButtonEnabled(True)
        self.add_operator_button = QPushButton('Add operator')
        self.remove_operator_button = QPushButton('Remove operator')
        panel.addWidget(self.operator_query)
        panel.addWidget(CompactActionRow(self.add_operator_button, self.remove_operator_button))
        self.manual_identities = CallsignList('Allowed individuals')
        panel.addWidget(self.manual_identities)
        helper = QLabel('To remove an individual, find its callsign above and choose Remove operator. Group and role access are managed separately.')
        helper.setWordWrap(True)
        panel.addWidget(helper)
        panel.addWidget(QLabel('Trusted members from groups'))
        self.group_query = QLineEdit()
        self.group_query.setPlaceholderText('Find HF Operator group or family')
        self.group_query.setAccessibleName('Find HF Operator group')
        self.group_query.setClearButtonEnabled(True)
        self.add_group_button = QPushButton('Add group')
        self.remove_group_button = QPushButton('Remove group')
        self.reload_button = QPushButton('Refresh HF Operators')
        panel.addWidget(self.group_query)
        panel.addWidget(CompactActionRow(self.add_group_button, self.remove_group_button, self.reload_button))
        self.selected_groups = GroupMembershipView()
        panel.addWidget(self.selected_groups)
        self.group_members = CallsignList('Reviewed group access')
        panel.addWidget(self.group_members)
        panel.addWidget(QLabel('Trusted members by role'))
        self.role_query = QLineEdit()
        self.role_query.setPlaceholderText('Find HF Operator role')
        self.role_query.setAccessibleName('Find HF Operator role')
        self.role_query.setClearButtonEnabled(True)
        self.add_role_button = QPushButton('Add role')
        self.remove_role_button = QPushButton('Remove role')
        panel.addWidget(self.role_query)
        panel.addWidget(CompactActionRow(self.add_role_button, self.remove_role_button))
        role_help = QLabel('A role includes trusted HF Operators with that role across all groups. Roles, groups and individuals are combined.')
        role_help.setWordWrap(True)
        panel.addWidget(role_help)
        self.selected_roles = GroupMembershipView()
        panel.addWidget(self.selected_roles)
        self.role_members = CallsignList('Reviewed role access')
        panel.addWidget(self.role_members)
        self.review_panel = QWidget()
        review = QVBoxLayout(self.review_panel)
        review.setContentsMargins(0, 0, 0, 0)
        self.review_summary = QLabel()
        self.review_summary.setWordWrap(True)
        review.addWidget(self.review_summary)
        self.added_identities = CallsignList('Added callsigns')
        self.removed_identities = CallsignList('Removed callsigns')
        review.addWidget(self.added_identities)
        review.addWidget(self.removed_identities)
        self.use_groups_button = QPushButton('Use membership changes')
        self.cancel_groups_button = QPushButton('Cancel membership changes')
        review.addWidget(CompactActionRow(self.use_groups_button, self.cancel_groups_button))
        panel.addWidget(self.review_panel)
        if self._compact_sources:
            self.compact_panel = QWidget()
            compact = QVBoxLayout(self.compact_panel)
            compact.setContentsMargins(0, 0, 0, 0)
            compact.addWidget(QLabel('Access sources'))
            self.source_type_combo = QComboBox()
            self.source_type_combo.setAccessibleName('Access source type')
            self.source_type_combo.addItems(('Individual', 'Group', 'Role'))
            compact.addWidget(self.source_type_combo)
            self.source_stack = QStackedWidget()
            self._source_queries = (self.operator_query, self.group_query, self.role_query)
            for query, add, remove in ((self.operator_query, self.add_operator_button, self.remove_operator_button),
                                       (self.group_query, self.add_group_button, self.remove_group_button),
                                       (self.role_query, self.add_role_button, self.remove_role_button)):
                page = QWidget()
                page_layout = QVBoxLayout(page)
                page_layout.setContentsMargins(0, 0, 0, 0)
                page_layout.addWidget(query)
                page_layout.addWidget(CompactActionRow(add, remove))
                self.source_stack.addWidget(page)
            compact.addWidget(self.source_stack)
            compact.addWidget(self.reload_button, 0, Qt.AlignLeft)
            compact.addWidget(self.selected_groups)
            compact.addWidget(self.selected_roles)
            self.effective_identities = CallsignList('Effective callsigns')
            compact.addWidget(self.effective_identities)
            compact.addWidget(self.review_panel)
            self.source_type_combo.currentIndexChanged.connect(self._switch_source_type)
            self.lookup_panel.setParent(self)  # Own retained compatibility controls.
            self.lookup_panel.hide()
            layout.insertWidget(2, self.compact_panel)
        else:
            layout.insertWidget(2, self.lookup_panel)
        self.add_operator_button.clicked.connect(self._add_operator)
        self.remove_operator_button.clicked.connect(self._remove_operator_query)
        self.operator_query.returnPressed.connect(self._add_operator)
        self.add_group_button.clicked.connect(self._add_group)
        self.remove_group_button.clicked.connect(self._remove_group_query)
        self.group_query.returnPressed.connect(self._add_group)
        self.reload_button.clicked.connect(lambda: self._load_roster('lookup_refresh'))
        self.selected_groups.removed.connect(self._remove_group)
        self.add_role_button.clicked.connect(self._add_role)
        self.remove_role_button.clicked.connect(self._remove_role_query)
        self.role_query.returnPressed.connect(self._add_role)
        self.selected_roles.removed.connect(lambda _family, role: self._remove_role(role))
        self.role_query.textChanged.connect(self._pending_signal)
        self.use_groups_button.clicked.connect(self._use_groups)
        self.cancel_groups_button.clicked.connect(self._cancel_groups)
        self.operator_query.textChanged.connect(self._pending_signal)
        self.group_query.textChanged.connect(self._pending_signal)
        self._request_preparation()

    def _switch_source_type(self, index):
        previous = self.source_stack.currentIndex()
        if self._source_queries[previous].text().strip():
            with QSignalBlocker(self.source_type_combo):
                self.source_type_combo.setCurrentIndex(previous)
            self.status_label.setText('Finish or clear the current lookup before changing source type.')
            return
        self.source_stack.setCurrentIndex(index)

    @property
    def has_pending_changes(self):
        return bool(getattr(self, '_policy_error', '')) or self._preparing or self._preparation_error or self._refresh_pending or self._membership_pending() or self._candidate is not None or (hasattr(self, 'operator_query') and bool(
            self.operator_query.text().strip() or self.group_query.text().strip() or self.role_query.text().strip()))

    def _pending_signal(self, *_args):
        self.pending_changed.emit(self.has_pending_changes)

    def set_policy(self, value, legacy_callsigns=()):
        self._prep_revision += 1
        self._prep_request = None
        self._candidate = self._requested_pairs = self._requested_roles = self._view = None
        self._resolve_blocked = self._preparation_error = False
        self._refresh_pending = self._reload_requested = False
        super().set_policy(value, legacy_callsigns)
        if hasattr(self, 'operator_query'):
            self.operator_query.clear()
            self.group_query.clear()
            self.role_query.clear()
            self._request_preparation(reload=self.isVisible() and not self._lookup_ready)

    def showEvent(self, event):
        super().showEvent(event)
        self._request_preparation(reload=not self._lookup_ready)

    def hideEvent(self, event):
        self._prep_revision += 1
        self._prep_request = None
        self._preparing = self._refresh_pending = self._reload_requested = False
        if not getattr(self, "retain_pending_on_hide", False):
            self._candidate = self._requested_pairs = self._requested_roles = self._view = None
        # Native parent destruction may hide children. Do not render or emit here.
        super().hideEvent(event)

    @staticmethod
    def _show_list(widget, prepared):
        widget.set_prepared(**prepared)

    def _render(self):
        # No sorting, joins, group resolution or diff calculations in GUI paths.
        if not hasattr(self, 'manual_identities'):
            return
        view = self._view
        self._show_list(self.manual_identities, view['manual'] if view else _EMPTY_LIST)
        if self._compact_sources:
            self.effective_identities.set_title('Proposed callsigns' if self._candidate is not None else 'Effective callsigns')
            self._show_list(self.effective_identities, view.get('effective', _EMPTY_LIST) if view else _EMPTY_LIST)
        group_rows = view['groups'] if view else ()
        role_rows = view.get('roles', ()) if view else ()
        roster_available = not self._lookup_error
        self.selected_groups.set_prepared(
            group_rows, title='Selected groups' if group_rows or view is None else 'No groups selected',
            roster_available=roster_available,
        )
        self.group_members.set_title('Proposed group access' if self._candidate is not None else 'Reviewed group access')
        self._show_list(self.group_members, view['resolved'] if view else _EMPTY_LIST)
        self.selected_roles.set_prepared(
            role_rows, title='Selected roles' if role_rows or view is None else 'No roles selected',
            roster_available=roster_available,
        )
        self.role_members.set_title('Proposed role access' if self._candidate is not None else 'Reviewed role access')
        self._show_list(self.role_members, view.get('role_resolved', _EMPTY_LIST) if view else _EMPTY_LIST)
        self.review_panel.setVisible(self._membership_pending())
        if self._candidate is not None and view:
            self.review_summary.setText('Pending membership changes — review callsigns, then Use or Cancel. '
                                        f"{len(view['diff']['added'])} added · {len(view['diff']['removed'])} removed")
            self._show_list(self.added_identities, view['added'])
            self._show_list(self.removed_identities, view['removed'])
        if self._membership_pending() and self._candidate is None:
            self.review_summary.setText('Preparing membership changes…' if self._preparing else
                'Membership changes need review. Refresh HF Operators to retry, or Cancel membership changes.')
        self.use_groups_button.setEnabled(self._candidate is not None and not self._preparing and not self._busy and not self._resolve_blocked)
        self.add_group_button.setEnabled(self._lookup_ready and not self._busy)
        self.remove_group_button.setEnabled(self._lookup_ready and not self._busy)
        self.add_role_button.setEnabled(self._lookup_ready and not self._busy)
        self.remove_role_button.setEnabled(self._lookup_ready and not self._busy)
        self.reload_button.setEnabled(not self._busy)
        invalid = bool(getattr(self, '_policy_error', ''))
        self.manual_edit.setReadOnly(invalid)
        self.add_operator_button.setEnabled(not self._busy and not invalid)
        self.remove_operator_button.setEnabled(not self._busy and not invalid)
        for query in (self.operator_query, self.group_query, self.role_query):
            query.setReadOnly(invalid)
        if invalid:
            for button in (self.add_operator_button, self.remove_operator_button,
                           self.add_group_button, self.remove_group_button,
                           self.add_role_button, self.remove_role_button, self.use_groups_button):
                button.setEnabled(False)
            self.status_label.setText('Saved membership is invalid and retained unchanged. ' + self._policy_error)

    def _manual_changed(self):
        super()._manual_changed()
        if hasattr(self, 'operator_query'):
            self._request_preparation()

    def _operator_call(self):
        text = self.operator_query.text().strip()
        if text in self._operator_labels:
            return self._operator_labels[text]
        call = text.upper()
        if call in self._operators or (re.fullmatch(r'[A-Z0-9]+(?:/[A-Z0-9]+)*', call)
                                      and re.search('[A-Z]', call) and re.search('[0-9]', call)):
            return call
        return None

    def _add_operator(self):
        call = self._operator_call()
        if not call:
            self.status_label.setText('Choose a suggestion or enter a complete callsign, then Add operator.')
            return
        self.manual_edit.setText(self.manual_edit.text() + ', ' + call)
        self.operator_query.clear()
        self._pending_signal()

    def _remove_operator_query(self):
        call = self._operator_call()
        if call:
            self._remove_operator(call)
            self.operator_query.clear()
        else:
            self.status_label.setText('Find an individual callsign above, then choose Remove operator.')

    def _remove_operator(self, call):
        # This is a short editable input projection; display preparation is worker-owned.
        self.manual_edit.setText(', '.join(c for c in self._policy['manual_callsigns'] if c != call))

    def _membership_pending(self):
        return self._requested_pairs is not None or self._requested_roles is not None

    def _source_roles(self):
        return self._requested_roles if self._requested_roles is not None else frozenset(self._policy.get('role_sources', ()))

    def _stage_roles(self, roles):
        self._resolve_blocked = False
        self._requested_roles = frozenset(roles)
        self.role_query.clear()
        self._request_preparation()

    def _add_role(self):
        role = self._role_labels.get(self.role_query.text().strip())
        if not role or not self._lookup_ready or self._busy:
            self.status_label.setText('Choose a matching HF Operator role suggestion, then Add role.')
            return
        self._stage_roles(self._source_roles() | {role})

    def _remove_role_query(self):
        role = self._role_labels.get(self.role_query.text().strip())
        if role:
            self._remove_role(role)
        else:
            self.status_label.setText('Choose a role suggestion or use its remove button.')

    def _remove_role(self, role):
        if not self._lookup_ready or self._busy:
            self.status_label.setText('Refresh HF Operators before reviewing role membership removals.')
            return
        self._stage_roles(self._source_roles() - {role})

    def _source_pairs(self):
        if self._requested_pairs is not None:
            return self._requested_pairs
        return frozenset((row['family'], group) for row in self._policy['group_sources'] for group in row['groups'])

    def _stage_pairs(self, pairs):
        self._resolve_blocked = False
        self._requested_pairs = frozenset(pairs)
        self.group_query.clear()
        self._request_preparation()

    def _add_group(self):
        pair = self._group_labels.get(self.group_query.text().strip())
        if not pair or not self._lookup_ready or self._busy:
            self.status_label.setText('Choose a matching HF Operator group suggestion, then Add group.')
            return
        self._stage_pairs(self._source_pairs() | {pair})

    def _remove_group_query(self):
        pair = self._group_labels.get(self.group_query.text().strip())
        if pair:
            self._remove_group(*pair)
        else:
            self.status_label.setText('Choose a group suggestion or use its remove button.')

    def _remove_group(self, family, group):
        if not self._lookup_ready or self._busy:
            self.status_label.setText('Refresh HF Operators before reviewing group membership removals.')
            return
        self._stage_pairs(self._source_pairs() - {(family, group)})

    def _use_groups(self):
        if self._candidate is None or self._preparing or self._busy:
            return
        self._policy = normalize_access_policy(self._candidate)
        self._candidate = self._requested_pairs = self._requested_roles = None
        self.changed.emit()
        self._request_preparation()

    def _cancel_groups(self):
        self._candidate = self._requested_pairs = self._requested_roles = None
        self._resolve_blocked = False
        self._request_preparation()

    def _load_roster(self, action):
        if self._busy:
            return
        self._resolve_blocked = False
        if action == 'lookup_refresh':
            self._requested_pairs = self._source_pairs()
            if self._requested_roles is not None or 'role_sources' in self._policy:
                self._requested_roles = self._source_roles()
            self._refresh_pending = True
        self._request_preparation(reload=True)

    def _request_preparation(self, *, reload=False):
        self._prep_revision += 1
        if getattr(self, '_policy_error', ''):
            self._prep_request = None
            self._preparing = False
            self._preparation_error = True
            self._candidate = None
            self._render()
            self._pending_signal()
            return
        self._preparation_error = False
        self._preparing = True
        self._reload_requested |= reload
        self._busy = self._reload_requested
        self._prep_request = self._prep_revision
        self.status_label.setText('Loading HF Operators…' if self._busy else 'Preparing access review…')
        self._render()
        self._pending_signal()
        self._start_preparation()

    def _start_preparation(self):
        if self._prep_job is not None or self._prep_request is None:
            return
        revision, self._prep_request = self._prep_request, None
        job = AccessPreparationJob(self, revision, None if self._reload_requested else self._snapshot or _EMPTY_SNAPSHOT,
                                   deepcopy(self._policy), db_path=self._operator_db_path, pairs=self._requested_pairs, roles=self._requested_roles,
                                   resolve=self._membership_pending() and not self._resolve_blocked)
        job.context = self._generation
        self._prep_job = job
        job.launch()

    def _install_completer(self, edit, options):
        # Options have already been sorted and formatted on the worker.
        completer = QCompleter(options, edit)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        completer.setCompletionMode(QCompleter.PopupCompletion)
        edit.setCompleter(completer)

    def _preparation_ready(self, revision, result):
        job = self._prep_job
        if job is None or job.context != self._generation:
            return
        snapshot = result['snapshot']
        if job.snapshot is None:
            self._snapshot = snapshot
            self._lookup_ready = True
            self._reload_requested = self._busy = False
            self._lookup_error = ''
        if revision != self._prep_revision:
            return
        self._snapshot = snapshot
        prepared = snapshot['prepared']
        if self._operator_labels is not prepared['operator_labels']:
            self._operators = prepared['operators']
            self._operator_labels = prepared['operator_labels']
            self._install_completer(self.operator_query, prepared['operator_options'])
        view = result['view']
        if self._group_labels != view['group_labels']:
            self._group_labels = view['group_labels']
            self._install_completer(self.group_query, view['group_options'])
        if self._role_labels != view.get('role_labels', {}):
            self._role_labels = view.get('role_labels', {})
            self._install_completer(self.role_query, view.get('role_options', ()))
        self._view = view
        self._candidate = view['policy'] if self._membership_pending() and not self._resolve_blocked else None
        self._preparing = self._refresh_pending = False
        self._render()
        self._pending_signal()
        self.status_label.setText(self._lookup_error or ('Review membership changes below, then Use or Cancel before saving.'
            if self._candidate is not None else 'Access draft ready. Save the policy to apply changes.'))

    def _preparation_failed(self, revision, error):
        job = self._prep_job
        if job is None or job.context != self._generation:
            return
        was_read = job.snapshot is None
        if revision != self._prep_revision and not was_read:
            return
        self._reload_requested = self._busy = self._refresh_pending = False
        if self._candidate is not None:
            # The current view may still describe the failed proposal.
            self._view = self._candidate = None
        if was_read:
            self._lookup_error = 'Could not load HF Operators. Saved reviewed access is retained. ' + error
            self._lookup_ready = False
            # A manual edit can supersede the calculation revision while this
            # same-context read is running. Its failure still invalidates any
            # proposed resolution queued against the cached roster.
            self._resolve_blocked = self._membership_pending()
        if revision == self._prep_revision:
            self._preparing = False
            self._resolve_blocked = self._membership_pending()
            if was_read:
                # Publish cached/saved text after a failed read without resolving
                # proposed membership against an unavailable or stale roster.
                self._request_preparation()
                return
            self._preparation_error = True
            self.status_label.setText('Could not prepare access review. ' + error)
            self._render()
            self._pending_signal()
        elif was_read:
            self._render()

    def _preparation_finished(self, job):
        if job is self._prep_job:
            self._prep_job = None
            self._start_preparation()

    def _roster_loaded(self, generation, action, snapshot):
        # Compatibility handoff: BBS lookup never enters the legacy modal path.
        if generation != self._generation:
            return
        self._snapshot = snapshot
        self._lookup_ready = True
        self._lookup_error = ''
        self._busy = self._reload_requested = False
        if action == 'lookup_refresh':
            self._requested_pairs = self._source_pairs()
            if self._requested_roles is not None or 'role_sources' in self._policy:
                self._requested_roles = self._source_roles()
        self._request_preparation()

    def _roster_failed(self, generation, error):
        if generation == self._generation:
            self._busy = self._reload_requested = self._refresh_pending = False
            self._lookup_ready = False
            self._lookup_error = 'Could not load HF Operators. Saved reviewed access is retained. ' + error
            self._resolve_blocked = self._membership_pending()
            self._request_preparation()
