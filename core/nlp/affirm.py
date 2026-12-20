"""Did the caller say yes? (ARCHITECTURE §7.3 step 2)

Deliberately a word list and not a model: the answer authorises an action, so
it must not be steerable by whatever text is in a prompt.

Yes is an **allow-list**: every word must be a yes word, part of an approved
phrase or harmless filler. One other word - a name, a number, "wrong", "later" -
means ``unclear``, and the caller is asked again. A refusal anywhere is ``no``.

Covers the languages the agents speak: English, Hindi and Hinglish, Bengali,
Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil and Telugu.
"""

from __future__ import annotations

import unicodedata
from enum import Enum

from core.nlp import script

#: Longer replies are new instructions, not an answer.
MAX_WORDS = 10


class Answer(str, Enum):
    YES = "yes"
    NO = "no"
    UNCLEAR = "unclear"


def _words(*lines: str) -> frozenset[str]:
    return frozenset(unicodedata.normalize("NFC", word) for line in lines for word in line.split())


def _phrases(*lines: str) -> list[list[str]]:
    """Longest first, so that a phrase is not cut up by a shorter one."""
    return sorted((unicodedata.normalize("NFC", line).split() for line in lines), key=len, reverse=True)


#: Each is a yes on its own.
_YES = _words(
    "yes yeah yep yup yess sure ok okay okey correct confirm confirmed absolutely definitely",
    "haan han haa haanji hanji bilkul theek thik",
    "हाँ हां हाँजी हांजी बिल्कुल बिलकुल ठीक ओके यस कन्फर्म",
    "होय हो hoy",  # Marathi
    "হ্যাঁ হ্যা হাঁ",  # Bengali
    "હા હાજી",  # Gujarati
    "ਹਾਂ ਹਾਂਜੀ",  # Punjabi
    "ହଁ",  # Odia
    "aama aamaa aamam aamanga avunu avunandi howdu haudu houdu athe",  # Tamil, Telugu, Kannada, Malayalam
    "ஆமா ஆமாம் ஆம் ஆமாங்க சரி சரிங்க",  # Tamil
    "అవును అవునండి సరే సరేనండి ఔను",  # Telugu
    "ಹೌದು ಸರಿ ಆಯ್ತು",  # Kannada
    "അതെ ശരി ഉവ്വ്",  # Malayalam
)
#: Said more than once, these are laughter.
_LAUGHS = _words("haa હા")
#: Changes nothing next to a yes, and is not one by itself.
_FILLER = _words(
    "um uh umm please plz sir madam ma'am ji jee kripya",
    "जी प्लीज़ प्लीज कृपया सर मैडम",
    "ਜੀ",
    # "I see", and thanks, close a yes politely: "haan ji, bilkul, dhanyavaad".
    "achha accha acha अच्छा",
    "thanks thankyou dhanyavaad dhanyavad dhanyawad dhanyawaad shukriya",
    "धन्यवाद शुक्रिया थैंक्यू थैंक्स",
    "ধন্যবাদ આભાર ਧੰਨਵਾਦ ଧନ୍ୟବାଦ நன்றி ధన్యవాదాలు ಧನ್ಯವಾದ ಧನ್ಯವಾದಗಳು നന്ദി",
)
#: The same, in more than one word.
_FILLER_PHRASES = _phrases("thank you", "थैंक यू")
#: With nothing but thanks after it, this ends a call as often as it agrees: "ok thanks".
_OK = _words("ok okay okey ओके")
#: Whole phrases that also mean yes. Their words mean nothing outside them.
_YES_PHRASES = _phrases(
    "go ahead", "please go ahead", "do it", "do it now", "please do", "send it", "send it now", "confirm it",
    "that's right", "thats right", "that is right", "that's correct", "thats correct", "that is correct",
    "that's fine", "thats fine", "that is fine", "yes you can", "yes i do", "yes thank you", "yes thanks",
    "yes please thank you",
    "kar do", "kar dijiye", "kar dijiyega", "bhej do", "bhej dijiye", "bhej dijiyega", "abhi bhej do",
    "abhi kar do", "kar do na", "bhej do na", "theek hai", "thik hai", "sahi hai", "haan thank you",
    "कर दो", "कर दीजिए", "कर दीजिये", "भेज दो", "भेज दीजिए", "भेज दीजिये", "अभी भेज दो", "अभी कर दो",
    "कर दो ना", "कर दो न", "भेज दो ना", "भेज दो न",
    "ठीक है", "सही है", "कर दीजिएगा", "कर दीजियेगा", "कर दे", "kar de", "लगा दो", "लगा दीजिए", "लगा दीजिये",
    "laga do", "laga dijiye", "set kar do", "set kar dijiye", "सेट कर दो", "सेट कर दीजिए", "सेट कर दीजिये",
    "ठीक आहे", "ঠিক আছে", "ઠીક છે", "ਠੀਕ ਹੈ", "ଠିକ୍ ଅଛି",
)
#: Fixed words that would otherwise read as a yes or a no.
_NEITHER_PHRASES = _phrases(
    "no problem", "no issue", "no issues", "why not", "koi baat nahi", "koi baat nahin", "कोई बात नहीं",
    # "Fix it", not "fine, do it".
    "theek karo", "theek kar", "thik karo", "thik kar", "sahi karo", "sahi kar", "correct karo", "correct kar",
    "ठीक करो", "ठीक कर", "सही करो", "सही कर",
)
#: One of these anywhere refuses.
_NO = _words(
    "no nope nah not never don't dont can't cant cannot cancel stop wrong incorrect",
    "illa illai nahi nahin nai naheen mat ruko ruk rukiye rehne chhodo chhod chodo chod galat mana band",
    "नहीं नही मत रुको रुकिए रुक रहने छोड़ो छोड़ो छोड़ छोड़ गलत ग़लत मना बंद कैंसल नो",
    "नको नाही चूक",
    "নয় বাতিল ভুল",
    "નહીં નહિ ખોટું",
    "ਨਹੀਂ ਗਲਤ",
    "ନାହିଁ ଭୁଲ",
    "இல்லை இல்ல வேண்டாம் வேணாம் தப்பு",
    "వద్దు కాదు లేదు తప్పు",
    "ಬೇಡ ಇಲ್ಲ ಅಲ್ಲ ತಪ್ಪು",
    "വേണ്ട ഇല്ല അല്ല തെറ്റ്",
)
_NO_PHRASES = _phrases("forget it", "leave it", "never mind", "jaane do", "jane do", "जाने दो")
#: "No", but after a yes only a tag, as in "haan na".
_NO_ALONE = _words("ना না ના ਨਾ ਨਾਂ ନା na")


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


def _take(tokens: list[str], phrases: list[list[str]]) -> list[str] | None:
    """``tokens`` without every occurrence of these phrases; None when there is none."""
    rest, at, found = [], 0, False
    while at < len(tokens):
        for phrase in phrases:
            if tokens[at : at + len(phrase)] == phrase:
                at, found = at + len(phrase), True
                break
        else:
            rest.append(tokens[at])
            at += 1
    return rest if found else None


def classify(text: str) -> Answer:
    """``yes``, ``no`` or ``unclear`` for a reply to "shall I do this?"."""
    tokens = _tokens(text)
    if not tokens:
        return Answer.UNCLEAR
    if _take(tokens, _NEITHER_PHRASES) is not None:
        return Answer.UNCLEAR
    if set(tokens) & _NO or _take(tokens, _NO_PHRASES) is not None:
        return Answer.NO
    if len(tokens) == 1 and tokens[0] in _NO_ALONE:
        return Answer.NO
    if len(tokens) > MAX_WORDS or "?" in text or any(tokens.count(word) > 1 for word in _LAUGHS):
        return Answer.UNCLEAR

    rest = _take(tokens, _YES_PHRASES)
    agreed = rest is not None
    rest = tokens if rest is None else rest
    thanked = _take(rest, _FILLER_PHRASES)
    for word in rest if thanked is None else thanked:
        if word in _YES:
            agreed = True
        elif word not in _FILLER:
            return Answer.UNCLEAR
    if set(tokens) <= _OK | _words("thanks thankyou thank you थैंक्स थैंक्यू थैंक यू") and not set(tokens) <= _OK:
        return Answer.UNCLEAR
    return Answer.YES if agreed else Answer.UNCLEAR


def sounds(text: str) -> list[str]:
    """Its words, the same for Hindi in Devanagari and in Latin letters."""
    return [script.key(word) for word in _tokens(text.replace("।", " "))]


def repeats(text: str, permission: str) -> bool:
    """Is ``text`` nothing but ``permission``, which was just read out to them, and perhaps a yes?"""
    said, wanted = _tokens(text.replace("।", " ")), sounds(permission)
    if not wanted or "?" in text or Answer.NO in (classify(text), classify(permission)):
        return False
    heard = [script.key(word) for word in said]
    for at in range(len(heard) - len(wanted) + 1):
        if heard[at : at + len(wanted)] == wanted:
            return all(word in _YES | _FILLER for word in said[:at] + said[at + len(wanted) :])
    return False


_AGAIN = _words(
    "again another repeat resend same twice dobara dubara phir fir phirse wapas",
    "दोबारा दुबारा फिर वापस पुन्हा আবার ફરી ફરીથી ਦੁਬਾਰਾ ਫਿਰ ପୁଣି மீண்டும் மறுபடியும் మళ్ళీ మళ్లీ ಮತ್ತೆ വീണ്ടും",
)
_AGAIN_PHRASES = _phrases("once more", "one more", "ek aur", "ek baar aur", "एक और", "एक बार और")


def asks_again(text: str) -> bool:
    """Does the caller want something done a second time? Only opens the question, never answers it."""
    tokens = _tokens(text)
    return bool(set(tokens) & _AGAIN) or _take(tokens, _AGAIN_PHRASES) is not None
