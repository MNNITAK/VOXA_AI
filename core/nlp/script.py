"""One key for a Hindi word, whether it was written in Devanagari or in Latin letters.

Speech recognition writes "हाँ भेज दो" where a model may write "haan bhej do". The key keeps
the consonants and the vowels other than "a", which the two scripts write most differently.
It is for comparing words that should be the same, never for finding out what they mean.
"""

from __future__ import annotations

import re
import unicodedata

_CONSONANTS = dict(zip(
    "कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसहळ",
    "k kh g gh n ch ch j jh n t th d dh n t th d dh n p f b bh m y r l v sh sh s h l".split(),
    strict=True,
))
_VOWELS = dict(zip("अआइईउऊऋएऐऑओऔ", "a a i i u u ri e i o o u".split(), strict=True))
_SIGNS = dict(zip("ािीुूृेैॉोौंँः", " i i u u ri e i o o u n n ".split(" "), strict=True))
_LATIN = (
    (r"c*chh?", "ch"), (r"c(?!h)", "k"), (r"ph", "f"), (r"w", "v"), (r"z", "j"), (r"q", "k"), (r"x", "ks"),
    (r"ee+", "i"), (r"oo+", "u"), (r"a+[iy]\b", "i"), (r"a+[iy](?=[^aeiou])", "i"), (r"au", "u"),
)


def key(word: str) -> str:
    """``word`` without punctuation around it."""
    letters = unicodedata.normalize("NFD", word.lower()).replace("\u093c", "")  # the dot of ज़
    letters = unicodedata.normalize("NFC", letters)
    if re.search(r"[\u0900-\u097f]", letters):
        letters = "".join(
            _CONSONANTS.get(c) or (_VOWELS[c] if c in _VOWELS else _SIGNS.get(c, "" if c == "्" else c))
            for c in letters
        )
    else:
        for pattern, sound in _LATIN:
            letters = re.sub(pattern, sound, letters)
    letters = letters[:1] + letters[1:].replace("a", "")
    letters = letters.replace("iye", "ie")
    return re.sub(r"(ch|.)\1+", r"\1", letters)
