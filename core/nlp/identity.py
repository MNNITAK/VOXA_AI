"""Did they say that it is them? The answer to "am I speaking with …?" (ARCHITECTURE §11.1 P6).

A word list and not a model, like :mod:`core.nlp.affirm`, for the same reason.
"""

from __future__ import annotations

import re
import unicodedata

from core.nlp.affirm import Answer, classify

#: Says it without a "yes".
_ME = (
    "this is me", "that's me", "thats me", "it's me", "its me", "i am", "yes speaking", "speaking",
    "main hi hoon", "main hi hun", "main hi bol raha hoon", "main hi bol rahi hoon", "main bol raha hoon",
    "main bol rahi hoon", "bol raha hoon", "bol rahi hoon",
    "मैं ही हूँ", "मैं ही हूं", "मैं ही बोल रहा हूँ", "मैं ही बोल रही हूँ", "मैं बोल रहा हूँ", "मैं बोल रही हूँ",
    "बोल रहा हूँ", "बोल रही हूँ", "बोल रहा हूं", "बोल रही हूं",
)
#: Often follows a yes, and is not one.
_GO_ON = ("boliye", "bolo", "bataiye", "batao", "tell me", "बोलिए", "बोलिये", "बोलो", "बताइए", "बताओ")


def _without(text: str, phrases: tuple[str, ...]) -> tuple[str, bool]:
    found = False
    for phrase in sorted(phrases, key=len, reverse=True):
        cut = f" {text} ".replace(f" {unicodedata.normalize('NFC', phrase)} ", " ")
        found = found or cut.strip() != text
        text = " ".join(cut.split())
    return text, found


def is_me(reply: str) -> Answer:
    """``yes`` only when nothing else was said: "his brother speaking" is unclear."""
    if "?" in reply or (answer := classify(reply)) is Answer.NO:
        return Answer.UNCLEAR if "?" in reply else Answer.NO
    if answer is Answer.YES:
        return answer
    text = " ".join(re.sub(r"[.,!।;:-]+", " ", unicodedata.normalize("NFC", reply).lower()).split())
    text, named = _without(text, _ME)
    text, _ = _without(text, _GO_ON)
    if not text:
        return Answer.YES if named else Answer.UNCLEAR
    return classify(text)
