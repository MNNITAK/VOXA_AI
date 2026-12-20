"""Was a short "haan" an answer to the question the agent had just asked?

A yes can send money, so it counts only if the caller had heard the question when
they said it. When they said it has to be inferred: the voice detector hears
every voice on the line, not just theirs, and sometimes not even that; and the
words arrive some time after they were spoken. So there are three verdicts, and
"cannot tell" is one of them: the agent then asks again.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

#: A "haan" said over a question answers it only if it starts this close to the
#: question's end as the caller heard it (and in its second half, if it is short).
ANSWER_WINDOW_S = 1.0

#: The longest that words may trail the speech they came from. The slow path is
#: a provider that sends only finals: a "haan" (about 0.4 s), the trailing silence
#: it waits for (Deepgram, as we configure it: 0.55 s) and 0.3 s to transcribe and
#: send it make 1.25 s. The rest is margin.
STT_LAG_S = 1.5


class Verdict(Enum):
    ACCEPT = "accept"
    #: Said before the caller can have heard the question.
    TOO_EARLY = "too_early"
    UNSURE = "unsure"


@dataclass(frozen=True)
class Question:
    text: str
    #: When the caller heard it begin to end, and end. ``time.monotonic()``.
    closing_from: float | None
    heard_at: float


@dataclass(frozen=True)
class Reply:
    """What there is to place a caller turn in time. ``time.monotonic()`` throughout."""

    text: str
    language: str | None
    #: When its first and its last word arrived.
    first_word_at: float
    last_word_at: float
    #: Every stretch of voice since the turn before it: (start, end). An end may
    #: be late, by the detector's hangover, and a start may be somebody else's.
    voice: tuple[tuple[float, float], ...] = ()
    #: Words up to this time may come from older audio (an STT reconnection) ...
    caught_up_at: float = 0.0
    #: ... which went back to here.
    backlog_from: float = 0.0


def judge(question: Question, reply: Reply, *, lag_s: float = STT_LAG_S) -> Verdict:
    # Too late to be about anything before the end, whatever the detector says.
    if reply.first_word_at >= max(question.heard_at, reply.caught_up_at) + lag_s:
        return Verdict.ACCEPT
    if question.closing_from is None:
        return Verdict.UNSURE
    # Words cannot arrive before they are spoken.
    if reply.last_word_at < question.closing_from:
        return Verdict.TOO_EARLY

    # The caller's voice is one of those heard in the time the words can come
    # from. Only if all of them began late enough does it not matter which.
    since = reply.first_word_at - lag_s
    if reply.first_word_at < reply.caught_up_at + lag_s:
        since = min(since, reply.backlog_from)
    starts = [start for start, end in reply.voice if end >= since and start <= reply.last_word_at]
    if starts and min(starts) >= question.closing_from:
        return Verdict.ACCEPT
    return Verdict.UNSURE


_QUESTION_MARKS = ("?", "？", "؟")
_SENTENCE_END = frozenset(".!?।॥。！？؟۔…")
_CLOSING = " \"'”’)"


def closing_question(segments: Sequence[dict], heard_at: float) -> Question | None:
    """The question an utterance ended with, if it did. ``segments``: text and audio_ms."""
    texts = [s["text"].rstrip(_CLOSING) for s in segments]
    if not texts or not texts[-1].endswith(_QUESTION_MARKS):
        return None
    parts: list[str] = []
    length_ms = 0.0
    for text, segment in zip(reversed(texts), reversed(segments), strict=True):
        if parts and text[-1:] in _SENTENCE_END:
            break
        body = text if parts else text[:-1]
        # One segment may hold several sentences: go by their length.
        start = max(body.rfind(mark) for mark in _SENTENCE_END) + 1
        parts.append(text[start:].strip())
        length_ms += segment["audio_ms"] * (1 - start / max(1, len(text)))
        if start:
            break
    timed = all(s["audio_ms"] > 0 for s in segments)
    window_s = min(ANSWER_WINDOW_S, length_ms / 2000)
    return Question(" ".join(reversed(parts)), heard_at - window_s if timed else None, heard_at)
