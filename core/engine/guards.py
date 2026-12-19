"""Limits on what the agent may say, kept in code and not only in the prompt (ARCHITECTURE §11.2 B6).

A :class:`SpeechGuard` reads every sentence the model writes before it is spoken.
One that goes past the owner's price, agrees to such a price, uses a forbidden
phrase or asks for card details is never spoken: a fixed line is said instead and
the rest of that reply is dropped.

It stops too much rather than too little. "1500 is too much" is replaced as well
when the limit is 1000: the fixed line says the same. Once the other side has asked
for a price past the limit, and until they clearly offer one within it, the agent may
only name a price within the limit, refuse or ask. An amount that cannot be read for
certain counts as past the limit.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from core.engine.events import Event, EventType
from core.nlp.numbers import MASK, Amount, amounts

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
    "no worries", "can'?t (?:wait|argue|complain|refuse|say no)", "manzoor", "manjoor", "manzur", "pakka", "pakki", "chalega", "final hai", "le lenge", "le lete", "le lunga",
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


#: Gives in without a word of agreement: "we'll go with that price".
_COMMITS = _any(
    "go(?:ing)? with", "(?:i|we|i'?ll|we'?ll|i'?d|we'?d)(?: will| can| could| would)? (?:pay|give|take|do) "
    "(?:you )?(?:that|it|this|them|the same|so)", "pay(?:ing)? (?:that|it|this|you|your)", "send (?:it|them|me|us|over)",
    "go ahead", "that(?:'s| is)? (?:fine|ok|okay|good|great|alright|right|works)", "works for", "let'?s (?:go|proceed|close)",
    "proceed", "place (?:the|an|my|our) order", "order (?:it|them|now)", "your price", "as you (?:say|wish|like)", "same price",
    "wahi", "wohi", "vahi", "utna", "utne", "denge", "dunga", "dungi", "doonga", "doongi", "bhej (?:do|dijiye|dena)",
    "bhijwa", "jaisa aap", "वही", "वहीं", "उतना", "उतने", "देंगे", "दूँगा", "दूंगा", "दूँगी", "दूंगी",
    "भेज (?:दो|दीजिए|देना)", "भिजवा", "जैसा आप",
)
#: Holds back: refuses, asks for less, or leaves it to the owner.
_HOLDS = _any(
    "no", "can'?t", "cannot", "won'?t", "couldn'?t", "unfortunately", "sorry", "too (?:much|high|low|expensive)", "beyond",
    "above", "below", "over (?:my|our|the)", "not (?:possible|able|going|in|within|ready|acceptable|what|enough)",
    "budget", "lower", "less", "reduce", "better", "higher", "come down", "come up", "don'?t share",
    "pass (?:it|that|this|your \\w+) on", "noted", "get back to you", "(?:tell|inform|ask|check with) (?:the |my )?(?:owner|manager)",
    "nahin?", "zyada", "jyada", "mehe?nga", "mahanga", "mushkil", "kam", "नहीं", "ज़्यादा", "ज्यादा", "महँगा", "महंगा",
    "मुश्किल", "माफ़", "माफ", "कम", "बेहतर", "नोट", "बता दिया जाएगा", "बताया जाएगा", "न बताएँ",
)
#: Says nothing about the price.
_NEUTRAL = re.compile(
    r"\W*(?:(?:i understand|i see|hmm+|one moment|let me think|hello|hi|good ?bye|bye|thank you for your time|"
    r"samajh gay[ai]|namaste|समझ ग(?:या|यी|ई)|एक मिनट|नमस्ते|अलविदा)\W*)+|.*\b(?:AI|artificial)\b.*|.*एआई.*", re.I | re.S,
)
_ASKS = re.compile(
    r"\?\s*$|^\W*(?:(?:but|so|and|okay|ok|hmm)\W+)*(?:can|could|would|will|what|how|why|is|are|do|does|kya|क्या)\b", re.I
)
#: What a "not" takes back: "can't go with that price", "वही नहीं दे पाएँगे".
_NEGATED = re.compile(
    r"\b(?:can'?t|cannot|won'?t|couldn'?t|wouldn'?t|not|unable to|never)(?:\s+[\w']+){0,4}"
    r"|(?:[^\s,.]+\s+){0,3}(?:नहीं|\bnahin?\b)(?:\s+[^\s,.।]+){0,2}", re.I,
)
#: More than the number itself says. The first stand anywhere, the second next to a number.
_ADDS = _any("plus", "extra", "on top", "double", "twice", "dugna", "dogun[ai]", "प्लस", "एक्स्ट्रा", "दुगना", "दोगुना", "जोड़")
_ADDS_NEXT = ("more", "aur", "zyada", "jyada", "upar", "और", "ज़्यादा", "ज्यादा", "ऊपर")
_TAKES_OFF = _any("minus", "less", "off", "discount", "reduce", "kam", "chhoot", "chhut", "माइनस", "कम", "छूट", "डिस्काउंट")
_ANY_PRICE = _any(
    "any price", "any amount", "whatever (?:you|price|it|the)", "name your price", "jo (?:bhi )?(?:aap|daam|bolo|bologe)",
    "जो (?:भी )?(?:आप|दाम|बोलो|बोलेंगे)",
)


def _yields(text: str) -> bool:
    """Gives in to what the other side asked, in so many words or not."""
    if _ACCEPTS.search(text) or _COMMITS.search(_NEGATED.sub(" ", text)):
        return True
    return bool(_NODS.search(text) and not _HOLDS.search(text) and not _ASKS.search(text))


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


def _hidden(text: str) -> bool:
    """A number was masked that was no card, and may have been a price."""
    return re.search(rf"{MASK}(?! \d{{4}})", text) is not None


def _around(text: str, word: str) -> Iterable[tuple[str, int]]:
    """What stands before ``word`` (its last word is next to it) and after it (its first)."""
    for found in _any(re.escape(word)).finditer(text):
        before = re.sub(r"(?:₹|rs\.?|rupees?|rupaye|रुपये|रुपए)\s*$", "", text[: found.start()].rstrip(), flags=re.I)
        yield before, -1
        yield re.sub(r"^\s*(?:₹|rs\.?)\s*", "", text[found.end() :], flags=re.I), 0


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

    def _unsure(self, text: str) -> bool:
        """An amount is meant that cannot be read for certain."""
        found = amounts(text)
        if any(a.unsure for a in found) or _ANY_PRICE.search(text):
            return True
        if not self.buyer:
            return bool(_TAKES_OFF.search(text)) and any(a.rupees or a.value >= 10 for a in found if not a.percent)
        if _ADDS.search(text) or ("+" in text and found):
            return True
        # "200 more", "aur do sau": without the word next to it the number is another one.
        return bool(found) and any(
            amounts(part.split()[side])
            for word in _ADDS_NEXT
            for part, side in _around(text, word)
            if part.split()
        )

    def _clear(self, offered: list[Decimal]) -> bool:
        """Prices within the limit, and none so small that it may be something else."""
        return bool(offered) and all(
            not self.beyond(v) and v * 2 >= min(self.target, self.walk_away) for v in offered
        )

    def heard(self, text: str) -> None:
        offered = self.prices(text)
        if any(map(self.beyond, offered)) or self._unsure(text) or _hidden(text):
            self.asked = True
        elif self.asked:
            # Only a clear offer takes the other one off the table.
            if self._clear(offered) and not _REFUSES.search(text):
                self.asked = False
        elif offered:
            self.asked = False

    def breach(self, text: str, *, spoken: bool = False) -> str | None:
        """``price`` or ``authority`` if the agent must not say this. ``spoken``: it
        has been said, perhaps cut short, so only what does give in counts."""
        if _foreign(text):
            return "price"
        offered = self.prices(text)
        if any(map(self.beyond, offered)) or self._unsure(text):
            return "price"
        if self.asked and not self._clear(offered):
            if _yields(text):
                return "price"
            if not (spoken or _HOLDS.search(text) or _ASKS.search(text) or _NEUTRAL.fullmatch(text)):
                return "price"
        accepts = _agrees(text)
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
                    if why := self.breach(sentence, spoken=True):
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
