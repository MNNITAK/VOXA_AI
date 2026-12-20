"""Which time did the caller say? (ARCHITECTURE §7.3)

A model writes the time into a tool call, and may convert it, or invent it: the first
live reminder had the example of the tool's own description in it. So a time only
counts if the caller's own lines hold it, and their words win over the model's.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core.nlp.timeparse import ParsedTime, is_only_a_time, meaning, parse_time

#: Caller lines that are looked at: the request may be a few turns back.
RECENT = 8
#: A time may come in pieces, over this many lines: "tomorrow", "in the evening", "at seven".
PIECES = 4
#: What else than a time of day can be a number of something.
_BARE = frozenset({"number", "half", "quarter", "unit"})  # a length of time is none of these
#: Which half of the day it is. Only these may be the model's.
_HALVES = frozenset({"part", "am", "pm"})
#: "At five" is in the afternoon, unless they say otherwise.
_EARLY = 6
#: "In three minutes" is a whole minute later than the 12:53 that was said with it.
_ROUNDING = timedelta(minutes=1)
#: The time is to be worked out from the one that was said.
_FROM_IT = re.compile(r"\b(before|earlier|prior|pehle|pahle)\b|पहले", re.I)
#: Scripts of India whose words ``timeparse`` does not read: Bengali to Malayalam.
_UNREAD = re.compile(r"[\u0980-\u0d7f]")


def heard_time(when: str, lines: Sequence[str], *, now: datetime, timezone: str) -> ParsedTime | None:
    """The time ``when`` stands for, as the caller said it in ``lines``, oldest first.

    None if they said none, or another one. Then they have to be asked.
    """
    lines = [line for line in lines if line.strip()][-RECENT:]

    def read(text: str) -> ParsedTime | None:
        return parse_time(text, now=now, timezone=timezone)

    model, wrote = read(when), meaning(when)
    said = [meaning(line) for line in lines]
    last = next((i for i in reversed(range(len(lines))) if _is_time(said[i]) or read(lines[i])), None)
    if last is None:
        # In a script we cannot read, the read-back alone has to show a mistake.
        return model if any(_UNREAD.search(line) for line in lines) else None

    first = max(0, last - PIECES + 1)
    readings = [found for i in range(last, first - 1, -1) if (found := read(", ".join(lines[i : last + 1])))]
    readings.sort(key=lambda found: found.ambiguous)
    answered = last > 0 and is_only_a_time(lines[last]) and any(kind == "number" for kind, _ in said[last])
    if readings and readings[0].ambiguous and answered:
        # "5 baje", the answer to "What time?". The read-back says which five it is, so they
        # are not asked once more.
        return _likely(readings, model, wrote, frozenset().union(*said[first : last + 1]))
    if model:
        same = (r for r in readings if abs(r.at - model.at) <= _ROUNDING and r.recurrence == model.recurrence)
        if (found := next(same, None)) is not None:
            return found
    recently = frozenset().union(*said[first : last + 1])
    if model and wrote <= recently:
        # Their words, put together by the model. Unless they have corrected themselves since.
        newest = read(lines[last])
        return None if newest and not newest.ambiguous and not said[last] <= wrote else model
    if wrote & recently or any(_FROM_IT.search(line) for line in lines[first : last + 1]):
        return None
    # Nothing of it was said, so the model made it up: what they did say counts.
    return next((r for r in readings if not r.ambiguous), None)


def heard_minutes(minutes: int | None, lines: Sequence[str], *, now: datetime) -> int | None:
    """In how many minutes, for a call that is put off. None if the caller did not say.

    Raises ``ValueError`` if they said something else than ``minutes``."""
    if minutes is None:
        found = heard_time("", lines, now=now, timezone="UTC")
        if found is None or found.recurrence:
            return None
    else:
        said = [meaning(line) for line in lines if line.strip()]
        if said and said[-1] == {("number", minutes)}:  # "How many minutes?" "Ten."
            return minutes
        found = heard_time(f"in {minutes} minutes", lines, now=now, timezone="UTC")
        if found is None:
            if not any(said):
                return None
            raise ValueError("They said another time.")
    # A length of time is rounded up to a whole minute.
    away = int((found.at - now).total_seconds() // 60)
    return minutes if minutes is not None and 0 <= away - minutes <= 1 else max(1, away)


def was_said(at: datetime, lines: Sequence[str], *, now: datetime, timezone: str) -> bool:
    """Whether the caller has said the time of day of ``at``, which a model has written out.

    Looser than :func:`heard_time`, for a time among many: the day may come from anywhere.
    """
    local = at.astimezone(ZoneInfo(timezone))
    hour, minute = local.hour, local.minute
    lines = [line for line in lines if line.strip()]
    if any(_UNREAD.search(line) for line in lines):
        return True
    for end in range(1, len(lines) + 1):
        for start in range(max(0, end - PIECES), end):
            found = parse_time(", ".join(lines[start:end]), now=now, timezone=timezone)
            if found is None or found.at.minute != minute:
                continue
            if found.at.hour == hour or found.ambiguous and (found.at.hour - hour) % 12 == 0:
                return True
    # "Between three and half past four": no one time, but its numbers were said.
    said = frozenset().union(*map(meaning, lines))
    kinds = {kind for kind, _ in said}
    if not (said & {("number", hour), ("number", hour % 12 or 12)} or hour % 12 == 0 and kinds & {"noon", "midnight"}):
        return False
    if minute == 0 or ("number", minute) in said or ("plus", minute) in said:
        return True
    return minute == 30 and "half" in kinds or minute == 15 and "quarter" in kinds


def _likely(
    readings: list[ParsedTime], model: ParsedTime | None, wrote: frozenset[tuple[str, object]],
    said: frozenset[tuple[str, object]],
) -> ParsedTime:
    """Of seven in the morning and in the evening, the one to read back."""
    found = readings[-1]  # with the most of what they said before: "tomorrow"
    if model and not model.ambiguous:
        same = (model.at.hour % 12, model.at.minute) == (found.at.hour % 12, found.at.minute)
        if same and all(token in said for token in wrote if token[0] not in _HALVES):
            return model
    if found.at.hour < _EARLY:
        found = replace(found, at=found.at + timedelta(hours=12))
    return replace(found, ambiguous=False)


def _is_time(said: frozenset[tuple[str, object]]) -> bool:
    return any(kind not in _BARE for kind, _ in said)
