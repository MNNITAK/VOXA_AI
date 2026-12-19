"""Does the caller want no more calls? (ARCHITECTURE §6.3)

A phrase list, like :mod:`core.nlp.affirm`: it decides who can never be called
again, so no model's reading of the conversation is trusted with it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from core.nlp import affirm

#: What the agent asks before anything is stored for the whole platform.
QUESTIONS = {
    "hi": "Kya aap chahte hain ki is number par Voxa se dobara call na aaye?",
    "en": "Should we stop all calls to this number?",
}

#: The same question as a transcript may spell it.
_SPELLINGS = (*QUESTIONS.values(), "क्या आप चाहते हैं कि इस नंबर पर वोक्सा से दोबारा कॉल न आए")
#: Share of the question's words that must have been spoken. A model drops or
#: changes a word; one that was cut off halfway was not asked.
_SPOKEN = 0.8

#: Opens the question; never answers it. "Don't call me now, I'm busy" matches
#: as well, which is why there is a question.
_ASKS = affirm._phrases(
    "stop calling", "don't call", "dont call", "do not call", "never call", "not call me", "no more calls",
    "remove my number", "take me off", "unsubscribe", "stop these calls",
    "call mat karo", "call mat karna", "call mat kijiye", "call mat karein", "phone mat karo", "phone mat karna",
    "phone mat kijiye", "mat call karo", "mat phone karo", "call na karo", "call na karein", "call na kare",
    "call band karo", "call karna band", "calls band karo", "number hata do", "number delete karo",
    "कॉल मत करो", "कॉल मत करना", "कॉल मत कीजिए", "कॉल मत करें", "फोन मत करो", "फोन मत करना", "फोन मत कीजिए",
    "फ़ोन मत करो", "फ़ोन मत करना", "फ़ोन मत कीजिए", "कॉल ना करें", "कॉल न करें", "कॉल बंद करो", "नंबर हटा दो",
)
#: Said in answer to the question, these agree with it.
_AGREES = affirm._phrases(
    "stop", "stop it", "stop calling", "stop calling me", "stop all calls", "please stop", "don't call",
    "dont call", "don't call me", "dont call me", "don't call again", "dont call again",
    "don't call me again", "dont call me again", "do not call me again", "stop calling me again", "do not call",
    "do not call me", "do not call again", "no more calls",
    "mat karo", "mat karna", "mat kijiye", "mat karein", "call mat karo", "call mat karna", "call mat kijiye",
    "dobara call mat karna", "dobara mat karna", "band karo", "band kar do", "band kar dijiye",
    "मत करो", "मत करना", "मत कीजिए", "मत करें", "कॉल मत करो", "कॉल मत करना", "कॉल मत कीजिए",
    "दोबारा कॉल मत करना", "दोबारा मत करना", "बंद करो", "बंद कर दो", "बंद कर दीजिए",
)


def asks_to_stop(text: str) -> bool:
    return affirm._take(affirm._tokens(text), _ASKS) is not None


def agrees(reply: str) -> bool:
    """Is this a clear yes to "should we stop all calls to this number?"

    "Haan, band kar do" is one, though :func:`affirm.classify` hears a "stop" in
    it. What is left besides the request must be a yes, or nothing.
    """
    tokens = affirm._tokens(reply)
    if not tokens or "?" in reply or len(tokens) > affirm.MAX_WORDS:
        return False
    rest = affirm._take(tokens, _AGREES)
    if rest is None:
        return affirm.classify(reply) is affirm.Answer.YES
    if all(word in affirm._FILLER for word in rest):
        return True
    return affirm.classify(" ".join(rest)) is affirm.Answer.YES


def is_question(spoken: str) -> bool:
    """Did the agent ask :data:`QUESTIONS`, and not something like it?"""
    said = set(affirm._tokens(spoken))
    return any(
        len(words & said) >= _SPOKEN * len(words) for words in (set(affirm._tokens(q)) for q in _SPELLINGS)
    )


@dataclass(frozen=True)
class Heard:
    """What a conversation says about calling this person again."""

    #: ``confirmed``: a clear yes to the question. ``unconfirmed``: they asked
    #: for no more calls, and the question got no clear answer. ``refused``: they
    #: answered that calls may go on. ``nothing``: it never came up.
    verdict: Literal["nothing", "refused", "unconfirmed", "confirmed"]
    question: str = ""
    reply: str = ""


def read(turns: Iterable[tuple[str, str]]) -> Heard:
    """Judge a transcript of ``(speaker, text)``: ``agent`` or ``user``.

    A later request or question counts over an earlier one, but nothing undoes
    a confirmed one.
    """
    heard = Heard("nothing")
    question: str | None = None
    replies: list[str] = []
    for speaker, text in turns:
        if speaker == "agent":
            question, replies = (text, []) if is_question(text) else (None, [])
            continue
        if speaker != "user":
            continue
        if question is None:
            if asks_to_stop(text):
                heard = Heard("unconfirmed")
            continue
        # Said right after the question; one answer may come in pieces.
        replies.append(text)
        reply = " ".join(replies)
        if agrees(reply):
            return Heard("confirmed", question, reply)
        refused = affirm.classify(reply) is affirm.Answer.NO and not asks_to_stop(reply)
        heard = Heard("refused" if refused else "unconfirmed", question, reply)
    return heard
