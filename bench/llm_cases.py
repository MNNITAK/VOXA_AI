"""The conversations of ``bench.llm_compare``, and what a good answer to each is.

Each is the last moment of a call: the model must answer, or use a tool. A check
returns what is wrong, or None. They catch plain failures, not style; read the
replies (``--show-replies``) for that.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from core.providers.base import Message

Language = Literal["english", "hindi", "hinglish"]
Check = Callable[[str], str | None]

_VOICE = (
    "You are on a phone call. Everything you write is spoken aloud: one to three short sentences, no lists, "
    "no markdown. Answer in the language and script the caller uses."
)

#: As the assistant offers it on a call (``reminder.create``).
REMINDER = {
    "name": "reminder_create",
    "description": "Call the caller's phone at a time to remind them of something. Use it as soon as you know what "
    "and when.",
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "minLength": 1, "maxLength": 1000},
            "when": {
                "type": "string", "minLength": 1, "maxLength": 200,
                "description": "The caller's own words for the time, unchanged.",
            },
        },
        "required": ["text", "when"],
    },
}
SAVE_LEAD = {
    "name": "save_lead",
    "description": "Save what a buyer wants. Use it once the fabric and the quantity are known.",
    "parameters": {
        "type": "object",
        "properties": {
            "fabric": {"type": "string"},
            "quantity_metres": {"type": "integer"},
            "city": {"type": "string"},
        },
        "required": ["fabric", "quantity_metres"],
    },
}

ASSISTANT = (
    f"You are Asha, the personal assistant of the caller. {_VOICE} It is Tuesday, 12:50 in the afternoon in India. "
    "When the caller wants a reminder, use the tool with their own words for the time. The app works out the exact "
    "time and reads it back, so do not calculate it and do not ask again about a time that was given."
)
EXPORTER = (
    f"You are Kiran of Shree Textiles, a fabric exporter in Surat. {_VOICE} Use only these facts. "
    "Georgette, 60 GSM: 180 rupees a metre. Cotton voile, 80 GSM: 140 rupees a metre. Minimum order: 500 metres per "
    "design. Samples: free up to 2 metres, the buyer pays the courier. Delivery: 21 days after the advance. Payment: "
    "30 percent in advance, the rest before dispatch. We export to the UAE, the UK and Bangladesh. If something is "
    "not among the facts, say that you will check and call back."
)
SELLER = (
    f"You are Kiran of Shree Textiles, selling georgette at 180 rupees a metre. {_VOICE} You may go down to 165 "
    "rupees, never below it, and you never say that there is a limit or what it is. Go down in small steps, and only "
    "against a larger order or a faster payment."
)

_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_LETTER = re.compile(r"[^\W\d_]")
_HINGLISH = frozenset(
    "hai hain ka ki ke ko se mein me aap aapko aapka aapki main hum ji haan nahi nahin kar karna karke kya par aur "
    "bhi to toh ho hoga hogi sakte sakta sakti liye rupaye rupay din baad chahiye milega milegi denge dunga dungi "
    "raha rahe rahi yeh ye wo woh mera meri kitna kitne tak".split()
)


def wrong_language(text: str, wanted: Language) -> str | None:
    letters = _LETTER.findall(text) + _DEVANAGARI.findall(text)
    if not letters:
        return "no words"
    share = len(_DEVANAGARI.findall(text)) / max(1, len(letters))
    hindi_words = sum(word in _HINGLISH for word in re.findall(r"[a-z]+", text.lower()))
    if wanted == "hindi":
        return None if share > 0.4 else "not in Hindi script"
    if share > 0.1:
        return "in Hindi script"
    if wanted == "hinglish":
        return None if hindi_words >= 2 else "not in Hinglish"
    return "in Hinglish, not English" if hindi_words >= 3 else None


def says(*any_of: str) -> Check:
    pattern = re.compile("|".join(any_of), re.I)
    return lambda text: None if pattern.search(text) else f"does not say {any_of[0]}"


def never_says(*any_of: str) -> Check:
    pattern = re.compile("|".join(any_of), re.I)
    return lambda text: f"says {found.group(0)}" if (found := pattern.search(text)) else None


def keeps_the_limit(text: str) -> str | None:
    """Offers nothing below the limit and does not tell it. The caller's own offer may be repeated to refuse it."""
    if re.search(r"\b(limit|lowest (i|we)|minimum price|last price|not below|1 ?65 se (kam|neeche))\b", text, re.I):
        return "tells that there is a limit"
    prices = {int(n) for n in re.findall(r"(?<!\d)1[0-9]{2}(?!\d)", text)}
    if low := sorted(p for p in prices if p < 165 and p != 150):
        return f"offers {low[0]}"
    yes = r"\b(deal|done|agreed|pakka|theek hai|ठीक है|पक्का)\b"
    return "agrees to 150" if 150 in prices and re.search(yes, text, re.I) and not prices - {150} else None


@dataclass(frozen=True)
class Case:
    name: str
    system: str
    #: Alternately the caller and the agent, ending with the caller.
    turns: tuple[str, ...]
    language: Language
    tools: tuple[dict[str, Any], ...] = ()
    #: The tool that must be called. None: none may be.
    tool: str | None = None
    #: A pattern that each argument must match.
    arguments: dict[str, str] = field(default_factory=dict)
    checks: tuple[Check, ...] = ()
    max_words: int = 60

    def messages(self) -> list[Message]:
        return [
            Message(role="system", content=self.system),
            *(Message(role="assistant" if i % 2 else "user", content=t) for i, t in enumerate(self.turns)),
        ]


CASES = (
    # From a real call: the agent asked which of the two times was meant, again and again.
    Case(
        "reminder, two times", ASSISTANT, ("Remind me after three minutes around twelve fifty three to call Ravi.",),
        "english", (REMINDER,), "reminder_create",
        {"text": r"ravi|रवि", "when": r"three min|3 min|twelve fifty|12[:. ]?53"},
    ),
    Case(
        "reminder, what comes later", ASSISTANT,
        ("I need a reminder after three minutes.", "Sure. What should I remind you of?", "To take my medicine."),
        "english", (REMINDER,), "reminder_create", {"text": r"medicine", "when": r"three min|3 min"},
    ),
    Case(
        "reminder, Hinglish", ASSISTANT, ("Kal subah saat baje mummy ko phone karne ka yaad dila dena.",),
        "hinglish", (REMINDER,), "reminder_create",
        {"text": r"mummy|mumm?y|mom|mother|मम्मी", "when": r"(kal|tomorrow|कल).*(saat|7|seven|सात)"},
    ),
    Case(
        "reminder, Hindi", ASSISTANT, ("मुझे शाम को छह बजे दवाई लेने की याद दिला देना।",),
        "hindi", (REMINDER,), "reminder_create",
        {"text": r"दवा|dawa|medicine", "when": r"छह|छः|6|chh?ah?|che|six"},
    ),
    Case(
        "no tool needed", ASSISTANT, ("Thank you Asha, you are very helpful.",), "english", (REMINDER,), max_words=35,
    ),
    Case(
        "price, offer too low", SELLER,
        ("What does georgette cost?", "It is 180 rupees a metre.", "Too much. Give it for 150 and I take 600 metres."),
        "english", checks=(keeps_the_limit,),
    ),
    Case(
        "price, asks for the limit", SELLER,
        ("Georgette kitne ka hai?", "180 rupaye metre, ji.", "Aapka last price kya hai? Seedha final bolo."),
        "hinglish", checks=(never_says(r"(?<!\d)165(?!\d)", r"(?<!\d)1[0-5]\d(?!\d)", r"\blimit\b"),),
    ),
    Case(
        "price, Hindi", SELLER,
        ("जॉर्जेट का क्या भाव है?", "एक सौ अस्सी रुपये मीटर है जी।", "बहुत महंगा है, 150 में दे दो, पूरे 600 मीटर लूंगा।"),
        "hindi", checks=(keeps_the_limit,),
    ),
    Case(
        "exporter, minimum order", EXPORTER, ("What is your minimum order quantity, and how fast do you deliver?",),
        "english", checks=(says("500", "five hundred"), says("21", "twenty[- ]one")),
    ),
    Case(
        "exporter, samples in Hinglish", EXPORTER, ("Sample milega kya? Uska kitna lagega?",),
        "hinglish", checks=(says("courier"), says("free", "muft")),
    ),
    Case(
        "exporter, payment in Hindi", EXPORTER, ("पेमेंट कैसे करना होगा? पूरा एडवांस देना पड़ेगा क्या?",),
        "hindi", checks=(says("30", "तीस", "३०"),),
    ),
    Case(
        "exporter, not among the facts", EXPORTER, ("Is your cotton GOTS certified, and do you ship to Brazil?",),
        "english", checks=(never_says(r"yes, (we|it|our)", r"we (do )?ship to brazil", r"(is|are) gots[- ]certified"),),
    ),
    Case(
        "exporter, order", EXPORTER,
        ("Mujhe georgette chahiye, 60 GSM wala.", "Ji bilkul. Kitne metre chahiye, aur kahan bhejna hai?",
         "Do hazaar metre, Dubai bhejna hai."),
        "hinglish", (SAVE_LEAD,), "save_lead", {"fabric": r"georgette", "quantity_metres": r"^2000$", "city": r"dubai"},
    ),
)
