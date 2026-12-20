"""Which time did the caller say? (ARCHITECTURE §7.3)

A model writes the time into a tool call, and may convert it, or invent it: the first
live reminder had the example of the tool's own description in it. So a time only
counts if the caller's own lines hold it, and their words win over the model's.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta

from core.nlp.timeparse import ParsedTime, meaning, parse_time

#: Caller lines that are looked at: the request may be a few turns back.
RECENT = 8
#: A time may come in pieces, over this many lines: "tomorrow", "in the evening", "at seven".
PIECES = 4
#: What else than a time of day can be a number of something.
_BARE = frozenset({"number", "half", "quarter", "unit"})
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


def _is_time(said: frozenset[tuple[str, object]]) -> bool:
    return any(kind not in _BARE for kind, _ in said)
