"""Finding a row by the words somebody remembers of it."""

from __future__ import annotations

import unicodedata
from typing import Any

from sqlalchemy import ColumnElement, case, or_

MAX_WORDS = 8
#: Said around the thing that is wanted. Only whole words, in either script.
_IGNORED = frozenset(
    "a an and the my me i we is are was of on in to for at it that this with about what which did do does have had "
    "note notes noted task tasks reminder remind please "
    "ka ki ke ko se me mein main mera meri mere wala wali wale kya hai tha thi the aur woh wo yeh ye "
    "का की के को से में मैं मेरा मेरी मेरे वाला वाली वाले क्या है था थी थे और वह वो यह ये".split()
)


def keywords(text: str) -> list[str]:
    """The words to look for: all of them if none is worth leaving out."""
    words = []
    for raw in unicodedata.normalize("NFC", text).lower().split():
        word = raw
        # ``\w`` would cut Indic vowel signs, so only the ends are trimmed.
        while word and unicodedata.category(word[0])[0] in "PSZC":
            word = word[1:]
        while word and unicodedata.category(word[-1])[0] in "PSZC":
            word = word[:-1]
        if word and word not in words:
            words.append(word)
    return ([w for w in words if w not in _IGNORED] or words)[:MAX_WORDS]


def _pattern(word: str) -> str:
    for special in "/%_":
        word = word.replace(special, f"/{special}")
    return f"%{word}%"


def match(query: str, *columns: Any) -> tuple[ColumnElement[bool], ColumnElement[int]] | None:
    """``(any word is in a column, how many are)``, or None without a word to look for."""
    tests = [or_(*(column.ilike(_pattern(word), escape="/") for column in columns)) for word in keywords(query)]
    if not tests:
        return None
    found = case((tests[0], 1), else_=0)
    for test in tests[1:]:
        found = found + case((test, 1), else_=0)
    return or_(*tests), found
