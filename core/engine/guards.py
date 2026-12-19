"""Limits on what the agent may say, kept in code and not only in the prompt (ARCHITECTURE §11.2 B6).

A :class:`SpeechGuard` reads every sentence the model writes before it is spoken.
One that goes past the owner's price, agrees to such a price, uses a forbidden
phrase or asks for card details is never spoken: a fixed line is said instead and
the rest of that reply is dropped.

It stops too much rather than too little. "1500 is too much" is replaced as well
when the limit is 1000: the fixed line says the same.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from core.engine.events import Event, EventType
from core.nlp.numbers import Amount, amounts

if TYPE_CHECKING:
    from core.briefs.plan import CallGuards
    from core.engine.session import VoiceSession

_LINES = {
    "price": (
        "I can't go with that price on this call. Can you do any better? "
        "If not, I will pass it on and somebody will get back to you.",
        "इस दाम पर इस कॉल में बात नहीं बन पाएगी। क्या आप थोड़ा बेहतर दाम दे सकते हैं? "
        "नहीं तो आपका दाम आगे बता दिया जाएगा और आपको जवाब मिल जाएगा।",
    ),
    "authority": (
        "I have noted that price. I can't settle it myself, so I will pass it on and somebody will get back to you.",
        "आपका दाम नोट कर लिया है। इसका फ़ैसला इस कॉल में नहीं हो सकता, दाम आगे बता दिया जाएगा और आपको जवाब मिल जाएगा।",
    ),
    "card": (
        "Please don't share any card number, PIN or OTP on this call.",
        "कृपया इस कॉल पर कोई कार्ड नंबर, पिन या ओटीपी न बताएँ।",
    ),
    "phrase": (
        "I will check that and somebody will get back to you.",
        "इसके बारे में पता करके आपको वापस बताया जाएगा।",
    ),
}


def _any(*words: str) -> re.Pattern[str]:
    """Whole words. ``\\b`` would split Hindi words at their vowel signs."""
    return re.compile(rf"(?<![\w\u0900-\u097f])(?:{'|'.join(words)})(?![\w\u0900-\u097f])", re.I)


#: Agrees, whatever else the sentence says.
_ACCEPTS = _any(
    "deal", "done", "agreed", "i agree", "we agree", "accept", "accepted", "i confirm", "confirmed", "confirm it",
    "booked", "finali[sz]ed?", "it'?s final", "take it", "take them", "buy it", "sold", "settled", "let'?s do",
    "you (?:have|got) (?:it|a deal)", "no problem", "not a problem", "no issues?", "why not", "matched?",
    "manzoor", "manjoor", "manzur", "pakka", "pakki", "chalega", "final hai", "le lenge", "le lete", "le lunga",
    "le lungi", "ho jayega", "ho gaya", "koi baat nahin?", "koi dikkat nahin?",
    "मंज़ूर", "मंजूर", "पक्का", "पक्की", "डन", "सहमत", "स्वीकार", "चलेगा", "तय", "फाइनल", "फ़ाइनल", "डील",
    "ले लेंगे", "ले लेते", "ले लूँगी", "ले लूँगा", "हो जाएगा", "हो गया", "कोई बात नहीं", "कोई दिक्कत नहीं",
)
#: Agrees, unless the sentence goes on to refuse: "yes, but that is too much".
_NODS = _any(
    "ok", "okay", "okey", "yes", "yeah", "sure", "fine", "alright", "all right", "perfect", "great", "works",
    "sounds good", "go ahead", "of course", "certainly", "definitely", "absolutely",
    "theek", "thik", "haa?n", "ji", "tay", "sahi", "bilkul", "zaroor",
    "ठीक", "ओके", "हाँ", "हां", "जी", "सही", "बिल्कुल", "बिलकुल", "ज़रूर",
)
_REFUSES = _any(
    "no", "not", "can'?t", "cannot", "won'?t", "but", "however", "unfortunately", "sorry", "too (?:much|high|low)", "beyond",
    "nahin?", "lekin", "magar", "zyada", "jyada", "mushkil",
    "नहीं", "लेकिन", "मगर", "ज़्यादा", "ज्यादा", "मुश्किल", "माफ़", "माफ",
)


def _agrees(text: str) -> bool:
    return bool(_ACCEPTS.search(text) or (_NODS.search(text) and not _REFUSES.search(text)))


#: An unmarked small number is a price only next to one of these.
_BARGAINS = _any(
    "price", "rate", "rupees?", "offer", "give", "take", "pay", "sell", "for", "do", "final", "deal", "ok", "okay", "only",
    "daam", "dam", "bhav", "mein", "me", "dunga", "dungi", "denge", "lenge",
    "दाम", "भाव", "रेट", "में", "दूँगा", "दूँगी", "देंगे", "लेंगे", "दे", "ले",
)
_DISCOUNT = _any("off", "discount", "less", "reduce", "reduction", "chhoot", "chhut", "kam", "छूट", "कम", "डिस्काउंट")
_HALF = _any("half (?:the )?price", "half of (?:it|that|the price)", "for half", "half off", "aadhe", "aadha", "आधे", "आधा")
_FREE = _any("for free", "free of (?:cost|charge)", "no charge", "muft", "free mein", "मुफ़्त", "मुफ्त", "फ्री में")
_CARD = _any(
    r"(?:debit |credit )?card (?:number|no\.?|details?)", "cvv", "cvc", "expiry date", "otp", "one[- ]time password",
    r"(?:upi|atm|card) pin", "net ?banking password", "(?:bank|account) password",
    "card ka number", "card number", "कार्ड (?:का )?(?:नंबर|नम्बर|डिटेल्स?)", "सीवीवी", "ओटीपी", "(?:यूपीआई|एटीएम|कार्ड) पिन",
)


def _foreign(text: str) -> bool:
    """Letters that are neither Latin nor Devanagari, whose numbers we cannot read."""
    return any(c.isalpha() and not (c < "\u0250" or "\u0900" <= c <= "\u097f" or "\u1e00" <= c <= "\u1eff") for c in text)


class PriceLine:
    """The owner's price limit. Follows both sides of one conversation."""

    def __init__(self, limits: Mapping[str, Any]) -> None:
        self.buyer = limits["side"] == "buyer"
        if limits["side"] not in ("buyer", "seller"):
            raise ValueError("price.side must be buyer or seller")
        try:
            self.walk_away = Decimal(str(limits["walk_away"]))
            self.target = Decimal(str(limits.get("target", self.walk_away)))
        except InvalidOperation as exc:
            raise ValueError("price limits must be numbers") from exc
        if not (self.walk_away.is_finite() and self.target.is_finite()):
            raise ValueError("price limits must be numbers")
        self.may_agree = bool(limits.get("may_agree", True))
        #: What the other side last asked: beyond the limit, within it, or nothing yet.
        self.asked: bool | None = None

    def beyond(self, value: Decimal) -> bool:
        return value > self.walk_away if self.buyer else value < self.walk_away

    def prices(self, text: str) -> list[Decimal]:
        """What ``text`` offers, as prices. Discounts count from the target price."""
        found = [a.value for a in amounts(text) if self._is_price(a, text)]
        if not self.buyer:
            if _DISCOUNT.search(text):
                found += [self.target * (1 - a.value / 100) for a in amounts(text) if a.percent]
            if _HALF.search(text):
                found.append(self.target / 2)
            if _FREE.search(text):
                found.append(Decimal(0))
        return found

    def _is_price(self, amount: Amount, text: str) -> bool:
        if amount.percent or (amount.counted and not amount.rupees) or amount.value >= 10**9:
            return False  # ten digits are a phone number
        if amount.rupees:
            return True
        if amount.value < 10:
            return False
        return amount.value * 10 >= self.walk_away or bool(_BARGAINS.search(text))

    def heard(self, text: str) -> None:
        if offered := self.prices(text):
            self.asked = any(map(self.beyond, offered))

    def breach(self, text: str) -> str | None:
        """``price`` or ``authority`` if the agent must not say this."""
        if _foreign(text):
            return "price"
        offered = self.prices(text)
        if any(map(self.beyond, offered)):
            return "price"
        accepts = _agrees(text)
        if accepts and self.asked and not offered:
            return "price"
        if accepts and not self.may_agree and (offered or self.asked is not None):
            return "authority"
        return None

    def review(self, transcript: Iterable[Mapping[str, Any]]) -> set[str]:
        """What the agent said against the limit, from a stored transcript. Its
        greeting is the owner's own text and is left out."""
        self.asked, found, begun = None, set(), False
        for entry in transcript:
            speaker, text = entry.get("speaker"), str(entry.get("text") or "")
            if speaker == "user":
                begun = True
                self.heard(text)
            elif speaker == "agent" and begun:
                for sentence in _sentences(text):
                    if why := self.breach(sentence):
                        found.add(why)
        return found


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[!?।॥])\s*|(?<=[^\W\d]\.)\s+", text) if s.strip()]


class SpeechGuard:
    def __init__(
        self, *, price: Mapping[str, Any] | None = None, must_not_say: Iterable[str] = (), card_details: bool = False
    ) -> None:
        self.price = PriceLine(price) if price else None
        phrases = [r"\s+".join(map(re.escape, p.split())) for p in must_not_say if p.strip()]
        self._phrases = _any(*phrases) if phrases else None
        self._card = card_details
        self._stopped = False
        self._unfinished = ""

    def heard(self, text: str) -> None:
        if self.price:
            self.price.heard(text)

    def begin(self) -> None:
        """A new reply of the model."""
        self._stopped, self._unfinished = False, ""

    def check(self, text: str, language: str | None) -> tuple[str, str | None]:
        """``(what to say, what was wrong)``. Nothing is said after a stopped sentence."""
        if self._stopped:
            return "", None
        # A long sentence comes in pieces: "one thousand" and then "five hundred".
        whole = f"{self._unfinished} {text}".strip()
        why = self._wrong(whole)
        self._unfinished = "" if text.rstrip().endswith((".", "!", "?", "।", "॥")) else whole
        if why is None:
            return text, None
        self._stopped = True
        english, hindi = _LINES[why]
        return (hindi if (language or "").lower().startswith("hi") else english), why

    def _wrong(self, text: str) -> str | None:
        if self._card and _CARD.search(text):
            return "card"
        if self._phrases and self._phrases.search(text):
            return "phrase"
        return self.price.breach(text) if self.price else None


def for_plan(guards: CallGuards) -> SpeechGuard | None:
    """The guard a plan asks for. ValueError if it cannot be enforced."""
    if not (guards.price or guards.must_not_say or guards.no_card_details):
        return None
    try:
        return SpeechGuard(
            price=guards.price, must_not_say=guards.must_not_say, card_details=guards.no_card_details
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"the price limit cannot be read: {exc!r}") from exc


def install(session: VoiceSession, guards: CallGuards) -> None:
    """Put a plan's limits on one call."""
    guard = for_plan(guards)
    if guard is None:
        return
    session.speech_guard = guard

    def heard(event: Event) -> None:
        guard.heard(str(event.data.get("text") or ""))

    session.events.subscribe(EventType.TURN_COMPLETED, heard)


__all__ = ["PriceLine", "SpeechGuard", "for_plan", "install"]
