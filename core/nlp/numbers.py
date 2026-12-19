"""Amounts as people say them in English, Hindi and Hinglish (ARCHITECTURE §11.2 B6).

Pure rules and no model: what is read here decides whether an agent may say a
price. It would rather find an amount too many than miss one.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

#: What a hidden card number is replaced with, before its last four digits (``cards.py``).
MASK = "••••"
_MASKED = re.compile(rf"{MASK}(?: \d{{4}})?")

_HINDI = """
शून्य;एक;दो;तीन;चार;पांच पाँच;छह छः छे;सात;आठ;नौ;
दस;ग्यारह ग्यारा;बारह बारा;तेरह;चौदह;पंद्रह पन्द्रह;सोलह;सत्रह;अठारह अट्ठारह;उन्नीस;
बीस;इक्कीस;बाईस बाइस;तेईस तेइस;चौबीस;पच्चीस;छब्बीस;सत्ताईस सत्ताइस;अट्ठाईस अट्ठाइस अठाईस;उनतीस उन्तीस;
तीस;इकतीस इकत्तीस;बत्तीस;तैंतीस;चौंतीस;पैंतीस;छत्तीस;सैंतीस;अड़तीस;उनतालीस;
चालीस;इकतालीस;बयालीस;तैंतालीस;चौवालीस चवालीस;पैंतालीस;छियालीस;सैंतालीस;अड़तालीस;उनचास;
पचास;इक्यावन;बावन;तिरपन;चौवन;पचपन;छप्पन;सत्तावन;अट्ठावन अठावन;उनसठ;
साठ;इकसठ;बासठ;तिरसठ;चौंसठ;पैंसठ;छियासठ;सड़सठ;अड़सठ;उनहत्तर;
सत्तर;इकहत्तर;बहत्तर;तिहत्तर;चौहत्तर;पचहत्तर;छिहत्तर;सतहत्तर;अठहत्तर;उन्यासी उनासी;
अस्सी;इक्यासी;बयासी;तिरासी;चौरासी;पचासी;छियासी;सत्तासी;अट्ठासी अठासी;नवासी;
नब्बे;इक्यानवे;बानवे;तिरानवे;चौरानवे;पचानवे;छियानवे;सत्तानवे;अट्ठानवे अठानवे;निन्यानवे
"""
_HINGLISH = """
shunya;ek;do;teen;char chaar;paanch panch paach;chhe chhah chheh;saat;aath;nau;
das dus;gyarah gyaarah gyara gyaara;barah baarah;terah;chaudah;pandrah pandra;solah;satrah;atharah athaarah;unnis;
bees;ikkis;bais baees;teis;chaubis;pachis pachchis pacchis;chhabbis;sattais;atthais;untis;
tees;ikattis;battis;taintis;chauntis;paintis;chhattis;saintis;adtis;untalis;
chalis chaalis;iktalis;bayalis;taintalis;chauvalis;paintalis;chhiyalis;saintalis;adtalis;unchas;
pachas pachaas;ikyavan;bavan;tirpan;chauvan;pachpan;chhappan;sattavan;atthavan;unsath;
saath sath;iksath;basath;tirsath;chaunsath;painsath;chhiyasath;sadsath;adsath;unhattar;
sattar;ikhattar;bahattar;tihattar;chauhattar;pachhattar;chhihattar;sathattar;athhattar;unasi;
assi;ikyasi;bayasi;tirasi;chaurasi;pachasi;chhiyasi;sattasi;atthasi;navasi;
nabbe;ikyanve;banve;tiranve;chauranve;pachanve pachaanve;chhiyanve;sattanve;atthanve;ninyanve
"""
_ENGLISH = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen"
)
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety"


def _key(word: str) -> str:
    """One form for what is written in two: nukta, chandrabindu, case."""
    word = unicodedata.normalize("NFD", word.lower()).replace("\u093c", "").replace("\u0901", "\u0902")
    return unicodedata.normalize("NFC", word)


def _table(text: str) -> dict[str, int]:
    return {
        _key(word): value for value, words in enumerate(text.replace("\n", "").split(";")) for word in words.split()
    }


_UNITS = {
    **_table(_HINDI), **_table(_HINGLISH),
    **{word: value for value, word in enumerate(_ENGLISH.split())},
    **{word: value for value, word in zip(range(20, 100, 10), _TENS.split(), strict=True)},
}
_TIMES = {
    _key(word): value
    for value, words in {
        100: "hundred hundreds सौ sau",
        1_000: "thousand thousands k हज़ार हज़ारों hazaar hazar hajar hajaar",
        100_000: "lakh lakhs lac lacs लाख laakh",
        1_000_000: "million",
        10_000_000: "crore crores cr करोड़ karod",
    }.items()
    for word in words.split()
}
#: Added to the number that follows, or to the hundred or thousand.
_PART = {
    _key("सवा"): ".25", "sava": ".25", "sawa": ".25",
    _key("साढ़े"): ".5", "saadhe": ".5", "sadhe": ".5", "saade": ".5", _key("पौने"): "-.25", "paune": "-.25",
}
_WHOLE = {
    _key("डेढ़"): "1.5", "dedh": "1.5", "derh": "1.5", _key("ढाई"): "2.5", "dhai": "2.5", "dhaai": "2.5",
    _key("पौन"): ".75",
}
_HALF_MORE = re.compile(r"\band a half\b", re.I)

_RUPEES = {_key(w) for w in (
    "₹ rs inr rupee rupees rupaye rupay rupaiye rupya rupaya bucks रुपये रुपए रुपया रुपयों रुपयें रूपये रूपए"
).split()}
_PERCENT = {_key(w) for w in "% percent pct प्रतिशत परसेंट फीसदी फ़ीसदी pratishat".split()}
#: What a number counts when it is no price.
_COUNTED = {_key(w) for w in (
    "day days din दिन week weeks hafte हफ्ते हफ़्ते month months mahine महीने year years saal साल minute minutes min "
    "mins मिनट second seconds hour hours ghante घंटे घंटा baje बजे am pm piece pieces pcs पीस unit units kg kgs kilo "
    "किलो gram grams ग्राम litre litres liter लीटर km metre metres meter people log लोग times baar बार st nd rd th "
    "tarikh तारीख january february march april may june july august september october november december जनवरी फरवरी "
    "मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर"
).split()}

_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?|[^\s\d,.;:!?।॥…\"'“”‘’()\[\]₹%/\\\-–—+=*]+|[₹%,]")


@dataclass(frozen=True)
class Amount:
    value: Decimal
    #: Rupees were mentioned next to it.
    rupees: bool = False
    percent: bool = False
    #: It counts something else: days, kilos, o'clock.
    counted: bool = False
    #: A hundred or thousand of something we do not know: "gyaraa sau".
    unsure: bool = False


#: What may stand before a bare "hundred".
_BEFORE = frozenset(
    ", a an one the only just for at is to of per it pay give in ek bas sirf mein बस सिर्फ़ सिर्फ में".split()
)
#: "1 200" and "1 5 0 0", as speech recognition writes them.
_THOUSANDS = re.compile(r"(?<![\d.,])\d{1,3}(?: \d{3})+(?![\d]|[.,]\d)")
_ONE_BY_ONE = re.compile(r"(?<![\d.,])\d(?:[ -]\d(?!\d)){2,}")


def _digits(text: str) -> str:
    """Digits of every script as 0-9, and numbers written in pieces as one."""
    text = "".join(str(unicodedata.digit(c)) if c.isdigit() and not c.isascii() else c for c in text)
    for pieces in (_THOUSANDS, _ONE_BY_ONE):
        text = pieces.sub(lambda found: re.sub(r"[ -]", "", found[0]), text)
    return text


class _Number:
    """One number while its words come in."""

    def __init__(self) -> None:
        self.total = Decimal(0)
        self.current: Decimal | None = None
        self.part = Decimal(0)
        self.last_times = 0
        self.words: list[int] = []  # single digits read out one by one
        self.started = False
        self.unsure = False

    def add(self, value: Decimal, *, digits: bool) -> bool:
        """False if this begins another number."""
        if self.current is None:
            self.current = value + self.part
            self.part = Decimal(0)
        elif digits:
            return False
        elif value < 10 and self.words and self.current == int("".join(map(str, self.words))):
            self.current = self.current * 10 + value  # "one five zero zero"
        elif self.current >= 100 and self.current % 100 == 0 and value < 100:
            self.current += value
        elif self.current >= 20 and self.current % 10 == 0 and value < 10:
            self.current += value
        elif self.current < 100 and 10 <= value < 100:
            self.current = self.current * 100 + value  # "fifteen fifty"
        else:
            return False
        if not digits and value < 10 and value == int(value):
            self.words.append(int(value))
        else:
            self.words.clear()
        self.started = True
        return True

    def times(self, factor: int) -> None:
        self.started = True
        base = (1 if self.current is None else self.current) + self.part
        self.part = Decimal(0)
        self.last_times = factor
        self.words.clear()
        if factor == 100:
            self.current = base * 100
        else:
            self.total += base * factor
            self.current = None

    @property
    def value(self) -> Decimal:
        return self.total + (self.current or 0)


def amounts(text: str) -> list[Amount]:
    """Every number in ``text``, in order. ``do`` and ``दो`` also mean "give", so a
    bare one counts as 2; the reader ignores such small numbers."""
    text = _MASKED.sub(" . ", text)
    tokens = [_key(t) for t in _TOKEN.findall(_HALF_MORE.sub(" +half ", _digits(text)).replace("+half", "andahalf"))]
    found: list[Amount] = []
    number, rupees_before = _Number(), False

    def close(after: str | None) -> None:
        nonlocal number, rupees_before
        if number.started:
            found.append(
                Amount(
                    number.value, rupees=rupees_before or after in _RUPEES, percent=after in _PERCENT,
                    counted=after in _COUNTED, unsure=number.unsure,
                )
            )
            rupees_before = False
        number = _Number()

    for at, token in enumerate(tokens):
        if token[0].isdigit():
            value = Decimal(token.replace(",", ""))
            if not number.add(value, digits=True):
                close(None)
                number.add(value, digits=True)
        elif token in _UNITS:
            if not number.add(Decimal(_UNITS[token]), digits=False):
                close(None)
                number.add(Decimal(_UNITS[token]), digits=False)
        elif token in _WHOLE:
            if number.current is not None:
                close(None)
            number.add(Decimal(_WHOLE[token]), digits=False)
        elif token in _PART:
            if number.current is not None:
                close(None)
            number.part = Decimal(_PART[token])
        elif token == "andahalf" and number.started:
            number.current = (number.current or 0) + Decimal(".5")
        elif token in _TIMES:
            if number.last_times > 100 and number.current is None and _TIMES[token] >= number.last_times:
                close(None)
            if not number.started and at and tokens[at - 1] not in _BEFORE and tokens[at - 1] not in _RUPEES:
                number.unsure = True
            number.times(_TIMES[token])
        elif token == "and" and number.last_times:
            continue  # "one thousand and fifty"
        elif token == "," and number.last_times > 100 and number.current is None:
            continue  # "one thousand, five hundred"
        else:
            close(token)
            if token in _RUPEES:
                # Before the next number only if no number is in front of it.
                rupees_before = not (at and _numeric(tokens[at - 1]))
            elif token != ",":
                rupees_before = False
    close(None)
    return found


def mentions_numbers(text: str) -> bool:
    """A digit or two number words. Quick, for text that mostly has none."""
    if any(map(str.isdigit, text)):
        return True
    words = 0
    for word in (text if text.isascii() else _key(text)).lower().split():
        if word.strip(",.;:!?।-") in _SAID:
            words += 1
            if words == 2:
                return True
    return False


def digit_word(word: str) -> str | None:
    """The digits of a number word below a hundred, as one says them in a phone or card number."""
    if word.lower() in ("oh", "o"):
        return "0"
    value = _UNITS.get(_key(word))
    return None if value is None else str(value)


#: ``mentions_numbers`` looks for these.
_SAID = frozenset(_UNITS) | {"oh", "o", "double", "triple", _key("डबल"), _key("ट्रिपल")}


def _numeric(token: str) -> bool:
    return token[0].isdigit() or token in _UNITS or token in _TIMES or token in _WHOLE or token == "andahalf"


__all__ = ["MASK", "Amount", "amounts", "digit_word", "mentions_numbers"]
