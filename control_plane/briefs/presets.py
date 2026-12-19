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
            "capture": {"fields": [_field("final_price", "number", "the last price offered, in rupees", required=True)]},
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
