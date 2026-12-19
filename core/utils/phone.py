"""Phone numbers in one form: E.164, ``+919876543210``.

Opt-outs, calling limits, contacts and caller-ID routing all compare numbers as
text, so a number kept in two forms is two people: one of them can be called
after the other has opted out. Everything that stores or looks up a number goes
through :func:`to_e164` first.

Carriers in India present a caller as ``09876543210``, and people type
``98765 43210``. Both are read as Indian numbers: this platform dials no other
country. Every other number needs its country code.
"""

from __future__ import annotations

import re

_PUNCTUATION = re.compile(r"[\s\-().]")
#: Ten digits with any way of writing "India" in front, also with the trunk 0 kept.
_INDIAN = re.compile(r"\+?0?(?:91)?0?([1-9][0-9]{9})", re.ASCII)
#: A country code was given, and it is not ours. India's numbers have ten digits.
_FOREIGN = re.compile(r"\+(?!91)[1-9][0-9]{6,14}", re.ASCII)


def to_e164(raw: str | None) -> str | None:
    """The number in E.164, or None if it is not one (or not certainly one)."""
    text = _PUNCTUATION.sub("", raw or "")
    if text.startswith("00"):
        text = "+" + text[2:]
    if _FOREIGN.fullmatch(text):
        return text
    found = _INDIAN.fullmatch(text)
    return f"+91{found[1]}" if found else None


def caller_number(raw: str | None) -> str | None:
    """The caller's number from a SIP header or identity, or None if it was withheld.

    It is what the caller's side claims to be. Anybody can forge it.
    """
    user = re.sub(r"^(?:sips?:|tel:|sip_)", "", (raw or "").strip().strip("<>"), flags=re.I)
    return to_e164(re.split(r"[@;]", user)[0])


__all__ = ["caller_number", "to_e164"]
