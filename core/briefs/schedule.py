"""When a brief rings: recurrence, calling windows and retry delays (ARCHITECTURE §5.5).

Pure functions on aware datetimes. A recurrence is a wall-clock rule in the
brief's zone: "07:00 every day" stays 07:00 when the clocks change. A time that
a change skips rings at the moment the clocks jump past it; one that comes
twice rings the first time.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrule, rrulestr

from core.briefs.contract import RetryPolicy

#: A rule with no occurrence in this long has none (31 February, say).
HORIZON = timedelta(days=5 * 366)
#: Occurrences are counted from the start, so it may not be in the distant past.
MAX_START_AGE = timedelta(days=5 * 366)

_LINE = re.compile(r"(?:RRULE:)?([A-Z]+=[A-Z0-9,+\-]+(?:;[A-Z]+=[A-Z0-9,+\-]+)*)", re.IGNORECASE)
_UNTIL = re.compile(r"(\d{8})(?:T(\d{6})(Z?))?", re.IGNORECASE)
_FREQUENCIES = {"HOURLY", "DAILY", "WEEKLY", "MONTHLY", "YEARLY"}


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(f"unknown time zone {name!r}") from exc


def _parse(recurrence: str, start: datetime, zone: ZoneInfo) -> tuple[rrule, int | None, datetime | None]:
    """The rule without its limits, its COUNT, and its UNTIL in local time."""
    line = _LINE.fullmatch(recurrence.strip())
    if line is None:
        raise ValueError("recurrence must be one RRULE line, e.g. FREQ=WEEKLY;BYDAY=MO,WE")
    parts = dict(part.split("=", 1) for part in line[1].upper().split(";"))
    if parts.get("FREQ") not in _FREQUENCIES or "BYSECOND" in parts:
        raise ValueError("recurrence must be HOURLY, DAILY, WEEKLY, MONTHLY or YEARLY")

    until = None
    if limit := parts.pop("UNTIL", None):
        found = _UNTIL.fullmatch(limit)
        if found is None:
            raise ValueError(f"cannot read UNTIL={limit}")
        until = datetime.strptime(found[1] + (found[2] or "235959"), "%Y%m%d%H%M%S")
        if found[3]:
            until = until.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
    count = int(parts.pop("COUNT")) if parts.get("COUNT", "").isdigit() else None
    rule = rrulestr(
        ";".join(f"{name}={value}" for name, value in parts.items()),
        dtstart=start.astimezone(zone).replace(tzinfo=None),
    )
    if not isinstance(rule, rrule):
        raise ValueError("recurrence must be a single rule")
    return rule, count, until


def next_occurrence(
    recurrence: str, *, start: datetime, tz: str, after: datetime | None = None
) -> datetime | None:
    """The first occurrence later than ``after`` (or the first of all), in UTC.

    ``start`` is the rule's DTSTART: it fixes the time of day and where COUNT
    begins. None: there is none left. Raises ValueError for a rule that cannot
    be read, so this also validates one.
    """
    zone = _zone(tz)
    rule, count, until = _parse(recurrence, start, zone)
    since = max(after, start) if after else start
    if since - start > MAX_START_AGE:
        raise ValueError("the recurrence started too long ago; give it a new start")
    limit = (since + HORIZON).astimezone(zone).replace(tzinfo=None)
    for number, local in enumerate(rule.replace(until=min(limit, until) if until else limit)):
        if count is not None and number >= count:
            return None
        at = local.replace(tzinfo=zone).astimezone(timezone.utc)
        if after is None or at > after:
            return at
    return None


def into_window(at: datetime, start: time, end: time, tz: str) -> datetime:
    """``at``, or the next time the window opens. ``end < start`` spans midnight."""
    local = at.astimezone(_zone(tz))
    now = local.time()
    inside = start <= now < end if start < end else (now >= start or now < end)
    if start == end or inside:
        return at
    opens = local.replace(hour=start.hour, minute=start.minute, second=start.second, microsecond=0, fold=0)
    if now >= start:
        opens += timedelta(days=1)
    return opens.astimezone(timezone.utc)


def parse_window(text: str) -> tuple[time, time]:
    """``"09:00-21:00"``."""
    start, _, end = text.partition("-")
    return time.fromisoformat(start.strip()), time.fromisoformat(end.strip())


def retry_delay(policy: RetryPolicy, attempts_made: int) -> timedelta:
    """How long after attempt number ``attempts_made`` to try again."""
    steps = policy.backoff_s or RetryPolicy().backoff_s
    return timedelta(seconds=max(steps[min(attempts_made, len(steps)) - 1], 0))


__all__ = ["into_window", "next_occurrence", "parse_window", "retry_delay"]
