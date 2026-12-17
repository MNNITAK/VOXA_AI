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
from core.config.languages import INDIAN_LANGUAGE_CODES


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


#: Asked by every *vertical* template. Kept separate so a new industry
#: inherits them. The general template below asks its own set, because what a
#: vertical can assume (a clinic always has opening hours) a general business
#: cannot.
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


#: The stack every template ships with: Sarvam hears and speaks the Indian
#: languages, Deepgram backs up hearing. The greeting is English, so the agent
#: opens in Indian English and then follows the caller's language.
_INDIAN_STACK: dict[str, Any] = {
    "stt": {
        "links": [
            {"provider": "sarvam", "model": "saaras:v4", "timeout_ms": 5_000},
            {"provider": "deepgram", "model": "nova-3", "timeout_ms": 5_000},
        ]
    },
    "tts": {"links": [{"provider": "sarvam", "model": "bulbul:v4-flash", "timeout_ms": 6_000}]},
    "language": {
        "input_language": "en-IN",
        "output_language": "en-IN",
        "auto_detect": True,
        "detect_candidates": list(INDIAN_LANGUAGE_CODES),
        "translation_mode": "mirror_caller",
    },
}


GENERAL = AgentTemplate(
    id="general_business",
    name="General business",
    industry="general",
    tagline="Describe your business in your own words and get an agent that knows it.",
    description=(
        "The starting point for any business. Rather than assuming an industry, "
        "it asks what you do and puts your own description in front of the "
        "model on every call. It answers, works out what the caller needs, and "
        "captures their details so you can follow up."
    ),
    icon="building",
    #: Two required questions, and one of them is a paragraph. Everything else
    #: is optional and has a default that reads as a sensible instruction when
    #: left blank - a business signing up should not have to answer six
    #: questions before it can hear its own agent.
    setup_questions=[
        {
            "key": "business_name",
            "label": "What is your business called?",
            "placeholder": "Aether",
            "required": True,
        },
        {
            "key": "business_description",
            "label": "What does your business do?",
            "placeholder": (
                "We are an augmented reality gaming platform. Players use their "
                "phone to play location-based games in their own city. We sell "
                "monthly subscriptions and run events for schools and companies."
            ),
            "required": True,
            "multiline": True,
            "help": (
                "Plain English, as much as you like. This goes to your agent on "
                "every call, so anything you would tell a new hire belongs here — "
                "what you sell, what it costs, what you do not do."
            ),
        },
        {
            "key": "caller_intents",
            "label": "What do people usually call about?",
            "placeholder": "Pricing, booking a company event, help with their account",
            "required": False,
            "multiline": True,
            "help": "Optional. It shapes the questions your agent asks first.",
        },
        {
            "key": "opening_hours",
            "label": "When are you open?",
            "placeholder": "Monday to Saturday, 9am to 10pm",
            "required": False,
            "help": "Leave blank if you have no fixed hours.",
        },
        {
            "key": "location",
            "label": "Where are you?",
            "placeholder": "Allahabad",
            "required": False,
        },
        {
            "key": "escalation",
            "label": "What should it do when it cannot help?",
            "placeholder": "Take their number and tell them the team will call back",
            "required": False,
        },
    ],
    config={
        "role": AgentRole.RECEPTIONIST,
        "personality": Personality.FRIENDLY,
        "speaking_style": SpeakingStyle.NATURAL,
        "response_length": ResponseLength.SHORT,
        "temperature": 0.4,
        "goal": (
            "Understand what the caller needs, answer it from what you know "
            "about the business, and take their details so the business can "
            "follow up."
        ),
        # The owner's own words are quoted rather than paraphrased into a
        # persona. A general agent has no industry knowledge to fall back on,
        # so the description IS its knowledge, and the boundary around it has
        # to be explicit or the model fills the gaps itself.
        "system_prompt": (
            "You are the voice assistant for {{business_name}}. This is what "
            "the business does, in the owner's own words:\n\n"
            "{{business_description}}\n\n"
            "You are speaking on the telephone, so keep every reply to one or "
            "two short sentences. Everything you say about the business must "
            "come from the description above."
        ),
        "conversation_instructions": (
            "Open by greeting the caller and asking how you can help.\n"
            "Find out who you are speaking to and what they need before going "
            "into detail.\n"
            "Callers usually want: {{caller_intents}}.\n"
            "Our hours are {{opening_hours}}. Never promise anything outside "
            "them.\n"
            "If the caller asks where we are: {{location}}.\n"
            "Before the call ends, make sure you have their name and a number "
            "we can reach them on.\n"
            "If you are asked something the description does not cover, say you "
            "will have someone confirm it rather than guessing.\n"
            "When you cannot help: {{escalation}}.\n"
            "Never invent prices, availability, or services you were not given."
        ),
        "wait_for_greeting": False,
        "first_message": "Hello, {{business_name}}, how can I help you?",
        "end_call_message": "Thank you for calling {{business_name}}. Goodbye.",
        # Deliberately industry-neutral. `reason_for_call` is a free string
        # rather than an enum because the whole point of this template is that
        # we do not know the business, and an enum we invented would silently
        # discard every answer that did not match it.
        "capture_fields": [
            {
                "name": "caller_name",
                "label": "Name",
                "type": CaptureType.STRING,
                "description": "the caller's full name",
                "required": True,
                "maps_to": "name",
            },
            {
                "name": "reason_for_call",
                "label": "Reason for call",
                "type": CaptureType.STRING,
                "description": "why they called, in a few words",
                "required": True,
            },
            {
                "name": "callback_number",
                "label": "Callback number",
                "type": CaptureType.PHONE,
                "description": "only if different from the number they called from",
            },
            {
                "name": "email",
                "label": "Email",
                "type": CaptureType.EMAIL,
                "description": "their email address, if given",
                "maps_to": "email",
            },
            {
                "name": "company",
                "label": "Company",
                "type": CaptureType.STRING,
                "description": "the company they are calling from, if mentioned",
                "maps_to": "company",
            },
            {
                "name": "preferred_time",
                "label": "Best time to call back",
                "type": CaptureType.STRING,
                "description": "when they said they are available, in their words",
            },
            {
                "name": "needs_follow_up",
                "label": "Needs follow-up",
                "type": CaptureType.BOOLEAN,
                "description": "true if someone from the business has to call them back",
            },
        ],
        # Same stack as the vertical templates, and for the same reason: an
        # agent that cannot dial on day one defeats a ten-minute setup.
        **_INDIAN_STACK,
        "llm": {
            "links": [
                {"provider": "groq", "model": "llama-3.3-70b-versatile", "timeout_ms": 3_500},
                {"provider": "groq", "model": "llama-3.1-8b-instant", "timeout_ms": 3_000},
            ]
        },
        "turn_detection": {
            "silence_ms": 600,
            "incomplete_sentence_silence_ms": 1_400,
            "response_delay_ms": 40,
        },
        # Every optional answer has a default that reads as a working
        # instruction, because `build()` only overwrites a variable when the
        # answer is non-empty. A blank default would leave "Our hours are ."
        # in the prompt.
        "variables": {
            "business_name": "the business",
            "business_description": "A business that takes enquiries by phone.",
            "caller_intents": "general enquiries about the business",
            "opening_hours": "not fixed — check before promising a time",
            "location": "say you will have someone confirm the address",
            "escalation": "take their name and number and tell them someone will call back",
        },
    },
)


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
        **_INDIAN_STACK,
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


#: General first — it is the right answer for almost everyone, and a vertical
#: is the exception. The funnel defaults to whichever entry is `general`.
TEMPLATES: tuple[AgentTemplate, ...] = (GENERAL, DENTAL)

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
