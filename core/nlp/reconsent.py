"""Does the caller want calls again after stopping them? (ARCHITECTURE §6.3)

The mirror of :mod:`core.nlp.optout`, and stricter: only a clear yes to this exact
question counts.
"""

from __future__ import annotations

from collections.abc import Iterable

from core.nlp import affirm

#: "Yes" must always mean "call me again". Worded unlike :data:`optout.QUESTIONS`,
#: which is looked for in the same transcripts.
QUESTIONS = {
    "hi": "Kya Voxa aapko phir se phone kar sakta hai?",
    "en": "May Voxa phone you again from now on?",
}
_SPELLINGS = (*QUESTIONS.values(), "क्या वोक्सा आपको फिर से फोन कर सकता है", "क्या Voxa आपको फिर से फ़ोन कर सकता है")
_SPOKEN = 0.8


def question_for(language: str | None) -> str:
    return QUESTIONS["en" if (language or "").lower().startswith("en") else "hi"]


def is_question(spoken: str) -> bool:
    said = set(affirm._tokens(spoken))
    return any(
        len(words & said) >= _SPOKEN * len(words) for words in (set(affirm._tokens(q)) for q in _SPELLINGS)
    )


def read(turns: Iterable[tuple[str, str]]) -> tuple[str, str]:
    """The last time the question was asked, and what the caller said right after it.
    Empty strings for what did not happen."""
    question, replies, open_ = "", [], False
    for speaker, text in turns:
        if speaker == "agent":
            if is_question(text):
                question, replies, open_ = text, [], True
            else:
                open_ = False
        elif speaker == "user" and open_:
            replies.append(text)
    return question, " ".join(replies)


def agrees(question: str, reply: str) -> bool:
    return is_question(question) and affirm.classify(reply) is affirm.Answer.YES


__all__ = ["QUESTIONS", "agrees", "is_question", "question_for", "read"]
