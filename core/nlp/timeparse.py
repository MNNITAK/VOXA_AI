"""Times as people say them in Hindi, English and Hinglish (ARCHITECTURE §11.1 P3).

P3 writes the body. Pure rules: no clock of its own and no model. What the rules
cannot read comes back as None, and the caller may ask a metered model.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ParsedTime:
    #: Aware, in the zone that was asked for, and later than ``now``.
    at: datetime
    #: RFC 5545, for "every day at six".
    recurrence: str | None = None
    #: No time of day was said, or morning and evening are both possible: ask.
    ambiguous: bool = False
    #: The part of the text that was the time, so that the rest is the subject.
    matched: str = ""


def parse_time(text: str, *, now: datetime, timezone: str) -> ParsedTime | None:
    """``kal subah saat baje``, ``in 20 minutes``, ``next Friday 5pm``.

    Between 00:00 and 04:00 in ``timezone``, "kal subah" is the morning that is
    about to come (finding 19).
    """
    raise NotImplementedError


def spoken(at: datetime, *, language: str) -> str:
    """The read-back, always absolute: weekday, date, time, and the zone when it
    is not the user's own."""
    raise NotImplementedError
