"""Is it the same name, also in another script? "आशा" is "Asha", and "उषा" is not.

Speech recognition writes an Indian name in the script of the language it hears,
while the profile has it as the user typed it. Both are reduced to their
consonants and to the vowels that are written alike everywhere.
"""

from __future__ import annotations

import re
import unicodedata

#: The major scripts of India lie in blocks of 128 with the same letter at the same place.
_FIRST, _LAST, _BLOCK = 0x0900, 0x0D7F, 0x80
#: Devanagari letters by sound. An "a" is kept at the start only, for spellings differ.
_SOUNDS = {
    "अआ": "a", "इईएय": "i", "ऐ": "ai", "उऊओ": "u", "औ": "au", "ऋृ": "ri",
    "िीेै": "i", "ुूोौ": "u", "ॆ": "i", "ॊ": "u", "ऎ": "i", "ऒ": "u",
    "कख": "k", "गघ": "g", "चछ": "c", "जझ": "j", "टठतथ": "t", "डढदध": "d", "ङञणनंँ": "n", "प": "p", "फ": "f",
    "बभ": "b", "म": "m", "रऱ": "r", "लळऴ": "l", "व": "v", "शषस": "s", "ह": "h",
}
_LETTERS = {letter: sound for letters, sound in _SOUNDS.items() for letter in letters}
_LATIN = (
    ("ph", "f"), ("ch", "C"), ("sh", "s"), (r"(?<=[bdgjktC])h", ""), ("c", "k"), ("C", "c"), ("q", "k"),
    ("x", "ks"), ("z", "j"), ("w", "v"), ("[ey]", "i"), ("o", "u"), (r"(?<=.)a", ""), (r"(?<=.)h$", ""),
)


def _key(name: str) -> str:
    out = []
    for char in unicodedata.normalize("NFC", name).lower():
        if _FIRST <= ord(char) <= _LAST:
            char = _LETTERS.get(chr(_FIRST + (ord(char) - _FIRST) % _BLOCK), "")
        out.append(char)
    key = "".join(out)
    for pattern, sound in _LATIN if key.isascii() and name.isascii() else ():
        key = re.sub(pattern, sound, key)
    return re.sub(r"(.)\1+", r"\1", key)


def same_name(one: str, other: str) -> bool:
    key = _key(one)
    return bool(key) and key == _key(other)
