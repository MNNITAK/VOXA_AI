"""Is somebody awake, or did they only pick up? (ARCHITECTURE §11.1 P5)"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

#: What people say into a ringing phone without waking up.
_MURMURS = frozenset(
    unicodedata.normalize(
        "NFC",
        "hello hallo helo hi hey hm hmm hmmm hmmmm mm mmm mhm uh um umm huh ah aah oh who kaun kon ji "
        "हेलो हैलो हलो हाय हम्म हूं हूँ हुं उम्म अं आह ओह कौन जी",
    ).split()
)


def answered(lines: Iterable[tuple[str, str]]) -> bool:
    """Whether the person (``user``) said more than a murmur after the agent had spoken.

    ``lines`` is the transcript, oldest first. A "haan?" into a ringing phone comes
    before the agent's first words, so it does not count; after them it does.
    """
    lines = [(speaker, text) for speaker, text in lines if text.strip()]
    first = next((i for i, (speaker, _) in enumerate(lines) if speaker == "agent"), -1)
    for speaker, text in lines[first + 1 :]:
        # Not ``\w``: it would cut Indic vowel signs off their letters.
        words = re.sub(r"[^\w\u0900-\u0d7f]+", " ", unicodedata.normalize("NFC", text).lower()).split()
        if speaker == "user" and any(word not in _MURMURS for word in words):
            return True
    return False
