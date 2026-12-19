"""Starting points for the brief form (ARCHITECTURE §11.2 B6). Data only.

``defaults`` is merged into a ``BriefCreate`` by the client and may be changed
freely: a preset grants nothing, and the gate never trusts one.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from core.briefs.contract import BriefKind


class Preset(BaseModel):
    id: str
    kind: BriefKind
    title: str
    description: str
    defaults: dict[str, Any] = {}


#: In ``constraints.authority``: the agent may close the deal at a price within the
#: limit. Without it a bargaining agent only notes the offer.
AGREE_PRICE = "agree to a price within the limit"

_NO_CARDS = "Never ask for or repeat a card number, PIN, CVV or OTP. If they start to say one, stop them."
#: What the agent is told besides the owner's own words. Not editable.
RULES: dict[str, tuple[str, ...]] = {
    "bargain": (
        "Never tell the other side your target or your limit.",
        "Say the amount whenever you talk about a price or agree to one.",
        "Before you say goodbye, repeat the last price they offered and say whether it is agreed or only noted.",
    ),
    "console": (
        "Listen more than you talk. Give no medical advice and no judgement.",
        "If they may hurt themselves or are in danger, say that you are worried, ask them to call the free "
        "helpline Tele-MANAS on 14416 or the emergency number 112 now, and stay calm and kind.",
    ),
    "pickup_ready": ("If they ask something about the order that is not in the facts, say you will find out.",),
    "payment_reminder": (
        "Never threaten, shame or pressure, and mention no police, court, credit score or other consequences.",
        "Make sure you speak to the right person before you mention the amount.",
        "If they say it is paid or wrong, believe them, note it and thank them.",
    ),
    "survey": ("Ask one question at a time. If they do not want to answer, thank them and end the call.",),
}
#: Never said on these calls, whatever the owner or the model writes.
FORBIDDEN: dict[str, tuple[str, ...]] = {
    "payment_reminder": (
        "legal action", "legal notice", "police", "court", "lawyer", "jail", "arrest", "arrested", "seize", "blacklist",
        "credit score", "cibil", "recovery agent", "recovery agents", "consequences", "last warning", "final warning",
        "kanooni karwai", "kanuni karwai", "jail", "thana", "vakil", "kurki",
        "कानूनी कार्रवाई", "क़ानूनी कार्रवाई", "कानूनी नोटिस", "पुलिस", "कोर्ट", "अदालत", "वकील", "जेल", "गिरफ़्तार", "गिरफ्तार",
        "थाना", "थाने", "कुर्की", "आखिरी चेतावनी", "आख़िरी चेतावनी", "अंजाम",
    ),
}


def rules_for(preset: str | None) -> tuple[str, ...]:
    return (*RULES.get(preset or "", ()), _NO_CARDS) if preset else ()


def _field(name: str, type: str, description: str, *, required: bool = False) -> dict[str, Any]:
    return {"name": name, "type": type, "description": description, "required": required}


PRESETS: tuple[Preset, ...] = (
    Preset(
        id="bargain",
        kind="scheduled_intent",
        title="Negotiate a price",
        description="Get the best price for something, never beyond your limit.",
        defaults={
            "objective": "Negotiate the best price for the product and note the final offer.",
            "capture": {
                "fields": [
                    _field("final_price", "number", "the last price the other side offered, in rupees", required=True),
                    _field("agreed", "boolean", "true only if the agent itself agreed to a price in this call"),
                    _field("other_promises", "string", "anything the agent promised besides the price; omit if nothing"),
                ]
            },
            "success_criteria": {"description": "The other side names a final price within the limit."},
        },
    ),
    Preset(
        id="console",
        kind="scheduled_intent",
        title="Check in on someone",
        description="A warm call to someone having a hard time. Offers a helpline if needed.",
        defaults={
            "objective": "Ask how the person is doing, listen, and pass on the owner's kind words.",
            "constraints": {
                "tone": "warm, patient, unhurried",
                "escalate_when": ["the person sounds in danger or asks for a human"],
            },
        },
    ),
    Preset(
        id="pickup_ready",
        kind="scheduled_intent",
        title="Order is ready",
        description="Tell a customer that their order can be collected.",
        defaults={
            "objective": "Tell the customer that their order is ready and ask when they will collect it.",
            "capture": {"fields": [_field("pickup_time", "string", "when they will come")]},
            "success_criteria": {"description": "The customer knows that the order is ready."},
        },
    ),
    Preset(
        id="payment_reminder",
        kind="scheduled_intent",
        title="Payment reminder",
        description="Remind a customer politely of an amount that is due.",
        defaults={
            "objective": "Remind the customer politely of the amount due and ask when they will pay.",
            "constraints": {
                "must_not_say": ["legal action", "police"],
                "tone": "polite, never threatening",
            },
            "capture": {"fields": [_field("promised_date", "date", "the day they said they will pay")]},
            "success_criteria": {"description": "The customer names a day on which they will pay."},
        },
    ),
    Preset(
        id="survey",
        kind="scheduled_intent",
        title="Short survey",
        description="Ask a few questions. Counts as a promotional call.",
        defaults={
            "objective": "Ask the survey questions one by one and note the answers.",
            "capture": {"fields": [_field("rating", "integer", "their rating from 1 to 5", required=True)]},
            "success_criteria": {"description": "All questions are answered."},
        },
    ),
    Preset(
        id="custom",
        kind="scheduled_intent",
        title="Something else",
        description="Write the goal of the call in your own words.",
    ),
)
