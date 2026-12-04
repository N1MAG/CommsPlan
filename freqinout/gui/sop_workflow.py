"""Owned SOP work controller: bounded workers, explicit commands, no radio I/O."""
from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import sqlite3
import uuid

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog

from freqinout.core import sop_work_service as service
from freqinout.core import sop_adopted_tasks as registration
from freqinout.core import sop_adoption_condition as outcomes
from freqinout.core import sop_condition_admission as profiles
from freqinout.core import sop_route_review as contacts
from freqinout.core import sop_destination_progress as destinations
from freqinout.core.sop_content_catalog import CatalogError
from freqinout.core.sop_occurrence_model import CalendarError


from freqinout.gui.source_save_worker import SourceSaveWorker
from freqinout.gui.sop_import_workflow import _error_text


_CACHED_PUBLICATIONS = frozenset({'contexts', 'page', 'manual', 'history', 'review',
    'contacts', 'destination_page', 'destination_history'})


def _storage_uncertain(error):
    """A translated storage exception is not proof that COMMIT was unobserved."""
    seen = set()
    for _ in range(12):
        if error is None or id(error) in seen:
            break
        seen.add(id(error))
        if isinstance(error, (sqlite3.Error, OSError)):
            return True
        error = error.__cause__ or error.__context__
    return False


def _profile(result, expected):
    if expected is not None and result['profile_identity'] != expected:
        raise CatalogError('The reviewed profile changed; refresh the procedure before continuing.')
    return result


def _read_contexts(db, settings, previous, after, selected, expected):
    result = _profile(service.page_contexts(db, settings, include_previous=previous,
                      after=after, selected_id=selected or None), expected)
    actor = ''
    with profiles._connection(db, settings) as (conn, identity):
        if identity != result['profile_identity']:
            raise CatalogError('The profile changed while reading its operator. Refresh again.')
        columns = {r[1] for r in conn.execute('PRAGMA authority_settings.table_info(kv)')}
        if {'key', 'value'} <= columns:
            rows = conn.execute("SELECT CASE WHEN LENGTH(CAST(value AS BLOB))<=4096 THEN value END "
                                "FROM authority_settings.kv WHERE key='operator_callsign' LIMIT 2").fetchall()
            if len(rows) == 1:
                try:
                    value = json.loads(rows[0][0])
                    if isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= 512:
                        actor = value.strip()
                except (TypeError, ValueError):
                    pass
    return dict(result, actor=actor)


def _read_page(db, settings, adoption, include_closed, after, expected):
    now = datetime.now(timezone.utc)
    result = service.page_tasks(db, settings, adoption, include_closed=include_closed,
                                limit=25, after=after, now_utc=now)
    return dict(_profile(result, expected), checked_utc=now.isoformat())


def _read_manual(db, settings, adoption, expected):
    return _profile(registration.available_manual(db, settings, adoption), expected)


def _read_history(db, settings, adoption, occurrence, after, expected):
    return _profile(service.task_history(db, settings, adoption, occurrence, after=after, limit=25), expected)


def _review(db, settings, adoption, kind, args, expected):
    args = deepcopy(args)
    if kind == 'calendar':
        result = registration.review_calendar(db, settings, adoption,
            window_start=datetime.fromisoformat(args['window_start']),
            window_end=datetime.fromisoformat(args['window_end']), limit=args['limit'])
    elif kind == 'manual':
        result = registration.review_manual(db, settings, adoption, args['action_id'],
            due_utc=datetime.fromisoformat(args['due_utc']),
            window_end=datetime.fromisoformat(args['window_end']) if args.get('window_end') else None)
    elif kind == 'linked':
        result = registration.review_linked(db, settings, adoption, args['action_id'])
    else:
        raise CatalogError('Choose calendar, one-off or linked Local Net work.')
    return _profile(result, expected)


def _register(db, settings, review, request, actor, reason):
    return registration.register_review(db, settings, review, request_id=request, actor=actor, reason=reason)


def _record(db, settings, occurrence, kind, event_id, attempt, recorded, actor, reason, profile, adoption):
    return outcomes.record_outcome(db, settings, occurrence, kind, event_id=event_id,
        attempt_id=attempt, recorded_at=datetime.fromisoformat(recorded), actor=actor, reason=reason,
        expected_profile_identity=profile, expected_adoption_id=adoption)


def _contacts(db, settings, adoption, occurrence, attempt, arguments, expected):
    review = _profile(contacts.review_routes(db, settings, adoption, occurrence, attempt, arguments), expected)
    progress = _profile(destinations.read_progress(db, settings, adoption, occurrence,
        limit=destinations.MAX_DESTINATIONS, expected_profile_identity=expected), expected)
    if progress['next_cursor'] is not None or progress['epoch_key'] != review['source_digest']:
        raise CatalogError('Destination progress changed or is incomplete. Review the task again.')
    saved = {row['destination']['destination_id']: row for row in progress['items']}
    matches = []
    for route in review['routes']:
        ready = route.get('state') == 'Ready for review' and route.get('target') and route.get('scope') in ('hf', 'local', 'group')
        key = destinations.destination_identity(review, route) if ready else None
        row = saved.get(key, {})
        matches.append(dict(destination_id=key, revision=row.get('revision', 0), kind=row.get('kind', ''),
            current_epoch=True, profile_identity=deepcopy(progress['profile_identity']), epoch_key=progress['epoch_key']))
    return dict(review=review, progress=progress, matches=matches)


def _destination_page(db, settings, adoption, occurrence, after, expected):
    return _profile(destinations.read_progress(db, settings, adoption, occurrence, after=after,
        include_previous=True, limit=25, expected_profile_identity=expected), expected)


def _destination_history(db, settings, adoption, occurrence, destination, expected):
    return _profile(destinations.read_history(db, settings, adoption, occurrence, destination,
        expected_profile_identity=expected), expected)


def _record_destination(db, settings, reviewed, index, kind, request, actor, reason, revision):
    return destinations.record_progress(db, settings, reviewed, index, kind,
        request_id=request, actor=actor, reason=reason, expected_revision=revision)


def _complete_destination(db, settings, adoption, occurrence, destination, request, actor, reason, revision, expected):
    return destinations.complete_saved(db, settings, adoption, occurrence, destination,
        request_id=request, actor=actor, reason=reason, expected_revision=revision, expected_profile_identity=expected)


def _handoff(db, settings, reviewed, destination, tool, expected):
    intent = contacts.compose_handoff(db, settings, reviewed, destination, tool)
    if intent['sop_context']['review']['profile_identity'] != expected:
        raise CatalogError('The active profile changed. Keep the working copy and review again.')
    return intent


class SOPWorkflow:
    """One executing job and at most one replaceable pending read per window."""

    def __init__(self, view, db_path, settings_db_path, *, preferred_entry=None, preferred_procedure=None):
        self.view, self.db, self.settings = view, str(db_path), str(settings_db_path)
        self.preferred_entry, self.preferred_procedure = preferred_entry, preferred_procedure
        self.worker = SourceSaveWorker(view, isolated=True)
        self.closed = False
        self.committing = False
        self.generation = 0
        self.pending = None
        self.profile = None
        self.contexts = {}
        self.context_cursor = None
        self.context = ''
        self.previous = False
        self.include_closed = False
        self.cursors = [None]
        self.page = None
        self.review = None
        self.retry = None
        self.last_receipt = ''
        self.route_review = None
        self.route_attempts = {}
        self.destination_page = None
        self.destination_matches = []
        self.destination_cursors = [None]
        self.destination_mode = 'reviewed'
        view.refresh_requested.connect(self.refresh)
        view.context_selected.connect(self.select_context)
        view.previous_contexts_toggled.connect(self.previous_contexts)
        view.contexts_more_requested.connect(self.more_contexts)
        view.task_scope_changed.connect(self.task_scope)
        view.page_requested.connect(self.navigate_page)
        view.history_requested.connect(self.history)
        view.manual_choices_requested.connect(self.manual_choices)
        view.review_requested.connect(self.review_registration)
        view.review_invalidated.connect(self.invalidate_review)
        view.register_requested.connect(self.register)
        view.outcome_requested.connect(self.record)
        view.retry_requested.connect(self.retry_action)
        view.finished.connect(self.close)
        view.destroyed.connect(self.close)
        if hasattr(view, 'contacts'):
            view.contacts.review_requested.connect(self.review_contacts)
            view.contacts.review_invalidated.connect(self.invalidate_contacts)
            view.contacts.handoff_requested.connect(self.open_compose)
            view.contacts.recorded_progress_requested.connect(self.load_destination_progress)
            view.contacts.progress_page_requested.connect(self.load_destination_progress)
            view.contacts.destination_progress_requested.connect(self.record_destination)
            view.contacts.saved_preparation_completion_requested.connect(self.complete_destination)
            view.contacts.destination_history_requested.connect(self.destination_history)

    def close(self, *_):
        self.closed = True
        self.generation += 1
        self.pending = None
        self.worker.close()

    def invalidate_review(self):
        self.review = None

    def invalidate_contacts(self):
        self.route_review = None
        self.destination_matches = []

    def _clear_review(self):
        self.review = None
        self.view.clear_review()

    def _request(self, fn, args, kind, publication=None):
        if self.closed or self.committing:
            return
        self.generation += 1
        self.pending = (self.generation, fn, deepcopy(args), kind, deepcopy(publication))
        self.view.set_busy(True)
        self.view.set_status('Checking procedure work…')
        self._drain()

    def _drain(self):
        if self.closed or self.committing or self.worker.busy or self.pending is None:
            return
        generation, fn, args, kind, publication = self.pending
        self.pending = None

        def done(result, error):
            if self.closed:
                return
            update = getattr(self.view, 'publication_update', None)
            batch = update() if kind in _CACHED_PUBLICATIONS and callable(update) else nullcontext()
            with batch:
                if generation == self.generation:
                    self.view.set_busy(False)
                    if error:
                        text = (self.last_receipt + ' ' if self.last_receipt else '') + _error_text(error, 'check the procedure work')
                        if kind in ('contacts', 'handoff', 'destination_page', 'destination_history'):
                            self.invalidate_contacts(); self.destination_page = None
                            self.view.contacts.set_progress_error(text); self.view.contacts.set_stale(text); self.view.set_status(text)
                        else:
                            self.view.set_stale((self.last_receipt + ' ' if self.last_receipt else '') + text)
                    else:
                        try:
                            self._publish(kind, result, publication)
                        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                            text = (self.last_receipt + ' ' if self.last_receipt else '') + _error_text(exc, 'display the checked procedure work')
                            if kind in ('contacts', 'handoff', 'destination_page', 'destination_history'):
                                self.invalidate_contacts(); self.destination_page = None
                                self.view.contacts.set_progress_error(text); self.view.contacts.set_stale(text); self.view.set_status(text)
                            else:
                                self.view.set_stale(text)
                self._drain()

        self.worker.submit(fn, args, done)

    def open(self):
        self.refresh()

    def refresh(self):
        if self.closed or self.committing:
            return
        self._clear_review()
        self.invalidate_contacts()
        self.last_receipt = ''
        self._request(_read_contexts, (self.db, self.settings, self.previous, None, self.context, None), 'contexts')

    def previous_contexts(self, enabled):
        self.previous = bool(enabled)
        self._clear_review()
        self._request(_read_contexts, (self.db, self.settings, self.previous, None,
                      self.context, self.profile), 'contexts')

    def more_contexts(self, after):
        self._clear_review()
        self._request(_read_contexts, (self.db, self.settings, self.previous, after,
                      self.context, self.profile), 'contexts')

    def _publish(self, kind, result, publication):
        if kind == 'contexts':
            if self.profile is not None and self.profile != result['profile_identity']:
                if not self.view.can_change_profile():
                    self.view.set_stale('The active profile changed. Your previous profile notes and retry are retained here. Copy any notes you need, then close and reopen SOP work before using the new profile.')
                    return
                self.view.reset_profile()
                self.route_attempts.clear()
                self.destination_page = None
                self.destination_matches = []
                self.destination_cursors = [None]
                self.context = ''
                self.page = None
                self.cursors = [None]
            self.profile = deepcopy(result['profile_identity'])
            self.context_cursor = deepcopy(result['next_cursor'])
            self.contexts = {row['adoption_id']: deepcopy(row) for row in result['items']}
            chosen = self.context if self.context in self.contexts else ''
            if not chosen:
                preferred = next((row for row in result['items'] if row['entry_id'] == self.preferred_entry
                    and row['procedure_id'] == self.preferred_procedure and row['active']), None)
                rows = sorted(result['items'], key=lambda row: (not row['active'], row['category'] != 'HF', row['name'].casefold()))
                chosen = (preferred or (rows[0] if rows else {})).get('adoption_id', '')
            changed = chosen != self.context
            self.context = chosen
            self.view.set_contexts(result['items'], result['next_cursor'], chosen or None)
            self.view.set_actor(result.get('actor', ''))
            if chosen:
                self._page([None] if changed else self.cursors)
            else:
                self.page = None
                self.view.set_page(dict(context={}, items=[], include_closed=self.include_closed))
                self.view.set_status('No reminder-only procedure is adopted. Use Saved procedures to review adoption; existing SOPs remain in SOP Builder.')
        elif kind == 'page':
            self.page = deepcopy(result)
            self.cursors = deepcopy(publication['cursors'])
            self.contexts[result['context']['adoption_id']] = deepcopy(result['context'])
            self.view.set_contexts(list(self.contexts.values()), self.context_cursor, self.context)
            self.view.set_page(result, len(self.cursors), len(self.cursors) > 1)
            text = ('More registered work remains to check. Continue checking for open tasks.'
                    if result.get('scan_incomplete') else 'Procedure work checked. Select a task to read its instructions and record an outcome.')
            self.view.set_status((self.last_receipt + ' ' if self.last_receipt else '') + text)
        elif kind == 'manual':
            self.view.set_manual_choices(result)
            self.view.set_status('Choose an available one-off action.' if result.get('steps') else
                                 'No one-off action currently applies. Review the procedure, responsibility and current condition.')
        elif kind == 'history':
            if self.view.selected_task_id() == publication['occurrence']:
                self.view.set_history(result)
                self.view.set_status('Outcome history loaded. Prepared and Performed remain separate from delivery.')
        elif kind == 'review':
            if (self.context == publication['context'] and
                    self.view.registration_args() == (publication['kind'], publication['args'])):
                self.review = deepcopy(result)
                self.view.set_review(result)
                self.view.set_status('Review the proposed reminders, then register them explicitly.')
        elif kind == 'contacts':
            if (self.context == publication['context'] and self.view.selected_task_id() == publication['occurrence']
                    and self.view.contacts.arguments() == publication['arguments']):
                wrapped = 'review' in result
                reviewed = result['review'] if wrapped else result
                self.route_review = deepcopy(reviewed)
                self.destination_mode = 'reviewed'
                self.destination_page = deepcopy(result.get('progress')) if wrapped else None
                self.destination_matches = deepcopy(result.get('matches', [])) if wrapped else []
                if wrapped:
                    self.view.contacts.set_review_progress(reviewed, self.destination_matches)
                else:
                    self.view.contacts.set_review(reviewed)
                self.view.set_status('Contacts reviewed. Choose a destination to record progress or open Compose.')
        elif kind == 'destination_page':
            if self.context == publication['context'] and self.view.selected_task_id() == publication['occurrence']:
                self.destination_page = deepcopy(result)
                self.destination_cursors = deepcopy(publication['cursors'])
                self.destination_mode = 'recorded'
                self.route_review = None
                self.destination_matches = []
                self.view.contacts.set_recorded_progress_page(result, len(self.destination_cursors), len(self.destination_cursors)>1)
                self.view.set_status('Recorded destination progress loaded. Whole-task completion remains separate.')
        elif kind == 'destination_history':
            if self.context == publication['context'] and self.view.selected_task_id() == publication['occurrence']:
                self.view.contacts.set_destination_history(result)
        elif kind == 'handoff':
            if (self.context == publication['context'] and self.view.selected_task_id() == publication['occurrence']
                    and self.view.contacts.arguments() == publication['arguments'] and self.route_review == publication['review']):
                callback = getattr(self.view, '_open_sop_compose', None)
                if not callable(callback):
                    raise CatalogError('Compose is unavailable in this window; your SOP work is retained.')
                callback(result)

    def select_context(self, adoption):
        if adoption not in self.contexts or self.committing or self.closed:
            return
        self.context = adoption
        self.page = None
        self.last_receipt = ''
        self._clear_review()
        self.invalidate_contacts()
        self._page([None])

    def task_scope(self, include_closed):
        self.include_closed = bool(include_closed)
        self.last_receipt = ''
        self._page([None])

    def _page(self, cursors):
        if not self.context:
            return
        self._request(_read_page, (self.db, self.settings, self.context, self.include_closed,
                      cursors[-1], self.profile), 'page', dict(cursors=cursors))

    def navigate_page(self, direction):
        if self.page is None:
            return
        if direction == 'next' and self.page.get('next_cursor'):
            self._page(self.cursors + [self.page['next_cursor']])
        elif direction == 'previous' and len(self.cursors) > 1:
            self._page(self.cursors[:-1])

    def history(self, after=0):
        occurrence = self.view.selected_task_id()
        if self.page and any(row['occurrence_id'] == occurrence for row in self.page['items']):
            self._request(_read_history, (self.db, self.settings, self.context, occurrence,
                          after, self.profile), 'history', dict(occurrence=occurrence))

    def manual_choices(self):
        if self.context:
            self._clear_review()
            self._request(_read_manual, (self.db, self.settings, self.context, self.profile), 'manual')

    def review_registration(self, kind, args):
        if not self.retry and self.context and self.contexts.get(self.context, {}).get('active'):
            self._clear_review()
            self._request(_review, (self.db, self.settings, self.context, kind, args, self.profile),
                          'review', dict(context=self.context, kind=kind, args=args))

    def _write(self, kind, fn, args, publication):
        if self.closed or self.committing or self.worker.busy:
            return
        self.generation += 1
        self.pending = None
        self.committing = True
        self.view.set_busy(True, committing=True)
        self.view.set_retry_available(False)
        self.view.set_status('Recording destination progress…' if kind == 'destination' else 'Recording outcome…' if kind == 'outcome' else 'Registering reviewed reminders…')
        command = dict(kind=kind, fn=fn, args=deepcopy(args), publication=deepcopy(publication))

        def done(result, error):
            if self.closed:
                return
            self.committing = False
            self.view.set_busy(False)
            if error:
                definite = isinstance(error, (CatalogError, CalendarError)) and not (kind == 'destination' and _storage_uncertain(error))
                self.retry = None if definite else command
                self.view.set_retry_available(not definite,
                    'Could not confirm ' + publication['label'] + '. Retry checks that original action.')
                self.view.set_stale(_error_text(error, 'confirm the recorded work') +
                    (' Review the current source before trying again.' if definite else ' Retry the original action; your draft is retained.'))
                if kind == 'destination':
                    self.invalidate_contacts()
                    self.destination_page = None
                    self.view.contacts.set_progress_error('Could not confirm destination progress. Refresh recorded progress or retry the original action.')
                if definite:
                    self._clear_review()
                return
            self.retry = None
            self.view.set_retry_available(False)
            self.last_receipt = 'Recorded ' + publication['label'] + '.'
            try:
                if kind == 'outcome':
                    if publication['outcome_kind'] == 'reopened':
                        key = (publication['context'], publication['occurrence'])
                        if key in self.route_attempts:
                            self.route_attempts[key] = publication['attempt']
                    self.view.outcome_recorded(publication['occurrence'], actor=publication['actor'],
                        reason=publication['reason'], kind=publication['outcome_kind'])
                elif kind == 'destination':
                    self.view.contacts.progress_recorded(result, actor=publication['actor'], reason=publication['reason'], profile_identity=publication['profile_identity'])
                else:
                    self.view.registration_recorded(result, context_id=publication['context'],
                        actor=publication['actor'], reason=publication['reason'])
                    self.review = None
            except (KeyError, TypeError, ValueError, RuntimeError):
                self.view.set_stale(self.last_receipt + ' Could not update the display. Refresh to check saved work.')
                return
            self.view.set_status(self.last_receipt)
            if kind == 'destination':
                if self.context == publication['context'] and self.view.selected_task_id() == publication['occurrence']:
                    if publication.get('mode') == 'reviewed' and self.route_review is not None:
                        self.review_contacts(publication['arguments'])
                    else:
                        self.load_destination_progress()
            else:
                self._page(self.cursors if kind == 'outcome' else [None])

        self.worker.submit(fn, deepcopy(args), done)

    def retry_action(self):
        if self.retry:
            command = self.retry
            self._write(command['kind'], command['fn'], command['args'], command['publication'])

    def record(self, occurrence, kind, actor, reason):
        if self.retry or not self.page or self.context != self.view.selected_context_id():
            return
        row = next((row for row in self.page['items'] if row['occurrence_id'] == occurrence), None)
        if row is None or row.get('context_history') or occurrence != self.view.selected_task_id():
            return
        if not self._fields(actor, reason):
            return
        actor, reason = actor.strip(), reason.strip()
        attempt = (str(uuid.uuid4()) if kind == 'reopened' else
                   self.route_attempts.get((self.context, occurrence), str(uuid.uuid4())))
        args = (self.db, self.settings, occurrence, kind, str(uuid.uuid4()), attempt,
                datetime.now(timezone.utc).isoformat(), actor, reason,
                deepcopy(self.page['profile_identity']), self.context)
        label = str(self.contexts[self.context]['name']) + ' — ' + str(row['metadata'].get('title') or 'task outcome')
        self._write('outcome', _record, args, dict(occurrence=occurrence, context=self.context,
            label=label, actor=actor, reason=reason, outcome_kind=kind, attempt=attempt))

    def review_contacts(self, arguments):
        occurrence = self.view.selected_task_id()
        if self.closed or self.committing or self.retry or not self.page or not occurrence:
            return
        row = next((row for row in self.page['items'] if row['occurrence_id'] == occurrence), None)
        if not row or row.get('context_history') or not row.get('eligible'):
            return
        key = (self.context, occurrence)
        if key not in self.route_attempts and len(self.route_attempts) >= 50:
            self.view.contacts.set_stale('Attempt limit reached. Retain your work, then reopen this window before starting another task.')
            return
        self.route_review = None
        attempt = self.route_attempts.setdefault(key, str(uuid.uuid4()))
        self._request(_contacts, (self.db, self.settings, self.context, occurrence, attempt,
            arguments, self.profile), 'contacts', dict(context=self.context, occurrence=occurrence, arguments=arguments))

    def open_compose(self, destination, tool):
        reviewed = self.route_review
        if self.closed or self.committing or self.retry or not reviewed or self.worker.busy or self.destination_mode != 'reviewed':
            return
        if (reviewed['adoption_id'] != self.context or reviewed['occurrence_id'] != self.view.selected_task_id()
                or reviewed['arguments'] != self.view.contacts.arguments()):
            self.invalidate_contacts()
            return
        self._request(_handoff, (self.db, self.settings, reviewed, destination, tool, self.profile),
            'handoff', dict(context=self.context, occurrence=reviewed['occurrence_id'],
                            arguments=reviewed['arguments'], review=reviewed))

    def load_destination_progress(self, direction='first'):
        occurrence = self.view.selected_task_id()
        if self.closed or self.committing or self.retry or not self.page or not occurrence:
            return
        if not any(row['occurrence_id'] == occurrence for row in self.page['items']):
            return
        cursors = [None]
        same = self.destination_page and self.destination_page['adoption_id'] == self.context and self.destination_page['occurrence_id'] == occurrence
        if direction == 'next':
            if not same or not self.destination_page.get('next_cursor'): return
            cursors = self.destination_cursors + [self.destination_page['next_cursor']]
        elif direction == 'previous':
            if not same or len(self.destination_cursors)<2: return
            cursors = self.destination_cursors[:-1]
        self._request(_destination_page, (self.db, self.settings, self.context, occurrence,
            cursors[-1], self.profile), 'destination_page', dict(context=self.context, occurrence=occurrence, cursors=cursors))

    def destination_history(self, destination):
        page = self.destination_page
        if self.closed or self.committing or self.retry or not page:
            return
        if (page['adoption_id'] != self.context or page['occurrence_id'] != self.view.selected_task_id()
                or not any(row['destination']['destination_id'] == destination for row in page['items'])):
            return
        self._request(_destination_history, (self.db, self.settings, self.context,
            page['occurrence_id'], destination, self.profile), 'destination_history',
            dict(context=self.context, occurrence=page['occurrence_id'], destination=destination))

    def record_destination(self, index, kind, actor, reason):
        reviewed = self.route_review
        if (self.closed or self.committing or self.retry or self.worker.busy or not reviewed
                or self.destination_mode != 'reviewed' or type(index) is not int
                or not 0 <= index < len(self.destination_matches)):
            return
        match = self.destination_matches[index]
        if (reviewed['adoption_id'] != self.context or reviewed['occurrence_id'] != self.view.selected_task_id()
                or reviewed['arguments'] != self.view.contacts.arguments()
                or match.get('profile_identity') != self.profile or match.get('epoch_key') != reviewed['source_digest']
                or not match.get('destination_id') or match.get('current_epoch') is not True
                or kind not in ('prepared', 'performed') or match.get('kind') == 'performed'
                or (match.get('kind') == 'prepared' and kind != 'performed') or not self._fields(actor, reason)):
            return
        actor, reason = actor.strip(), reason.strip()
        args = (self.db, self.settings, deepcopy(reviewed), index, kind, str(uuid.uuid4()), actor, reason, match['revision'])
        self._write('destination', _record_destination, args, dict(context=self.context,
            occurrence=reviewed['occurrence_id'], label='destination '+kind, actor=actor, reason=reason,
            mode='reviewed', arguments=deepcopy(reviewed['arguments']), profile_identity=deepcopy(self.profile)))

    def complete_destination(self, destination, actor, reason):
        page = self.destination_page
        if self.closed or self.committing or self.retry or self.worker.busy or not page:
            return
        if (page['adoption_id'] != self.context or page['occurrence_id'] != self.view.selected_task_id()
                or page['profile_identity'] != self.profile):
            return
        row = next((x for x in page['items'] if x['destination']['destination_id'] == destination), None)
        if not row or row.get('kind') != 'prepared' or row.get('current_epoch') is not True or not self._fields(actor, reason):
            return
        actor, reason = actor.strip(), reason.strip()
        args = (self.db, self.settings, self.context, page['occurrence_id'], destination,
            str(uuid.uuid4()), actor, reason, row['revision'], deepcopy(self.profile))
        self._write('destination', _complete_destination, args, dict(context=self.context,
            occurrence=page['occurrence_id'], label='destination performed', actor=actor, reason=reason, mode='recorded', profile_identity=deepcopy(self.profile)))

    def register(self, actor, reason):
        if self.retry or not self.review or self.context != self.view.selected_context_id():
            return
        kind, args = self.view.registration_args()
        if self.review['adoption_id'] != self.context or self.review['arguments'] != args or self.review['kind'] != kind:
            self._clear_review()
            return
        if not self._fields(actor, reason):
            return
        actor, reason = actor.strip(), reason.strip()
        self._write('registration', _register, (self.db, self.settings, deepcopy(self.review),
                    str(uuid.uuid4()), actor, reason), dict(context=self.context,
                    label=str(self.contexts[self.context]['name']) + ' reminder registration', actor=actor, reason=reason))

    def _fields(self, actor, reason):
        valid = (isinstance(actor, str) and actor.strip() and actor.isprintable() and len(actor) <= 512
                 and isinstance(reason, str) and reason.strip() and len(reason) <= 4000)
        if not valid:
            self.view.set_status('Enter the operator and a reason before recording work.')
        return bool(valid)


def open_work(parent, *, db_path=None, settings_db_path=None, preferred_entry=None,
              preferred_procedure=None, return_to_library=None):
    """One owned asynchronous window, preserving the original editor and timer."""
    from freqinout.gui.sop_work_view import SOPWorkView
    existing = getattr(parent, '_sop_work_dialog', None)
    if existing is not None:
        try:
            if not existing._sop_work_controller.closed:
                resume = getattr(existing, '_resume_sop_work', None)
                if callable(resume):
                    resume()
                else:
                    existing.show()
                existing.raise_(); existing.activateWindow()
                return existing
        except RuntimeError:
            pass
    db = db_path if db_path is not None else parent.manager.db_path
    settings = settings_db_path if settings_db_path is not None else parent.settings.db_path
    view = SOPWorkView(parent)
    flow = SOPWorkflow(view, db, settings, preferred_entry=preferred_entry, preferred_procedure=preferred_procedure)
    view._sop_work_controller = flow
    host = parent
    for _ in range(16):
        if callable(getattr(host, 'open_sop_compose', None)):
            view._open_sop_compose = lambda intent, owner=host: owner.open_sop_compose(view, intent)
            break
        host = host.parent() if host is not None else None
        if host is None:
            break
    parent._sop_work_dialog = view
    timer = getattr(parent, '_realtime_conflict_timer', None)
    timer_active = bool(timer is not None and timer.isActive())
    remaining = timer.remainingTime() if timer_active else -1
    if timer is not None:
        timer.stop()
    prior = getattr(parent, '_suppress_realtime_conflict_checks', False)
    parent._suppress_realtime_conflict_checks = True
    returning = False

    def go_to_library():
        nonlocal returning
        if flow.committing:
            return
        returning = True
        QDialog.reject(view)  # View already obtained its one discard decision.

    def finished(*_):
        flow.close()
        if getattr(parent, '_sop_work_dialog', None) is view:
            parent._sop_work_dialog = None
            parent._suppress_realtime_conflict_checks = prior
            if timer_active and timer is not None:
                try:
                    timer.start(max(0, remaining))
                except RuntimeError:
                    pass
        view.deleteLater()
        if returning and return_to_library is not None:
            QTimer.singleShot(0, parent, return_to_library)

    view.return_to_library_requested.connect(go_to_library)
    view.finished.connect(finished)
    view.setWindowModality(Qt.WindowModal)
    view.open()
    flow.open()
    return view
