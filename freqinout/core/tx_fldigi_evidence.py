"""Read scoped FLDigi receive evidence for station TX coordination."""

import time
from collections import deque
from threading import Lock
from xmlrpc.client import Error

from freqinout.core.tx_flamp_evidence import FlampReceiveEvidence
from freqinout.core.tx_receive_evidence import ReceiveBatch, ReceiveBatchLifecycle


_QUALIFIED_IDLE_MODES = ("BPSK125", "Cont-4/250", "MFSK32")


def _identifier(value):
    return (isinstance(value, str) and 0 < len(value) <= 96 and value.isascii()
            and value.replace("-", "").replace("_", "").isalnum())


class FldigiReceiveReader:
    """Translate native process, decoder stream and file identities without inferring idle."""

    def __init__(self, read, *, flamp_configured, read_flamp=None):
        self._read = read
        self._flamp_configured = flamp_configured
        self._read_flamp = read_flamp
        self._handoff = FlampReceiveEvidence()
        self._native_session = None
        self._session = None

    def __call__(self) -> ReceiveBatch | None:
        started = time.monotonic()
        try:
            state = self._read()
        except (OSError, RuntimeError, Error):
            return None
        if (not isinstance(state, dict) or type(state.get("schema")) is not int or state["schema"] != 1
                or not _identifier(state.get("session")) or not _identifier(state.get("stream"))
                or type(state.get("station_idle")) is not bool or type(state.get("known")) is not bool
                or type(state.get("flamp_pending")) is not bool or not isinstance(state.get("flamp"), list)):
            return None
        if state["session"] != self._native_session:
            self._native_session = state["session"]
            self._session = object()
        active = self._records(state.get("active"), {"active"}, state["stream"])
        terminal = self._records(state.get("terminal"), {"complete", "discarded", "interrupted"})
        if active is None or terminal is None or active & terminal:
            return None
        positive = active if state["known"] else frozenset()
        companion_detail = "FLAmp receive coverage is unavailable"
        companion = None
        wrap_complete = self._records(
            [record for record in state["terminal"] if record["phase"] == "complete"], {"complete"}
        )
        completed = frozenset()
        if self._read_flamp is not None:
            companion, reason = self._read_flamp(state)
            # A second native read closes the RPC-to-file sampling window.
            # Require the same decoder scope and actual socket membership.
            if companion is not None:
                try:
                    final = self._read()
                except (OSError, RuntimeError, Error):
                    final = None
                fields = ("pid", "session", "stream", "arq_links", "flamp_continuous",
                          "flamp_epoch", "flamp", "flamp_pending", "file_input_quiet",
                          "idle_veto", "preheader", "preheader_mode", "preheader_carrier",
                          "preheader_bandwidth", "preheader_sample_rate", "active", "terminal")
                if (not isinstance(final, dict)
                        or any(final.get(key) != state.get(key) for key in fields)):
                    companion = None
                    reason = "FLDigi receive or ARQ telemetry changed during sampling"
            present, completed = self._handoff.observe(state, companion, started)
            active |= present
            positive |= present
            terminal |= completed
            companion_detail = reason or (
                "Waiting for verified FLDigi and FLAmp receive clearance"
                if companion is not None and "parser_idle" in companion
                else "FLAmp station-wide receive clearance is unqualified"
            )
        file_paths_covered = (not self._flamp_configured and not state["flamp_pending"]
                              and not state["flamp"])
        mode = state.get("preheader_mode")
        mode_qualified = mode in _QUALIFIED_IDLE_MODES
        idle = (state["station_idle"] and state.get("idle_veto") is False
                and not active and state.get("preheader") == "quiet"
                and state.get("flamp_continuous") is True)
        # A parsed, native-identified WRAP is positive evidence in any mode
        # that the native observer actually supports. Idle is a separate
        # qualification and must not inherit that positive evidence.
        known = file_paths_covered and ((mode_qualified and idle) or bool(active and state["known"]))
        if self._flamp_configured:
            # All records left in the decoder must have their own matching
            # companion terminal. The companion parser separately proves its
            # input is drained, including data still waiting in its queue.
            known = bool(
                companion is not None and companion.get("parser_idle") is True
                and companion.get("active") == [] and not active
                and mode_qualified and state.get("file_input_quiet") is True
                and state.get("idle_veto") is False and state.get("preheader") == "quiet"
                and state.get("flamp_continuous") is True and not state["flamp_pending"]
                and (not state["flamp"] or self._handoff.decoder_records_complete(state["flamp"], completed))
            )
            detail = "" if known else companion_detail
        elif state["flamp_pending"] or state["flamp"]:
            detail = "FLAmp receive completion is unconfirmed"
        elif not mode_qualified and not known:
            detail = f"FLDigi receive clearance is unqualified for {mode or 'the current mode'}"
        elif not known:
            detail = "Waiting for FLDigi receive clearance"
        else:
            detail = ""
        return ReceiveBatch(self._session, started, active, terminal, known,
                            process_session=self._session, detail=detail,
                            active_confirmed=bool(positive), confirmed_active=positive,
                            terminal_confirmed=bool(terminal), completed=wrap_complete | completed,
                            channel_busy=state.get("preheader") == "activity")

    @staticmethod
    def _records(records, phases, stream=None):
        if not isinstance(records, list) or len(records) > 64:
            return None
        seen = set()
        accepted = set()
        for record in records:
            if (not isinstance(record, dict) or not _identifier(record.get("id"))
                    or not _identifier(record.get("stream")) or record.get("phase") not in phases
                    or (stream is not None and record["stream"] != stream)):
                return None
            key = (record["stream"], record["id"])
            if key in seen:
                return None
            seen.add(key)
            if record["phase"] != "interrupted":
                accepted.add(f"{key[0]}:{key[1]}")
        return frozenset(accepted)


def radio_fldigi_receive_reader(radio_id, client, profile, flamp_launch=None):
    """Use only the interfaces in released FLDigi; FLAmp's input stays untouched."""
    from freqinout.core.fldigi_activity import StockFldigiReceiveReader
    minutes = int(profile.get("fldigi_quiet_minutes") or 5)
    return StockFldigiReceiveReader(client, quiet_seconds=(minutes if minutes in (5, 10, 15) else 5) * 60)


class FldigiTrafficMonitor:
    """Track completed files separately from decoder activity and discard events."""

    def __init__(self, reader):
        self._reader = reader
        self._read_lock = Lock()
        self._lock = Lock()
        self._lifecycle = ReceiveBatchLifecycle()
        self._session = None
        self._seen_complete = deque(maxlen=128)
        self._observed_at = float("-inf")
        self._pending = None
        self._quiet_since = float("-inf")
        self._last_channel = float("-inf")
        self._last_idle = float("-inf")
        self._channel_busy = False
        self._retry_at = 0.0
        self._standard = bool(getattr(reader, "standard_activity", False))
        self._target = None
        self._target_intent = None
        self._modem_seen = None
        self._mode_changed_at = float("-inf")
        self._cp_change = None

    def set_target(self, mode, offset, *, intent=None):
        """Publish the current scheduled target from cached data; no app I/O."""
        from freqinout.core.fldigi_activity import modem_identity
        target = (modem_identity(mode) if mode else None, offset)
        with self._lock:
            initial_target = self._target is None
            target_changed = self._target is not None and self._target != target
            intent_changed = (intent is not None and self._target_intent is not None
                              and self._target_intent != intent)
            if target_changed or intent_changed:
                # A new schedule belongs to normal schedule application, not
                # an old modem-only return. Keep observed quiet/TX/RX timing.
                self._pending = None
                self._cp_change = None
            self._target = target
            if intent is not None:
                self._target_intent = intent
            if self._modem_seen is not None and self._matches_target(self._modem_seen):
                self._pending = None
            elif initial_target and self._standard:
                # Status polling can precede the first schedule publication.
                # Reobserve a pre-existing mismatch with a known target so its
                # quiet window is armed instead of waiting for another change.
                self._modem_seen = None

    def begin_cp_change(self, mode, offset):
        """Fence only CP's own expected intermediate modem/offset combinations."""
        if not self._standard:
            return None
        from freqinout.core.fldigi_activity import modem_identity
        with self._lock:
            token = object()
            observed = self._modem_seen or (mode, offset)
            modes = {modem_identity(observed[0]), modem_identity(mode or observed[0])}
            offsets = {observed[1], offset if offset is not None else observed[1]}
            self._cp_change = (token, modes, offsets)
            return token

    def end_cp_change(self, token, succeeded):
        if token is None:
            return
        with self._lock:
            if self._cp_change is not None and self._cp_change[0] is token:
                self._cp_change = None
                self._pending = None
                self._mode_changed_at = float("-inf")
                if not succeeded:
                    self._modem_seen = None  # Partial writes need a fresh quiet interval.

    def _matches_target(self, modem):
        from freqinout.core.fldigi_activity import modem_identity
        return self._target is not None and all(
            wanted is None or current == wanted
            for current, wanted in zip((modem_identity(modem[0]), modem[1]), self._target))

    def _observe_standard(self, batch, modem, now):
        if (batch is None or not batch.known or not 0 <= now - batch.observed_at < 12
                or modem is None):
            self._last_idle = float("-inf")
            self._session = None
            self._modem_seen = None
            self._pending = None
            return
        if batch.observed_at <= self._observed_at:
            return
        self._observed_at = batch.observed_at
        reset = batch.session is not self._session
        self._session = batch.session
        self._quiet_since = max(self._reader.last_activity, self._reader.last_tx)
        from freqinout.core.fldigi_activity import modem_identity
        owned_intermediate = (self._cp_change is not None
                              and modem_identity(modem[0]) in self._cp_change[1]
                              and modem[1] in self._cp_change[2])
        if self._target is not None and not owned_intermediate:
            if self._matches_target(modem):
                self._pending = None
            elif reset or modem != self._modem_seen:
                self._pending = (modem, now)
                self._mode_changed_at = now
        self._modem_seen = modem
        self._channel_busy = bool(batch.active) or self._reader.trx != "RX"
        self._last_channel = now if self._channel_busy else float("-inf")
        self._last_idle = now if not self._channel_busy else float("-inf")

    def sample(self, modem, *, now=time.monotonic, force=False):
        """Worker only. UI callers only read cached traffic state."""
        if not self._read_lock.acquire(blocking=False):
            return False
        try:
            if not force and now() < self._retry_at:
                return False
            batch = self._reader()
            if self._standard:
                modem = self._reader.modem
            elif callable(modem):
                with self._lock:
                    needs_modem = (batch is not None and batch.session is self._session
                                   and bool(batch.completed.difference(self._seen_complete)))
                modem = modem() if needs_modem else None
            self._retry_at = now() + 30 if batch is None else 0.0
            self.observe(batch, modem, now=now())
            return batch is not None
        finally:
            self._read_lock.release()

    def observe(self, batch, modem, *, now):
        with self._lock:
            if self._standard:
                self._observe_standard(batch, modem, now)
                return
            if batch is None or not 0 <= now - batch.observed_at < 12.0:
                self._last_idle = float("-inf")
                return
            if batch.observed_at <= self._observed_at:
                return
            self._observed_at = batch.observed_at
            active = self._lifecycle.observe(batch, now=now, max_age=12.0)
            if batch.session is not self._session:
                self._session = batch.session
                self._seen_complete.clear()
                self._seen_complete.extend(batch.completed)
                self._pending = None
                self._quiet_since = float("-inf")
            else:
                completed = batch.completed.difference(self._seen_complete)
                self._seen_complete.extend(completed)
                if completed:
                    self._pending = (modem, now) if modem is not None else None
                    self._quiet_since = now
                elif (self._pending is not None and active == frozenset() and not batch.channel_busy
                      and modem is not None and self._pending[0] != modem):
                    # A newer operator or RxID selection supersedes the restore.
                    self._pending = None
            self._channel_busy = batch.channel_busy
            if batch.channel_busy:
                self._last_channel = now
            if self._pending is not None and (batch.channel_busy or self._lifecycle.has_open_receive):
                self._quiet_since = now
            self._last_idle = now if active == frozenset() and not batch.channel_busy else float("-inf")

    def _holding(self, now, quiet_seconds):
        if self._standard:
            return (self._channel_busy and 0 <= now - self._last_channel < 12
                    or 0 <= now - self._quiet_since < quiet_seconds
                    or 0 <= now - self._mode_changed_at < quiet_seconds)
        return (self._lifecycle.has_open_receive
                or self._channel_busy and 0 <= now - self._last_channel < 12
                or 0 <= now - self._quiet_since < quiet_seconds)

    def holding(self, now, quiet_seconds):
        with self._lock:
            return self._holding(now, quiet_seconds)

    def restore_candidate(self, now, quiet_seconds):
        with self._lock:
            if not self._holding(now, quiet_seconds) and 0 <= now - self._last_idle < 12:
                return self._pending
            return None

    def diagnostic_snapshot(self, now, quiet_seconds):
        """Cached timing metadata only: no RX contents, sockets or disk reads."""
        with self._lock:
            known = self._session is not None and 0 <= now - self._observed_at < 12
            anchor = max(self._quiet_since, self._mode_changed_at)
            elapsed = max(0.0, now - anchor) if anchor != float("-inf") else None
            return {
                "observation_ready": known,
                "observed_modem": self._modem_seen,
                "scheduled_modem": self._target,
                "return_pending": self._pending is not None,
                "quiet_seconds": quiet_seconds,
                "quiet_elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
                "holding": self._holding(now, quiet_seconds),
                "read_error": getattr(self._reader, "last_error", ""),
            }

    def finish_restore(self, candidate):
        with self._lock:
            if self._pending == candidate:
                self._pending = None

    def restore_readback_failed(self):
        """An accepted write is not completion: reobserve and arm fresh quiet."""
        with self._lock:
            self._modem_seen = None
            self._pending = None
            self._mode_changed_at = float("-inf")
            self._last_idle = float("-inf")

    def observation_ready(self, now):
        """A failed standard read is unknown even when cached activity expired."""
        with self._lock:
            return (not self._standard or self._session is not None
                    and 0 <= now - self._observed_at < 12)

    def pane_activity_evidence(self, now):
        """Separate observed progress from the quiet hold used at dispatch."""
        with self._lock:
            if not self._standard:
                return None
            known = self._session is not None and 0 <= now - self._observed_at < 12
            return (self._session, known, self._observed_at, self._quiet_since,
                    self._reader.trx != "RX")

    def pane_clear_evidence(self, now, quiet_seconds):
        """Memory-only read of verified idle and the current native session."""
        with self._lock:
            clear = (self._session is not None and not self._holding(now, quiet_seconds)
                     and 0 <= now - self._last_idle < 12)
            return self._session, clear, self._observed_at
