"""When a brief rings: recurrence, calling windows and retry delays (ARCHITECTURE §5.5).

Pure functions on aware datetimes. A recurrence is a wall-clock rule in the
brief's zone: "07:00 every day" stays 07:00 when the clocks change. A time that
a change skips rings at the moment the clocks jump past it; one that comes
twice rings the first time.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrule, rrulestr

from core.briefs.contract import RetryPolicy

#: A rule with no occurrence in this long has none (31 February, say).
HORIZON = timedelta(days=5 * 366)
#: Occurrences are counted from the start, so it may not be in the distant past.
MAX_START_AGE = timedelta(days=5 * 366)

_UNTIL = re.compile(r"(\d{8})(?:T(\d{6})(Z?))?", re.ASCII)
_FREQUENCIES = ("HOURLY", "DAILY", "WEEKLY", "MONTHLY", "YEARLY")


def _numbers(low: int, high: int, *, signed: bool = False) -> Callable[[str], bool]:
    """Whether a value is a list of numbers in this range. A sign means "from the end"."""
    one = re.compile(r"-?\d{1,3}" if signed else r"\d{1,3}", re.ASCII)
    return lambda value: all(
        one.fullmatch(n) is not None and low <= abs(int(n)) <= high for n in value.split(",")
    )


def _matches(pattern: str) -> Callable[[str], bool]:
    return lambda value: re.fullmatch(pattern, value, re.ASCII) is not None


_DAY = "(?:MO|TU|WE|TH|FR|SA|SU)"
_NTH_DAY = f"(?:[+-]?[1-5])?{_DAY}"
#: What a rule may say. dateutil never returns for some values it accepts
#: (INTERVAL=0), so nothing reaches it that is not listed here.
_PARTS: dict[str, Callable[[str], bool]] = {
    "FREQ": lambda value: value in _FREQUENCIES,
    "INTERVAL": _matches("0*[1-9][0-9]{0,2}"),
    "COUNT": _matches("0*[1-9][0-9]{0,4}"),
    "UNTIL": lambda value: _UNTIL.fullmatch(value) is not None,
    "WKST": _matches(_DAY),
    "BYMONTH": _numbers(1, 12),
    "BYWEEKNO": _numbers(1, 53, signed=True),
    "BYYEARDAY": _numbers(1, 366, signed=True),
    "BYMONTHDAY": _numbers(1, 31, signed=True),
    "BYDAY": _matches(f"{_NTH_DAY}(?:,{_NTH_DAY})*"),
    "BYHOUR": _numbers(0, 23),
    "BYMINUTE": _numbers(0, 59),
    "BYSETPOS": _numbers(1, 366, signed=True),
}
#: The calendar repeats after this long, weekdays included.
_CYCLE_YEARS, _CYCLE = 400, timedelta(days=146_097)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(f"unknown time zone {name!r}") from exc


def _parse(recurrence: str) -> dict[str, str]:
    """The parts of a rule, every one of them checked."""
    text = recurrence.strip().upper().removeprefix("RRULE:")
    parts: dict[str, str] = {}
    for part in text.split(";"):
        name, _, value = part.partition("=")
        if name not in _PARTS or not _PARTS[name](value) or name in parts:
            raise ValueError("recurrence must be one RRULE line, hourly or slower, e.g. FREQ=WEEKLY;BYDAY=MO,WE")
        parts[name] = value
    if "FREQ" not in parts:
        raise ValueError("recurrence needs a FREQ")
    if parts["FREQ"] not in ("MONTHLY", "YEARLY") and re.search(r"\d", parts.get("BYDAY", "")):
        raise ValueError("a numbered BYDAY needs FREQ=MONTHLY or YEARLY")
    hours = 24 if parts["FREQ"] == "HOURLY" else len(set(parts.get("BYHOUR", "0").split(",")))
    if hours * len(set(parts.get("BYMINUTE", "0").split(","))) > 24:
        raise ValueError("a recurrence may ring at most 24 times a day")
    return parts


def _until(text: str, zone: ZoneInfo) -> datetime:
    """UNTIL in local time. A day alone counts whole."""
    found = _UNTIL.fullmatch(text)
    assert found is not None
    until = datetime.strptime(found[1] + (found[2] or "235959"), "%Y%m%d%H%M%S")
    if found[3]:
        until = until.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
    return until


def occurrences_after(
    recurrence: str, *, start: datetime, tz: str, after: datetime | None = None, until: datetime | None = None
) -> Iterator[datetime]:
    """The occurrences later than ``after`` (or all), in UTC, until ``until`` or for
    five years. ``start`` is the rule's DTSTART: it fixes the time of day and where
    COUNT begins. Raises ValueError for a rule that cannot be read.

    Ends soon for any rule: it yields 24 a day at most, and one that matches
    nothing is given up within one cycle of the calendar.
    """
    zone = _zone(tz)
    parts = _parse(recurrence)
    since = max(after, start) if after else start
    if since - start > MAX_START_AGE:
        raise ValueError("the recurrence started too long ago; give it a new start")
    last = _until(parts.pop("UNTIL"), zone) if "UNTIL" in parts else None
    count = int(parts.pop("COUNT")) if "COUNT" in parts else None

    first = start.astimezone(zone).replace(tzinfo=None)
    limit = min((until or since + HORIZON).astimezone(zone).replace(tzinfo=None), last or datetime.max)
    # dateutil looks for a match until the year 9999, whatever the limit. Read in
    # the last cycle that fits, that is a few centuries and not eight thousand years.
    shift = _CYCLE * max((9999 - 2 * 6 - first.year) // _CYCLE_YEARS, 0)
    if limit < first:
        return
    rule = rrulestr(
        ";".join(f"{name}={value}" for name, value in parts.items()), dtstart=first + shift
    )
    if not isinstance(rule, rrule):
        raise ValueError("recurrence must be a single rule")
    for number, shifted in enumerate(rule.replace(until=limit + shift)):
        if count is not None and number >= count:
            return
        at = (shifted - shift).replace(tzinfo=zone).astimezone(timezone.utc)
        if after is None or at > after:
            yield at


def next_occurrence(
    recurrence: str, *, start: datetime, tz: str, after: datetime | None = None
) -> datetime | None:
    """The first occurrence later than ``after`` (or the first of all), in UTC.

    None: there is none left. Raises ValueError for a rule that cannot be read,
    so this also validates one.
    """
    return next(occurrences_after(recurrence, start=start, tz=tz, after=after), None)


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


__all__ = ["into_window", "next_occurrence", "occurrences_after", "parse_window", "retry_delay"]
