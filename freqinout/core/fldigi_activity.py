"""Bounded, non-consuming activity observations from released FLDigi APIs.

This observes decoded bytes, not FLMsg/FLAmp's internal accepted-block state.
An incomplete file never owns a permanent receive reservation.
"""
from __future__ import annotations

import re
import time
from threading import Lock

from freqinout.core.tx_receive_evidence import ReceiveBatch
from freqinout.radio_interface.fldigi_status import FldigiLogStatusClient


def modem_identity(mode):
    value = re.sub(r'[^A-Z0-9]', '', str(mode or '').upper())
    return value.replace('CONTESTIA', 'CONT')


def changed_tail_bytes(previous: bytes, current: bytes) -> bytes:
    """Extract new suffix/changed span from a bounded rolling or edited tail.

    Length alone cannot distinguish a capped widget from silence. Longest
    suffix/prefix overlap handles scrolling; shared ends avoid replaying an old
    frame when a single noise character changes in place. Work is O(tail size).
    """
    prefix = 0
    for a, b in zip(previous, current):
        if a != b:
            break
        prefix += 1
    suffix = 0
    for a, b in zip(reversed(previous[prefix:]), reversed(current[prefix:])):
        if a != b:
            break
        suffix += 1
    sequence = list(current) + [256] + list(previous)
    failure = [0] * len(sequence)
    for i in range(1, len(sequence)):
        j = failure[i - 1]
        while j and sequence[i] != sequence[j]:
            j = failure[j - 1]
        if sequence[i] == sequence[j]:
            j += 1
        failure[i] = j
    overlap = failure[-1] if failure else 0
    if overlap > prefix:
        return current[overlap:]
    return current[prefix:len(current) - suffix if suffix else None]


class StockFldigiReceiveReader:
    """Worker-owned sampling; all sockets belong to the supplied client.

    The session token denotes CP's continuous observation epoch, not a native
    process ID. Quiet expiry is an activity boundary, not file completion.
    """
    standard_activity = True

    def __init__(self, client, *, quiet_seconds=300, clock=time.monotonic):
        self.client = client
        self.quiet_seconds = max(1.0, float(quiet_seconds))
        self.clock = clock
        self._lock = Lock()
        self._classifier = FldigiLogStatusClient(settings={})
        self._session = object()
        self._last = None
        self._sample_at = None
        self._last_activity = float('-inf')
        self._last_tx = float('-inf')
        self._failed = False
        self._active = False
        self._reported_active = False
        self._pending_text = b""
        self._protocol_tail = b""
        self._amp_remaining = 0
        self.modem = None
        self.trx = None
        self.sample_count = 0
        self.activity_count = 0
        self.bytes_observed = 0
        self.last_error = ""

    def _protocol_progress(self, new):
        """Recognize bounded AMP framing and bytes within its announced body.

        This is wire progress only, not CRC validation or FLAmp acceptance. A
        missing body does not hold anything without newly observed bytes.
        """
        data = self._protocol_tail + new
        self._protocol_tail = b""
        progress = False
        while data:
            if self._amp_remaining:
                count = min(len(data), self._amp_remaining)
                self._amp_remaining -= count
                data = data[count:]
                progress = True
                continue
            header = re.search(rb"<(?:PROG|FILE|ID|SIZE|DATA|CNTL)\s+(\d{1,5})\s+[0-9A-Fa-f]{4}>", data)
            if header is None:
                self._protocol_tail = data[-96:]
                break
            amount = int(header.group(1))
            data = data[header.end():]
            if amount > 16384:
                continue
            self._amp_remaining = amount
            progress = True
        return progress

    def __call__(self):
        with self._lock:
            return self._sample()

    def _sample(self):
        try:
            snapshot = self.client.get_fldigi_activity_checked()
            now = self.clock()
            length, tail = snapshot['length'], snapshot['tail']
            mode, offset, trx = snapshot['mode'], snapshot['offset'], snapshot['trx']
            if (type(length) is not int or length < 0 or not isinstance(tail, bytes)
                    or len(tail) > 16384 or not isinstance(mode, str) or not mode
                    or type(offset) is not int or trx not in {'RX', 'TX', 'OTHER'}):
                raise ValueError('Invalid standard FLDigi observation')
        except Exception as exc:
            self._failed = True
            self.modem = self.trx = None
            # RPC fault text can contain arbitrary peer data, including RX text.
            self.last_error = type(exc).__name__
            return None
        self.last_error = ""
        previous = self._last
        discontinuity = (self._failed or (self._sample_at is not None
                         and not 0 <= now - self._sample_at <= 30))
        if discontinuity:
            self._session = object()
            # Preserve uncertainty after an established observation epoch.
            # Initial connection failures have no prior traffic evidence: the
            # first valid snapshot is a baseline, just as on normal startup.
            if self._sample_at is not None:
                self._last_activity = now
            previous = None
            self._pending_text = b""
            self._protocol_tail = b""
            self._amp_remaining = 0
        self._failed = False
        self._sample_at = now
        self.modem, self.trx = (mode.strip().upper(), offset), trx
        changed = previous is not None and (length, tail) != previous
        credible = False
        if changed:
            delta = length - previous[0]
            # Truncation can coincide with new reception. Classify the bounded
            # replacement tail once; do not silently miss fresh framing.
            new = (tail[-min(delta, len(tail)):] if delta > 0 else
                   changed_tail_bytes(previous[1], tail) if delta == 0 else tail)
            if delta < 0:
                self._pending_text = b""
                self._protocol_tail = b""
                self._amp_remaining = 0
            # Protocol headers and words often cross polls. Accumulate only new
            # bytes, never historical pane text, and consume this evidence once.
            self._pending_text = (self._pending_text + new)[-4096:]
            text = self._pending_text.decode('utf-8', errors='replace')
            valid, reason, _noise = self._classifier._classify_payload_with_gibberish(text)
            # Mode notices are not incoming traffic. No file contents are logged.
            # A native mode notice is UI text, including when an old truncated
            # AMP body still has bytes missing. It must not renew that body or
            # block CP between its own mode and offset writes.
            protocol = self._protocol_progress(new) if reason != 'mode_change' else False
            credible = bool(protocol or valid and reason != 'mode_change')
            if reason == 'mode_change':
                self._pending_text = b""
            self.bytes_observed += len(new)
        if credible:
            self._pending_text = b""
            self._last_activity = now
            self.activity_count += 1
        if trx != 'RX':
            self._last_tx = now
        self._last = (length, tail)
        self.sample_count += 1
        active = 0 <= now - self._last_activity < self.quiet_seconds
        self._active = active
        self._reported_active = self._reported_active or active
        terminal = self._reported_active and not active
        identity = 'decoded-activity'
        return ReceiveBatch(
            self._session, now, frozenset({identity}) if active else frozenset(),
            frozenset({identity}) if terminal else frozenset(), True,
            process_session=self._session,
            detail='Standard FLDigi decoded activity; file acceptance is unverified',
            active_confirmed=active, confirmed_active=frozenset({identity}) if active else frozenset(),
            terminal_confirmed=terminal,
            channel_busy=credible,
        )

    @property
    def last_activity(self):
        return self._last_activity

    @property
    def last_tx(self):
        return self._last_tx
