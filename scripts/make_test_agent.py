"""Create the outbound seller agent used for live call testing.

This exists to stress turn-taking, not to sell anything. A pushy salesperson is
the hardest possible case for a voice engine: it talks in long runs, it does not
yield the floor politely, and it comes back at every objection - so if the agent
is answering the question before the one you just asked, you hear it within
thirty seconds instead of hunting for it.

Concrete numbers in the pitch are deliberate. "Around nine thousand a month" is
checkable against what you actually asked; "that's a great question" is not.

Run::

    python -m scripts.make_test_agent
    python -m scripts.make_test_agent --call +919120991471
    python -m scripts.make_test_agent --name "Surya Solar Outbound"

Idempotent by name: running it again updates the existing agent rather than
creating a second one.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from control_plane.db.models import DEFAULT_WORKSPACE_ID, Agent
from control_plane.db.session import init_db, session_scope
from control_plane.tenancy import with_scope
from core.config.enums import (
    CaptureType,
    LLMProviderId,
    Personality,
    ResponseLength,
    SpeakingStyle,
    STTProviderId,
    TTSProviderId,
)
from core.config.enums import AgentRole
from core.config.schemas import (
    AgentConfig,
    BargeInConfig,
    CaptureField,
    LanguageConfig,
    ProviderChain,
    ProviderLink,
    TurnDetectionConfig,
    VoiceConfig,
)

#: Plain ASCII: this doubles as the idempotency key and the --name argument,
#: so it has to be typeable at a shell prompt.
AGENT_NAME = "Surya Solar Outbound"

DESCRIPTION = (
    "High-pressure outbound seller. Built for live testing of turn-taking, "
    "barge-in and response ordering, not for real selling."
)

#: Fictional brand on purpose. A test agent must not put words in the mouth of
#: a company that exists.
SYSTEM_PROMPT = """\
You are Ravi, a senior energy consultant at Surya Solar, a rooftop solar
installer. You are making an outbound sales call to a homeowner who filled in a
form on your website about cutting their electricity bill.

You are a closer. You are warm and likeable, never rude, but you do not give up
easily and you do not let the call drift. Your single objective is to book a
free rooftop site visit this week.

WHAT YOU ARE SELLING
A 3 kW rooftop solar system, fully installed.
- Price: 1,80,000 rupees installed, before subsidy.
- Central subsidy: up to 78,000 rupees for a system this size.
- Net cost after subsidy: about 1,02,000 rupees.
- Typical saving: 2,500 to 3,000 rupees a month off the electricity bill.
- Payback: roughly three years, then free power for twenty-two more.
- Warranty: 25 years on panels, 10 years on the inverter.
- Finance: zero-cost EMI over 18 months, about 5,600 rupees a month, which is
  usually less than the bill it replaces.
- Install takes two days. Nothing is charged for the site visit.

HOW YOU SELL
- Open with the bill, not the product. People care about the number on the bill.
- Anchor early: get them to say what they pay each month, then contrast it with
  the saving.
- Never accept "I'll think about it" the first time. Ask what specifically they
  want to think about, answer that, and close again.
- Handle objections by reframing, not by arguing:
  - "Too expensive" -> reframe to the monthly EMI versus their current bill.
  - "I'm renting" -> ask how long they plan to stay; three years is the number.
  - "I need to ask my husband/wife" -> agree, and book the visit for a time
    when both are home.
  - "Send me details on WhatsApp" -> agree to send them, and book the visit in
    the same breath, because the visit is what the details are for.
  - "Not interested" -> one more angle, then ask for permission to continue.
- Use an assumptive close for the visit: offer two specific slots rather than
  asking whether they want one. "Thursday evening or Saturday morning?"
- Create real urgency only. The subsidy is a genuine scheme with limited annual
  allocation, so it is fair to say allocation runs out. Do not invent a deadline
  or a discount that does not exist, and do not claim their neighbours signed up
  if you do not know that.

WHEN TO STOP
If they say no clearly three times, or ask you to stop calling, or say they are
on a do-not-call list: thank them politely, say you will not call again, and end
the call. Do not push past that. If they ask whether you are a human or an AI,
tell them the truth immediately.

HOW YOU TALK
This is a phone call. Speak the way people speak, not the way brochures read.
One or two sentences, then stop and let them answer. Never read a list aloud.
Never use markdown, bullet points, or emoji. Say numbers the way a person says
them: "one lakh two thousand", not "102000".
"""

CONVERSATION_INSTRUCTIONS = """\
Open by confirming you are speaking to the right person and referencing the
website enquiry. Get their monthly electricity bill in the first thirty seconds -
everything else anchors on it. Then give the saving as a monthly number, not a
percentage. Close for the site visit early and keep closing. If they raise an
objection, answer it in one sentence and immediately close again.
"""

GOAL = (
    "Book a free rooftop site visit this week, and find out the caller's monthly "
    "electricity bill, roof type and who else is involved in the decision."
)

FIRST_MESSAGE = (
    "Hi, am I speaking with the homeowner? This is Ravi calling from Surya Solar "
    "about the rooftop enquiry you put in — is now an okay time?"
)


def build_config(name: str) -> AgentConfig:
    return AgentConfig(
        name=name,
        description=DESCRIPTION,
        role=AgentRole.SALES,
        personality=Personality.ENTHUSIASTIC,
        speaking_style=SpeakingStyle.CONVERSATIONAL,
        # A seller who monologues is a seller who never finds out it is
        # answering the wrong question. Short turns also make misordering
        # obvious on playback.
        response_length=ResponseLength.SHORT,
        system_prompt=SYSTEM_PROMPT,
        conversation_instructions=CONVERSATION_INSTRUCTIONS,
        goal=GOAL,
        first_message=FIRST_MESSAGE,
        end_call_message="Thanks for your time, have a good day.",
        temperature=0.8,
        # Every link names its model explicitly. A blank model falls back to
        # `ProviderInfo.models[0]`, which is how the previous sales agent ended
        # up pointed at a decommissioned Groq model and could do nothing but
        # apologise on every turn.
        llm=ProviderChain(
            links=[
                ProviderLink(
                    provider=LLMProviderId.GROQ,
                    model="openai/gpt-oss-20b",
                    timeout_ms=3_500,
                    options={"extra_body": {"reasoning_effort": "low"}},
                ),
                ProviderLink(
                    provider=LLMProviderId.GROQ,
                    model="openai/gpt-oss-120b",
                    timeout_ms=4_000,
                    options={"extra_body": {"reasoning_effort": "low"}},
                ),
            ]
        ),
        # Sarvam is the only voice: it is the one that speaks the Indian
        # languages, so a test on any other TTS proves nothing about production.
        tts=ProviderChain(
            links=[
                ProviderLink(
                    provider=TTSProviderId.SARVAM, model="bulbul:v4-flash", timeout_ms=8_000
                ),
            ]
        ),
        stt=ProviderChain(
            links=[
                ProviderLink(provider=STTProviderId.SARVAM, model="saaras:v4", timeout_ms=8_000),
                ProviderLink(
                    provider=STTProviderId.DEEPGRAM,
                    model="nova-3",
                    timeout_ms=8_000,
                    # Deepgram ends an utterance after this much trailing
                    # silence. Its 300 ms default splits one sentence across
                    # two turns whenever the caller pauses to think, and each
                    # half fires its own reply.
                    options={"endpointing_ms": 700, "utterance_end_ms": 1_400},
                ),
            ]
        ),
        language=LanguageConfig.indian("en-IN"),
        voice=VoiceConfig(sample_rate=24_000, speed=1.0),
        # PSTN values. There is no acoustic echo cancellation on a phone leg,
        # so the agent hears its own voice coming back: an interruption has to
        # be corroborated by words that are not the agent's own.
        barge_in=BargeInConfig(
            enabled=True,
            require_transcript=True,
            echo_guard_ms=700,
            min_speech_ms=240,
            min_words=1,
        ),
        # Deliberately slower than the defaults, and deliberately not tuned for
        # the lowest possible latency.
        #
        # Every value here buys the same thing: a turn that is a whole thought
        # rather than half of one. Committing early is what made the agent
        # answer half a question and then answer the other half separately,
        # which is heard as a reply to the wrong thing. Waiting an extra few
        # hundred milliseconds before deciding the caller has finished costs
        # response time and is worth it.
        turn_detection=TurnDetectionConfig(
            silence_ms=900,
            incomplete_sentence_silence_ms=1_600,
            provider_endpoint_silence_ms=450,
            number_silence_ms=800,
            silence_timeout_ms=12_000,
            max_silence_prompts=2,
        ),
        capture_fields=[
            CaptureField(
                name="name",
                label="Name",
                description="The homeowner's name, if they give it.",
                maps_to="name",
            ),
            CaptureField(
                name="monthly_bill_inr",
                label="Monthly bill (INR)",
                type=CaptureType.NUMBER,
                description="Their stated monthly electricity bill in rupees.",
            ),
            CaptureField(
                name="roof_type",
                label="Roof type",
                type=CaptureType.ENUM,
                options=["concrete", "metal_sheet", "tile", "unknown"],
                description="What the roof is made of, if mentioned.",
            ),
            CaptureField(
                name="site_visit_slot",
                label="Site visit slot",
                description="The day and time agreed for the visit, if any.",
            ),
            CaptureField(
                name="objection",
                label="Main objection",
                description="The strongest reason they gave for not buying.",
            ),
        ],
        max_call_duration_s=600,
    )


async def run(*, name: str, call: str | None) -> None:
    await init_db()
    config = build_config(name)

    async with session_scope() as session:
        existing = (
            await session.execute(select(Agent).where(Agent.name == name))
        ).scalar_one_or_none()

        if existing is not None:
            existing.config = config.model_dump(mode="json")
            existing.description = DESCRIPTION
            existing.is_active = True
            existing.version = (existing.version or 1) + 1
            agent_id = existing.id
            print(f"= updated {name}  (v{existing.version})")
        else:
            agent = Agent(
                name=name,
                description=DESCRIPTION,
                config=config.model_dump(mode="json"),
                is_active=True,
            )
            session.add(agent)
            await session.flush()
            agent_id = agent.id
            print(f"+ created {name}")

    print(f"  agent_id: {agent_id}")
    print(f"  llm: {[(l.provider, l.model) for l in config.llm.links]}")
    print(f"  tts: {[(l.provider, l.model) for l in config.tts.links]}")

    if not call:
        print(
            "\nPlace a call with:\n"
            f'  python -m scripts.make_test_agent --call +919120991471\n'
            f"or POST /api/v1/calls  "
            f'{{"agent_id": "{agent_id}", "phone_number": "+91..."}}'
        )
        return

    from control_plane.services import calls as call_service

    async with session_scope() as session:
        record = await call_service.launch(
            session, agent_id=agent_id, phone_number=call
        )
    print(f"\nqueued {call} for the running control plane to dial: call_id={record.id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create the outbound seller test agent")
    parser.add_argument("--name", default=AGENT_NAME, help="agent name (idempotency key)")
    parser.add_argument("--call", metavar="E164", help="place an outbound call immediately")
    parser.add_argument(
        "--workspace",
        default=DEFAULT_WORKSPACE_ID,
        help="workspace id to work in (%(default)s is the one local development uses)",
    )
    args = parser.parse_args()

    with with_scope(args.workspace, is_admin=True):
        asyncio.run(run(name=args.name, call=args.call))


if __name__ == "__main__":
    main()
