"""Did the caller say yes? (ARCHITECTURE §7.3 step 2)

Deliberately a word list and not a model: the answer authorises an action, so
it must not be steerable by whatever text is in a prompt. It is strict. A reply
counts as a yes only if it says yes and nothing in it refuses, asks, hesitates
or changes the request; anything else is ``unclear`` and the caller is asked
again.

Covers the languages the agents speak: English, Hindi and Hinglish, Bengali,
Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil and Telugu.
"""

from __future__ import annotations

import unicodedata
from enum import Enum

#: Longer replies are new instructions, not an answer.
MAX_WORDS = 10


class Answer(str, Enum):
    YES = "yes"
    NO = "no"
    UNCLEAR = "unclear"


def _words(*lines: str) -> frozenset[str]:
    return frozenset(unicodedata.normalize("NFC", word) for line in lines for word in line.split())


_YES = _words(
    "yes yeah yep yup yess ya sure ok okay okey correct right confirm confirmed absolutely definitely",
    "haan han haa haanji hanji ji jee bilkul sahi theek thik thikhai",
    "हाँ हां हा हाँजी हांजी जी बिल्कुल बिलकुल सही ठीक ओके यस कन्फर्म",
    "हो होय बरोबर",  # Marathi
    "হ্যাঁ হ্যা হাঁ ঠিক",  # Bengali
    "હા હાજી બરાબર ઠીક",  # Gujarati
    "ਹਾਂ ਹਾਂਜੀ ਜੀ ਠੀਕ",  # Punjabi
    "ହଁ ଠିକ୍",  # Odia
    "ஆமா ஆமாம் ஆம் சரி",  # Tamil
    "అవును సరే సరి ఔను",  # Telugu
    "ಹೌದು ಸರಿ ಆಯ್ತು",  # Kannada
    "അതെ ശരി ഉവ്വ്",  # Malayalam
)
_NO = _words(
    "no nope nah not never dont don't cancel stop",
    "nahi nahin nai naheen mat ruko ruk rehne chhodo",
    "नहीं नही ना मत रुको रुकिए रहने छोड़ो कैंसल नो",
    "नको नाही",
    "না নয় বাতিল",
    "ના નહીં નહિ",
    "ਨਹੀਂ ਨਾ ਨਾਂ",
    "ନା ନାହିଁ",
    "இல்லை இல்ல வேண்டாம் வேணாம்",
    "వద్దు కాదు లేదు",
    "ಬೇಡ ಇಲ್ಲ ಅಲ್ಲ",
    "വേണ്ട ഇല്ല അല്ല",
)
#: Hesitation, a question or a change: never a yes, even next to one.
_HOLD = _words(
    "wait hold but change instead actually later what who why how which when if maybe repeat again pardon",
    "lekin magar badlo baad kya kaun kyun kaise kab shayad phir dobara",
    "लेकिन मगर बदलो बदल बाद क्या कौन क्यों कैसे कब शायद फिर दोबारा",
    "পরে কি কিন্তু પણ પછી શું ਪਰ ਬਾਅਦ ਕੀ ஆனால் என்ன அப்புறம் కానీ ఏమిటి తర్వాత ಆದರೆ ಏನು ನಂತರ പക്ഷേ എന്ത് പിന്നെ",
)
_PHRASES = (
    "go ahead", "do it", "send it", "please do", "that's right", "thats right",
    "kar do", "kar dijiye", "bhej do", "bhej dijiye", "theek hai", "thik hai",
    "कर दो", "कर दीजिए", "भेज दो", "भेज दीजिए", "ठीक है",
)


def _tokens(text: str) -> list[str]:
    # Split on spaces and strip punctuation: ``\w`` would cut Indic vowel signs.
    out = []
    for raw in unicodedata.normalize("NFC", text).replace("’", "'").lower().replace(",", " ").split():
        word = raw
        while word and unicodedata.category(word[0])[0] in "PSZC":
            word = word[1:]
        while word and unicodedata.category(word[-1])[0] in "PSZC":
            word = word[:-1]
        if word:
            out.append(word)
    return out


def classify(text: str) -> Answer:
    """``yes``, ``no`` or ``unclear`` for a reply to "shall I go ahead?"."""
    tokens = _tokens(text)
    if not tokens:
        return Answer.UNCLEAR
    words = set(tokens)
    if words & _NO:
        return Answer.NO
    if len(tokens) > MAX_WORDS or words & _HOLD or "?" in text:
        return Answer.UNCLEAR
    joined = f" {' '.join(tokens)} "
    if words & _YES or any(f" {phrase} " in joined for phrase in _PHRASES):
        return Answer.YES
    return Answer.UNCLEAR
