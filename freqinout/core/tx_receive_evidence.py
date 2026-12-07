"""Interpret a qualified native receive lifecycle without guessing from silence."""

from dataclasses import dataclass
from enum import Enum
import math


class ReceivePhase(Enum):
    IDLE = "idle"
    ACTIVE = "active"
    INTERRUPTED = "interrupted"
    COMPLETE = "complete"
    DISCARDED = "discarded"


@dataclass(frozen=True)
class ReceiveSnapshot:
    session: object
    exchange_id: str
    phase: ReceivePhase
    observed_at: float


class ReceiveLifecycle:
    """Retain the exact open exchange until its source confirms termination."""

    def __init__(self) -> None:
        self._open: tuple[object, str] | None = None
        self._observed_at = float("-inf")

    @property
    def has_open_receive(self) -> bool:
        return self._open is not None

    def observe(self, sample: ReceiveSnapshot | None, *, now: float, max_age: float) -> str | None:
        """Return an active exchange ID, empty for verified idle, or None for unknown."""
        if (not isinstance(sample, ReceiveSnapshot) or sample.session is None
                or type(sample.exchange_id) is not str or not isinstance(sample.phase, ReceivePhase)
                or type(sample.observed_at) not in (int, float) or not math.isfinite(sample.observed_at)
                or not 0 <= now - sample.observed_at < max_age
                or sample.observed_at <= self._observed_at):
            return None
        self._observed_at = sample.observed_at
        opened = self._open
        if sample.phase is ReceivePhase.IDLE:
            return "" if not sample.exchange_id and opened is None else None
        if not sample.exchange_id:
            return None
        matches = opened is not None and sample.session is opened[0] and sample.exchange_id == opened[1]
        if sample.phase is ReceivePhase.ACTIVE and (opened is None or matches):
            self._open = (sample.session, sample.exchange_id)
            return sample.exchange_id
        # Decoder interruption leaves ownership with the original exchange.
        if sample.phase in {ReceivePhase.COMPLETE, ReceivePhase.DISCARDED} and matches:
            self._open = None
            return ""
        return None


@dataclass(frozen=True)
class ReceiveBatch:
    session: object
    observed_at: float
    active: frozenset[str]
    terminal: frozenset[str]
    known: bool
    process_session: object | None = None
    detail: str = ""
    terminal_confirmed: bool = False
    active_confirmed: bool = False
    confirmed_active: frozenset[str] | None = None
    completed: frozenset[str] = frozenset()
    channel_busy: bool = False


class ReceiveBatchLifecycle:
    """Keep each observed native assembly until its own terminal record."""

    def __init__(self) -> None:
        self._session: object | None = None
        self._process_session: object | None = None
        self._observed_at = float("-inf")
        self._open: frozenset[str] = frozenset()
        self.confirmed_activity: frozenset[str] = frozenset()

    @property
    def has_open_receive(self) -> bool:
        return bool(self._open)

    def observe(self, batch: ReceiveBatch | None, *, now: float, max_age: float) -> frozenset[str] | None:
        self.confirmed_activity = frozenset()
        if (batch is None or batch.session is None
                or not 0 <= now - batch.observed_at < max_age
                or batch.observed_at <= self._observed_at):
            return None
        if self._open and (batch.session is not self._session
                           or batch.process_session != self._process_session):
            if self._process_session is None or batch.process_session is None:
                return None
            if batch.process_session != self._process_session:
                if not batch.known or batch.active:
                    return None
                # A verified idle snapshot from a new native process proves
                # the old in-memory receive cannot continue in that process.
                self._open = frozenset()
        self._session = batch.session
        self._process_session = batch.process_session
        self._observed_at = batch.observed_at
        if batch.active_confirmed:
            self.confirmed_activity = (batch.active if batch.confirmed_active is None
                                       else batch.active & batch.confirmed_active)
        # A verified file terminal can close its own assembly even when
        # station-wide idle is unavailable.
        terminal = batch.terminal if batch.known or batch.terminal_confirmed else frozenset()
        missing = self._open - terminal - batch.active
        self._open = missing | batch.active
        return self._open if batch.known and not missing else None
