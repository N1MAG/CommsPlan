"""Offline operator reference data and explicit civil-time conversion.

Timezone catalog/conversion entry points are for worker use: ZoneInfo may read
installed tzdata. No station configuration or schedule ownership lives here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


@dataclass(frozen=True)
class TimeConversion:
    source: datetime
    target: datetime
    from_zone: str
    to_zone: str

    @property
    def day_difference(self) -> int:
        return (self.target.date() - self.source.date()).days


class AmbiguousWallTime(ValueError):
    def __init__(self, choices: tuple[datetime, ...]):
        super().__init__("This time occurs twice when clocks move back. Choose the earlier or later occurrence.")
        self.choices = choices


def timezone_names() -> tuple[str, ...]:
    """Load once on a worker; callers retain the published list for lookups."""
    return tuple(sorted({name for name in available_timezones() if "/" in name} | {"UTC"}))


def timezone_conversion(wall: datetime, from_zone: str, to_zone: str, *, fold: int | None = None) -> TimeConversion:
    """Convert a naive wall time, rejecting gaps and requiring a fold choice.

    No fixed-offset abbreviation guessing or fallback to another timezone.
    Fold 0/1 means the earlier/later occurrence of a repeated wall time.
    """
    if not isinstance(wall, datetime) or wall.tzinfo is not None:
        raise ValueError("Enter a date and time without an attached timezone.")
    if fold is not None and (type(fold) is not int or fold not in (0, 1)):
        raise ValueError("Choose the earlier or later occurrence.")
    if any(not isinstance(name, str) or (name != "UTC" and "/" not in name)
           for name in (from_zone, to_zone)):
        raise ValueError("Select a full region/city timezone name or UTC, rather than an abbreviation.")
    try:
        source_zone = timezone.utc if from_zone == "UTC" else ZoneInfo(from_zone)
        target_zone = timezone.utc if to_zone == "UTC" else ZoneInfo(to_zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("Select an available timezone by its full region/city name.") from exc
    try:
        candidates = []
        for flag in (0, 1):
            candidate = wall.replace(tzinfo=source_zone, fold=flag)
            instant = candidate.astimezone(timezone.utc)
            if instant.astimezone(source_zone).replace(tzinfo=None) == wall and not any(
                previous.astimezone(timezone.utc) == instant for previous in candidates
            ):
                candidates.append(candidate)
        candidates.sort(key=lambda value: value.astimezone(timezone.utc))
        if not candidates:
            raise ValueError("This local time does not exist because the clocks move forward. Choose a time before or after the clock change.")
        if len(candidates) > 1 and fold is None:
            raise AmbiguousWallTime(tuple(candidates))
        source = candidates[fold if len(candidates) > 1 else 0]
        target = source.astimezone(target_zone)
    except OverflowError as exc:
        raise ValueError("Choose a date within the supported calendar range.") from exc
    return TimeConversion(source, target, from_zone, to_zone)


def utc_offset_text(value: datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        raise ValueError("A timezone-aware date and time is required.")
    seconds = int(offset.total_seconds())
    sign = "+" if seconds >= 0 else "−"
    hours, remainder = divmod(abs(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}" + (f":{seconds:02d}" if seconds else "")


def time_season_text(value: datetime) -> str:
    adjustment = value.dst()
    if adjustment is not None and adjustment < timedelta(0):
        return "Seasonal clock adjustment"
    return "Daylight saving time" if adjustment not in (None, timedelta(0)) else "Standard time"


@dataclass(frozen=True)
class PhoneticEntry:
    letter: str
    word: str
    pronunciation: str


# International radiotelephony code words (ICAO / ITU); pronunciation is a
# readable reference, not a speech engine. Sources are linked in workspace help.
PHONETIC_ALPHABET = tuple(PhoneticEntry(*item) for item in (
    ("A", "Alfa", "AL FAH"), ("B", "Bravo", "BRAH VOH"),
    ("C", "Charlie", "CHAR LEE"), ("D", "Delta", "DELL TAH"),
    ("E", "Echo", "ECK OH"), ("F", "Foxtrot", "FOKS TROT"),
    ("G", "Golf", "GOLF"), ("H", "Hotel", "HOH TELL"),
    ("I", "India", "IN DEE AH"), ("J", "Juliett", "JEW LEE ETT"),
    ("K", "Kilo", "KEY LOH"), ("L", "Lima", "LEE MAH"),
    ("M", "Mike", "MIKE"), ("N", "November", "NO VEM BER"),
    ("O", "Oscar", "OSS CAH"), ("P", "Papa", "PAH PAH"),
    ("Q", "Quebec", "KEH BECK"), ("R", "Romeo", "ROW ME OH"),
    ("S", "Sierra", "SEE AIR RAH"), ("T", "Tango", "TANG GO"),
    ("U", "Uniform", "YOU NEE FORM"), ("V", "Victor", "VIK TAH"),
    ("W", "Whiskey", "WISS KEY"), ("X", "X-ray", "ECKS RAY"),
    ("Y", "Yankee", "YANG KEY"), ("Z", "Zulu", "ZOO LOO"),
))
_LETTERS = {entry.letter: entry.word for entry in PHONETIC_ALPHABET}
# Radio clarity aids, FAA/ICAO table 2-4-1. Ordinary ham spelling remains
# the word column; this reference does not impose aviation procedure on users.
RADIO_DIGITS = tuple(PhoneticEntry(*item) for item in (
    ("0", "Zero", "ZE-RO"), ("1", "One", "WUN"), ("2", "Two", "TOO"),
    ("3", "Three", "TREE"), ("4", "Four", "FOW-ER"), ("5", "Five", "FIFE"),
    ("6", "Six", "SIX"), ("7", "Seven", "SEV-EN"), ("8", "Eight", "AIT"),
    ("9", "Nine", "NIN-ER"),
))
_DIGITS = {entry.letter: entry.word for entry in RADIO_DIGITS}
_SEPARATORS = {"/": "Slash", "-": "Hyphen", ".": "Point", "@": "At", ":": "Colon"}
MAX_SPELLING_CHARACTERS = 256


def phonetic_spelling(text: str) -> str:
    """Spell ASCII letters/digits; preserve word boundaries and unknown symbols."""
    if len(text) > MAX_SPELLING_CHARACTERS:
        raise ValueError(f"Use up to {MAX_SPELLING_CHARACTERS} characters.")
    spoken = []
    for character in text:
        if character.isspace():
            spoken.append("/" if character != "\n" else "\n")
        elif character.isascii() and character.isalpha():
            spoken.append(_LETTERS[character.upper()])
        else:
            spoken.append(_DIGITS.get(character, _SEPARATORS.get(character, character)))
    return " · ".join(spoken)


def find_phonetics(query: str) -> tuple[PhoneticEntry, ...]:
    term = query.strip().casefold()
    aliases = {"alpha": "alfa", "juliet": "juliett", "xray": "x-ray"}
    term = aliases.get(term, term)
    if len(term) == 1 and term.isascii() and term.isalpha():
        return tuple(entry for entry in PHONETIC_ALPHABET if entry.letter.casefold() == term)
    return tuple(entry for entry in PHONETIC_ALPHABET if not term or
                 term in (entry.letter.casefold(), entry.word.casefold()) or
                 term in entry.word.casefold())


def find_numeric_pronunciations(query: str) -> tuple[PhoneticEntry, ...]:
    term = query.strip().casefold().replace("-", "").replace(" ", "")
    return tuple(entry for entry in RADIO_DIGITS if term and any(
        term in value.casefold().replace("-", "").replace(" ", "")
        for value in (entry.letter, entry.word, entry.pronunciation)
    ))
