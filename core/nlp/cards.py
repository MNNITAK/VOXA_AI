"""Payment card numbers are never kept: ``4111 1111 1111 1111`` becomes ``•••• 1111``.

13 to 19 digits with a valid check digit, written in any script or said as words in
English, Hindi and Hinglish, also in pieces. Digits that come in pieces must look
like a card of some issuer too, because a list of amounts or two phone numbers may
have a valid check digit by chance.

A PIN, OTP, CVV or password read out where one is mentioned is hidden whole.
"""

from __future__ import annotations

import re
import unicodedata
from collections import deque
from collections.abc import Sequence
from typing import Any

from core.nlp.numbers import MASK, digit_word, mentions_numbers

#: How many pieces back a number that arrives in pieces is looked for.
PIECES = 8

_TOKEN = re.compile(r"\d+|[^\s\d,.;:!?।\-–—_()'\"]+")
_GAP = re.compile(r"[\s,.।:_\-–—]*")
_FILLERS = frozenset("uh um hmm and then next aur phir और फिर".split())
_TENS = frozenset("twenty thirty forty fifty sixty seventy eighty ninety".split())
_REPEAT = {"double": 2, "triple": 3, "डबल": 2, "ट्रिपल": 3}
_ISSUER = re.compile(
    r"4(?:\d{12}|\d{15}|\d{18})|5\d{15}|2(?:22[1-9]|2[3-9]\d|[3-6]\d\d|7[01]\d|720)\d{12}"
    r"|3[47]\d{13}|3[068]\d{12}|35\d{14}|6\d{15,18}|8[12]\d{14}"
)
_PHONE = r"(?:0091|091|91|0)?[6-9]\d{9}"
_PHONES = re.compile(rf"{_PHONE}|(?:{_PHONE}){{2,}}")
#: What is hidden of a number that is still being said.
_UNFINISHED = 7

#: ``(start, end, digits)`` of a piece of the text.
_Group = tuple[int, int, str]


#: A secret code is meant. A postal "PIN code" is none.
_SECRET = re.compile(
    r"(?<![\w\u0900-\u097f])(?:o\.?t\.?p|one[- ]time (?:password|code|pin)|(?:m|t|a?tm )?pin(?! ?-?(?:code|कोड))|cvv2?|cvc|"
    r"pass(?:word|code)|(?:verification|security|secret|login|bank|access) code|ओटीपी|ओ टी पी|पिन(?! ?कोड)|सीवीवी|पासवर्ड)"
    r"(?![\w\u0900-\u097f])", re.I,
)
_SECRET_KEY = re.compile(r"(?:^|_)(?:otp|pin|cvv|cvc|password|passcode)(?:$|_)", re.I)
#: Next to one of these it is an amount or a time.
_MONEY = re.compile(r"(?:₹|rs\.?|rupees?|रुपये|रुपए)\s*$", re.I)
_COUNTED = re.compile(
    r"\s*(?:₹|%|/|rs\b|rupees?|rupaye|percent|hundred|thousand|lakh|days?|minutes?|hours?|o'?clock|baje|am\b|pm\b|"
    r"रुपये|रुपए|सौ|हज़ार|हजार|बजे|दिन|मिनट)", re.I,
)
_DATE = re.compile(r"\d{4}-\d\d?-\d\d?|\d\d?-\d\d?-\d{4}|.*[:/].*")
#: For how many of the caller's lines after a code was mentioned.
_SECRET_FOR = 2


def _codes(text: str) -> list[tuple[int, int]]:
    """Where three to eight digits are said that are no amount, date or time."""
    return [
        (run[0][0], run[-1][1])
        for run in _runs(text)
        if 3 <= sum(len(digits) for _, _, digits in run) <= 8
        and not _MONEY.search(text[: run[0][0]])
        and not text[: run[0][0]].rstrip().endswith(MASK)  # the last digits of a card
        and not _COUNTED.match(text[run[-1][1] :])
        and text[max(run[0][0] - 1, 0) : run[0][0]] not in ("/", "+")
        and not _DATE.fullmatch(text[run[0][0] : run[-1][1]])
    ]


def _hide_code(text: str, *, expected: bool = False) -> str:
    """Hides the code that ``text`` mentions, or ``expected`` as the answer to a mention."""
    secret = _SECRET.search(text)
    if not (secret or expected) or not (codes := _codes(text)):
        return text
    if secret:
        if text[secret.end() :].lstrip(" :,-isthaहै").startswith(MASK):
            return text  # done before
        after = [c for c in codes if c[0] >= secret.end()]
        before = [c for c in codes if c[1] <= secret.start() and len(text[c[1] : secret.start()].split()) <= 4]
        codes = after[:1] or before[-1:]
    elif len(text.split()) > 14:
        return text  # a story with a number in it
    for a, b in reversed(codes):
        text = text[:a] + MASK + text[b:]
    return text


def _luhn(digits: str) -> bool:
    total = 0
    for at, char in enumerate(reversed(digits)):
        value = int(char) * (2 if at % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0 and digits.strip("0") != ""


def _runs(text: str) -> list[list[_Group]]:
    """Digits that follow each other with nothing but spaces and punctuation between them."""
    runs: list[list[_Group]] = []
    run: list[_Group] = []
    end, times, tens, glued = 0, 0, False, False
    for token in _TOKEN.finditer(text):
        word, gap = token[0], text[end : token.start()]
        joined = _GAP.fullmatch(gap) is not None
        if word[0].isdigit():
            digits: str | None = "".join(str(unicodedata.digit(c)) for c in word)
            if glued and not gap:
                digits = None  # "A4111", "₹4111"
            starts = token.start()
        else:
            digits, starts = digit_word(word), token.start()
        if not joined or (digits is None and word.lower() not in _FILLERS and word.lower() not in _REPEAT):
            if run:
                runs.append(run)
            run, times, tens = [], 0, False
        if digits is not None:
            if tens and len(digits) == 1 and digits != "0" and not word[0].isdigit():
                first = run.pop()  # "forty one"
                digits, starts = first[2][0] + digits, first[0]
            run.append((starts, token.end(), digits * max(times, 1)))
            tens = word.lower() in _TENS
            times = 0
        elif word.lower() in _REPEAT:
            times, tens = _REPEAT[word.lower()], False
        else:
            tens = False
        end, glued = token.end(), word[-1] == "₹" or (word[-1].isascii() and word[-1].isalpha())
    if run:
        runs.append(run)
    return runs


def _find(text: str) -> list[_Group]:
    found: list[_Group] = []
    for run in _runs(text):
        whole = "".join(digits for _, _, digits in run)
        if len(whole) < 13 or _PHONES.fullmatch(whole):
            continue
        if len(run) == 1:
            if len(whole) <= 19 and _luhn(whole):
                found.append(run[0])
            continue
        first = 0
        while first < len(run):
            digits, hit = "", None
            for last in range(first, len(run)):
                digits += run[last][2]
                if len(digits) > 19:
                    break
                if len(digits) >= 13 and _ISSUER.fullmatch(digits) and _luhn(digits):
                    hit = last, digits
            if hit:
                found.append((run[first][0], run[hit[0]][1], hit[1]))
                first = hit[0]
            first += 1
    return found


def mask_pieces(texts: Sequence[str]) -> list[str]:
    """``texts`` without card numbers, also where one goes on in the next text."""
    joined = "\n".join(texts)
    if len(joined) < 13 or not (found := _find(joined)):
        return list(texts)
    out, start = [], 0
    for text in texts:
        end, shown, at = start + len(text), "", start
        for a, b, digits in found:
            if a < end and b > start:
                last = f" {digits[-4:]}" if b <= end else ""
                shown += joined[at : max(a, start)] + MASK + last
                at = min(b, end)
        out.append(shown + joined[at:end])
        start = end + 1
    return out


def mask(text: str) -> str:
    return _hide_code(mask_pieces([text])[0]) if mentions_numbers(text) else text


def mask_dialogue(lines: Sequence[tuple[str, str]]) -> list[str]:
    """The texts of ``(speaker, text)``. Each speaker's are read in a row, whoever
    spoke between them. A code may be the answer to a line that mentions one."""
    out = [text for _, text in lines]
    for speaker in {who for who, _ in lines}:
        own = [at for at, (who, _) in enumerate(lines) if who == speaker]
        for at, text in zip(own, mask_pieces([out[at] for at in own]), strict=True):
            out[at] = text
    expected = 0
    for at, (who, _) in enumerate(lines):
        mentioned = _SECRET.search(out[at]) is not None
        out[at] = _hide_code(out[at], expected=who == "user" and expected > 0)
        expected = _SECRET_FOR if mentioned else expected - (who == "user")
    return out


def mask_unfinished(text: str, *, secret: bool = False) -> str:
    """For text that is still growing: its digits are shown once it is complete."""
    if not mentions_numbers(text):
        return text
    for run in reversed(_runs(text)):
        if sum(len(digits) for _, _, digits in run) >= (3 if secret else _UNFINISHED):
            text = text[: run[0][0]] + MASK + text[run[-1][1] :]
    return text


def mask_value(value: Any) -> Any:
    """A copy of JSON data without card numbers. Ids and keys stay."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {
            k: v if str(k).endswith("id")
            else re.sub(r"\d(?:[\s-]?\d){2,}", MASK, str(v)) if _SECRET_KEY.search(str(k)) and isinstance(v, str | int)
            and not isinstance(v, bool)
            else mask_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [mask_value(v) for v in value]
    if isinstance(value, int) and not isinstance(value, bool) and value >= 10**12:
        digits = str(value)
        return f"{MASK} {digits[-4:]}" if _ISSUER.fullmatch(digits) and _luhn(digits) else value
    return value


class CardFilter:
    """Masks the events of one call as they come, in place.

    A number said in pieces is only known by its last one; the events before it
    are then corrected as well, wherever they are still held.
    """

    def __init__(self) -> None:
        #: What the agent said and what the caller said, per kind of event: a
        #: caller's line comes first in pieces and then as a turn.
        self._said: dict[str, deque[tuple[str, dict[str, Any]]]] = {
            kind: deque(maxlen=2 * PIECES) for kind in ("user.transcript_final", "turn.completed")
        }

    def apply(self, kind: str, data: dict[str, Any]) -> None:
        text = data.get("text")
        if isinstance(text, str):
            if kind == "user.transcript_interim":
                if not mentions_numbers(text):
                    return
                before = [(who, d["text"]) for who, d in self._said["user.transcript_final"]][-2:]
                data["text"] = mask_unfinished(text, secret=any(_SECRET.search(t) for _, t in [*before, ("", text)]))
            elif kind in self._said:
                self._follow(kind, "user", data)
            else:
                data["text"] = mask(text)
                if kind == "agent.transcript":
                    for each in self._said:
                        self._follow(each, "agent", data)
        for name in ("arguments", "error"):
            if data.get(name):
                data[name] = mask_value(data[name])

    def _follow(self, kind: str, speaker: str, data: dict[str, Any]) -> None:
        said = self._said[kind]
        said.append((speaker, data))
        if not mentions_numbers(data["text"]):
            return  # and the lines before it have been looked at
        for (_, item), masked in zip(said, mask_dialogue([(who, d["text"]) for who, d in said]), strict=True):
            item["text"] = masked


def mask_transcript(transcript: list[Any]) -> list[Any]:
    """The lines of a call."""
    lines = [dict(line) if isinstance(line, dict) else line for line in transcript]
    said = [line for line in lines if isinstance(line, dict) and isinstance(line.get("text"), str)]
    for line, masked in zip(said, mask_dialogue([(str(s.get("speaker")), s["text"]) for s in said]), strict=True):
        line["text"] = masked
    return lines


def mask_events(events: list[Any]) -> list[Any]:
    """Recorded events, in order."""
    cards, out = CardFilter(), []
    for event in events:
        if isinstance(event, dict) and isinstance(event.get("data"), dict):
            event = {**event, "data": dict(event["data"])}
            cards.apply(str(event.get("type")), event["data"])
        out.append(event)
    return out


__all__ = [
    "PIECES", "CardFilter", "mask", "mask_dialogue", "mask_events", "mask_pieces", "mask_transcript", "mask_unfinished", "mask_value",
]
