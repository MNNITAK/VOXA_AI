"""Did they say that it is them? The answer to "am I speaking with …?" (ARCHITECTURE §11.1 P6).

A word list and not a model, like :mod:`core.nlp.affirm`, for the same reason.
"""

from __future__ import annotations

import re
import unicodedata

from core.nlp.affirm import Answer, classify
from core.nlp.names import same_name

#: Says it without a "yes".
_ME = (
    "this is me", "that's me", "thats me", "it's me", "its me", "i am", "yes speaking", "speaking",
    "main hi hoon", "main hi hun", "main hi bol raha hoon", "main hi bol rahi hoon", "main bol raha hoon",
    "main bol rahi hoon", "bol raha hoon", "bol rahi hoon",
    "मैं ही हूँ", "मैं ही हूं", "मैं ही बोल रहा हूँ", "मैं ही बोल रही हूँ", "मैं बोल रहा हूँ", "मैं बोल रही हूँ",
    "बोल रहा हूँ", "बोल रही हूँ", "बोल रहा हूं", "बोल रही हूं",
)
#: The same, but only together with the owner's name.
_NAMED = (
    "this is", "here", "main", "main hoon", "main hun", "i'm", "मैं", "मैं हूँ", "मैं हूं",
)
#: Often follows a yes, and is not one.
_GO_ON = (
    "good morning", "good afternoon", "good evening", "hello", "hi", "namaste", "namaskar",
    "गुड मॉर्निंग", "गुड इवनिंग", "नमस्ते", "नमस्कार", "हेलो", "हैलो",
    "boliye", "bolo", "bataiye", "batao", "tell me", "बोलिए", "बोलिये", "बोलो", "बताइए", "बताओ",
)


def _without(text: str, phrases: tuple[str, ...]) -> tuple[str, bool]:
    found = False
    for phrase in sorted(phrases, key=len, reverse=True):
        cut = f" {text} ".replace(f" {unicodedata.normalize('NFC', phrase)} ", " ")
        found = found or cut.strip() != text
        text = " ".join(cut.split())
    return text, found


def _without_name(text: str, name: str | None) -> tuple[str, bool]:
    """Without the owner's name. The first name has to be there: relatives share the other."""
    parts = (name or "").split()
    words = text.split()
    if not parts or not any(same_name(word, parts[0]) for word in words):
        return text, False
    return " ".join(word for word in words if not any(same_name(word, part) for part in parts)), True


def is_me(reply: str, name: str | None = None) -> Answer:
    """``yes`` only when nothing else was said: "his brother speaking" is unclear, and
    so is any other name than the owner's, ``name``."""
    if "?" in reply or (answer := classify(reply)) is Answer.NO:
        return Answer.UNCLEAR if "?" in reply else Answer.NO
    if answer is Answer.YES:
        return answer
    text = " ".join(re.sub(r"[.,!।;:-]+", " ", unicodedata.normalize("NFC", reply).lower()).split())
    text, by_name = _without_name(text, name)
    text, named = _without(text, (*_ME, *_NAMED) if by_name else _ME)
    text, _ = _without(text, _GO_ON)
    if not text:
        return Answer.YES if named else Answer.UNCLEAR
    return classify(text)
