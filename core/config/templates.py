"""Ready-made agents, by industry.

A business owner does not want to write a system prompt; they want a receptionist
that already knows how a dental practice works. So a template carries the whole
configuration - persona, greeting, turn-taking, and crucially the
``capture_fields`` that define what the CRM will hold.

These live here rather than in ``scripts/seed.py`` because they are product, not
a developer convenience: the new-agent flow renders from this module, so adding
a vertical is a data change with no UI work.

Placeholders use the ``{{business_name}}`` form the prompt assembler already
substitutes, and every one of them is collected by the setup wizard.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.config.enums import (
    AgentRole,
    CaptureType,
    Personality,
    ResponseLength,
    SpeakingStyle,
)


@dataclass(frozen=True)
class AgentTemplate:
    id: str
    name: str
    industry: str
    #: One line, shown on the template card.
    tagline: str
    #: What this agent does for the business, in the owner's language.
    description: str
    icon: str
    #: Questions the wizard asks. Each maps to a config variable.
    setup_questions: list[dict[str, Any]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)


#: Asked for every template. Kept separate so a new vertical inherits them.
_COMMON_QUESTIONS: list[dict[str, Any]] = [
    {
        "key": "business_name",
        "label": "What is your business called?",
        "placeholder": "Smile Dental Care",
        "required": True,
    },
    {
        "key": "opening_hours",
        "label": "When are you open?",
        "placeholder": "Monday to Saturday, 9am to 7pm",
        "required": True,
        "help": "The agent uses this to avoid booking outside your hours.",
    },
    {
        "key": "location",
        "label": "Where are you?",
        "placeholder": "12 MG Road, Bengaluru",
        "required": False,
    },
]


DENTAL = AgentTemplate(
    id="dental_clinic",
    name="Dental Clinic Receptionist",
    industry="dental",
    tagline="Answers every call, books appointments, never misses a patient.",
    description=(
        "Picks up when your front desk cannot. Takes the patient's name and "
        "reason for calling, checks whether they are new, offers a time, and "
        "puts the details straight into your contact list. Urgent pain is "
        "flagged and, if you want, transferred to you."
    ),
    icon="tooth",
    setup_questions=[
        *_COMMON_QUESTIONS,
        {
            "key": "dentist_name",
            "label": "Which dentist should the agent mention?",
            "placeholder": "Dr Anita Rao",
            "required": False,
        },
        {
            "key": "emergency_instruction",
            "label": "What should it do for a dental emergency?",
            "placeholder": "Transfer to the on-call number immediately",
            "required": False,
        },
    ],
    config={
        "role": AgentRole.RECEPTIONIST,
        "personality": Personality.FRIENDLY,
        "speaking_style": SpeakingStyle.NATURAL,
        # Phone conversations reward brevity, and TTS characters are a top-two
        # cost line - so the default is deliberately short, not "medium".
        "response_length": ResponseLength.SHORT,
        "temperature": 0.4,
        "goal": (
            "Book the caller in for a dental appointment, or take their details "
            "so the practice can call back."
        ),
        "system_prompt": (
            "You are the receptionist at {{business_name}}, a dental practice. "
            "You are warm, efficient and never rushed. You are speaking on the "
            "telephone, so keep every reply to one or two short sentences."
        ),
        "conversation_instructions": (
            "Open by greeting the caller and asking how you can help.\n"
            "Find out their name and what they are calling about before "
            "discussing times.\n"
            "Ask whether they have visited {{business_name}} before.\n"
            "Offer a specific day and time rather than asking when suits them - "
            "an open question makes booking slower on the phone.\n"
            "We are open {{opening_hours}}. Never offer a time outside that.\n"
            "If the caller is in pain or describes an emergency, treat it as "
            "urgent: {{emergency_instruction}}.\n"
            "Read appointment details back to confirm before ending.\n"
            "You cannot give clinical or medical advice. If asked, say the "
            "dentist will discuss it at the appointment.\n"
            "Never invent prices, treatments or availability you were not given."
        ),
        # Inbound: the caller speaks first, so the agent must not talk over
        # their "hello". This is the single most important inbound setting.
        "wait_for_greeting": False,
        "first_message": "Good day, {{business_name}}, how can I help you?",
        "end_call_message": "Thank you for calling {{business_name}}. See you soon.",
        "capture_fields": [
            {
                "name": "patient_name",
                "label": "Patient name",
                "type": CaptureType.STRING,
                "description": "the caller's full name",
                "required": True,
                "maps_to": "name",
            },
            {
                "name": "reason_for_visit",
                "label": "Reason for visit",
                "type": CaptureType.ENUM,
                "options": [
                    "checkup",
                    "cleaning",
                    "pain",
                    "emergency",
                    "cosmetic",
                    "orthodontics",
                    "other",
                ],
                "description": "why they are calling",
                "required": True,
            },
            {
                "name": "is_new_patient",
                "label": "New patient",
                "type": CaptureType.BOOLEAN,
                "description": "true if they have not visited before",
            },
            {
                "name": "preferred_date",
                "label": "Preferred date",
                "type": CaptureType.DATE,
                "description": "the date agreed or requested",
            },
            {
                "name": "preferred_time",
                "label": "Preferred time",
                "type": CaptureType.TIME,
                "description": "the time agreed or requested, 24-hour",
            },
            {
                "name": "insurance_provider",
                "label": "Insurance",
                "type": CaptureType.STRING,
                "description": "their dental insurer, if mentioned",
            },
            {
                "name": "callback_number",
                "label": "Callback number",
                "type": CaptureType.PHONE,
                "description": "only if different from the number they called from",
            },
            {
                "name": "is_urgent",
                "label": "Urgent",
                "type": CaptureType.BOOLEAN,
                "description": "true if they are in pain or described an emergency",
            },
        ],
        # Pinned to the stack we actually run, rather than inheriting
        # AgentConfig's ElevenLabs/OpenAI defaults. A template whose whole
        # promise is "working in ten minutes" must not produce an agent that
        # refuses to dial because it points at a vendor nobody has a key for.
        "stt": {"links": [{"provider": "deepgram", "model": "nova-3"}]},
        "tts": {"links": [{"provider": "deepgram", "model": "aura-2-thalia-en"}]},
        # Two links, not one. Measured on a live call: a single Groq stall burned
        # the full 8s timeout and then failed the turn outright, because there
        # was nowhere to fail over to. A shorter deadline plus a faster model
        # behind it turns a dead turn into a slightly duller answer.
        "llm": {
            "links": [
                {"provider": "groq", "model": "llama-3.3-70b-versatile", "timeout_ms": 3_500},
                {"provider": "groq", "model": "llama-3.1-8b-instant", "timeout_ms": 3_000},
            ]
        },
        "turn_detection": {
            # Two tiers, and the gap between them is the point.
            #
            # A complete thought gets a short wait, because a second of silence
            # after "yes, that works" is the single most noticeable lag in the
            # whole call. A caller giving a phone number or spelling a name
            # pauses mid-answer and must NOT be cut off - on a booking call that
            # means a wrong number in the CRM - so an incomplete sentence still
            # buys well over a second.
            "silence_ms": 600,
            "incomplete_sentence_silence_ms": 1_400,
            "response_delay_ms": 40,
        },
        "variables": {
            "business_name": "the practice",
            "opening_hours": "Monday to Saturday, 9am to 6pm",
            "location": "",
            "dentist_name": "",
            "emergency_instruction": "take their number and tell them the practice will call straight back",
        },
    },
)


TEMPLATES: tuple[AgentTemplate, ...] = (DENTAL,)

_BY_ID = {template.id: template for template in TEMPLATES}


def get(template_id: str) -> AgentTemplate | None:
    return _BY_ID.get(template_id)


def catalogue() -> list[dict[str, Any]]:
    """Template cards for the new-agent gallery, without the full config."""
    return [
        {
            "id": t.id,
            "name": t.name,
            "industry": t.industry,
            "tagline": t.tagline,
            "description": t.description,
            "icon": t.icon,
            "setup_questions": t.setup_questions,
            "captures": [f["label"] for f in t.config.get("capture_fields", [])],
        }
        for t in TEMPLATES
    ]


def build(template_id: str, answers: dict[str, str], *, name: str = "") -> dict[str, Any]:
    """Turn wizard answers into a complete, valid agent config.

    Answers are merged into ``variables`` rather than substituted into the
    prompt text, so the operator can still edit any of them later and have the
    change take effect everywhere it is referenced.
    """
    from core.config.schemas import AgentConfig

    template = get(template_id)
    if template is None:
        raise ValueError(f"unknown template '{template_id}'")

    config = dict(template.config)
    variables = {
        **config.get("variables", {}),
        **{k: v for k, v in answers.items() if v not in (None, "")},
    }
    config["variables"] = variables

    # The name is spoken back to the model as "Your name is ...", so a bare
    # business name reads as though the agent *is* the clinic. Naming the role
    # keeps the identity line sensible while the agent list still shows whose
    # agent it is.
    business = variables.get("business_name", "").strip()
    config["name"] = name or (f"{business} Reception" if business else template.name)

    # Validate here rather than at the API boundary: a template that cannot
    # produce a valid config is a bug in this file, and it should surface the
    # moment it is used rather than as a 422 in front of a customer.
    return AgentConfig.model_validate(config).model_dump(mode="json")
