"""Seed the database with demo agents and sample call history.

Creates four agents spanning the languages and roles the platform is pitched on,
plus enough historical calls that the analytics pages have something real to
render.

Usage::

    python -m scripts.seed          # agents + sample history
    python -m scripts.seed --agents-only
    python -m scripts.seed --reset  # wipe this workspace's agents and calls first
    python -m scripts.seed --workspace <id>
"""

from __future__ import annotations

import argparse
import asyncio
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from control_plane.db.models import DEFAULT_WORKSPACE_ID, Agent, Call
from control_plane.db.session import init_db, session_scope
from control_plane.tenancy import with_scope
from core.config.enums import (
    AgentRole,
    CallDirection,
    CallOutcome,
    CallStatus,
    LLMProviderId,
    Personality,
    ResponseLength,
    Sentiment,
    SpeakingStyle,
    STTProviderId,
    TranslationMode,
    TTSProviderId,
)
from core.config.languages import INDIAN_LANGUAGE_CODES
from core.config.schemas import (
    default_llm_chain,
    AgentConfig,
    LanguageConfig,
    ProviderChain,
    ProviderLink,
    VoiceConfig,
)
from core.engine.tools import BUILTIN_TOOL_CONFIGS

#: Deterministic sample data - a demo should look the same every run.
random.seed(20260801)


def _chain(*links: tuple[str, str | None]) -> ProviderChain:
    return ProviderChain(
        links=[ProviderLink(provider=p, model=m, timeout_ms=8_000) for p, m in links]
    )


def demo_agents() -> list[tuple[str, str, AgentConfig]]:
    """Four agents that together exercise every part of the platform."""
    return [
        (
            "Mandarin Sales Qualifier",
            "Outbound B2B lead qualification for the China market.",
            AgentConfig(
                name="Mandarin Sales Qualifier",
                role=AgentRole.LEAD_QUALIFICATION,
                personality=Personality.PROFESSIONAL,
                speaking_style=SpeakingStyle.CONVERSATIONAL,
                response_length=ResponseLength.SHORT,
                goal=(
                    "Find out whether {{company}} is evaluating a voice AI platform "
                    "this quarter, who owns the decision, and book a 20-minute demo."
                ),
                system_prompt=(
                    "You work for Rapid X, which sells a self-hosted voice AI platform "
                    "to enterprises. You are calling {{contact_name}} at {{company}}, "
                    "who downloaded our technical whitepaper last week."
                ),
                conversation_instructions=(
                    "Open by referencing the whitepaper download. Ask about their current "
                    "call volume before mentioning any pricing. If they are not the "
                    "decision maker, ask who is and offer to email them. Never quote a "
                    "price on this call."
                ),
                first_message="您好，请问是{{contact_name}}吗？我是Rapid X的顾问。",
                end_call_message="感谢您的时间，祝您工作顺利，再见。",
                language=LanguageConfig(
                    input_language="zh-CN",
                    output_language="zh-CN",
                    auto_detect=True,
                    detect_candidates=["zh-CN", "en-US"],
                    translation_mode=TranslationMode.MIRROR_CALLER,
                ),
                voice=VoiceConfig(
                    voice_id="zh-CN-XiaoxiaoNeural",
                    voice_name="Xiaoxiao",
                    speed=1.0,
                    expressiveness=0.6,
                ),
                # Azure leads for Mandarin - it is materially better than the
                # English-first providers on both recognition and prosody.
                stt=_chain((STTProviderId.AZURE, "conversation"), (STTProviderId.DEEPGRAM, "nova-2")),
                tts=_chain((TTSProviderId.AZURE, "neural"), (TTSProviderId.ELEVENLABS, "eleven_flash_v2_5")),
                llm=_chain((LLMProviderId.OPENAI, "gpt-4o-mini"), (LLMProviderId.ANTHROPIC, "claude-haiku-4-5")),
                tools=[BUILTIN_TOOL_CONFIGS["end_call"], BUILTIN_TOOL_CONFIGS["transfer_call"]],
                variables={"company": "Acme Logistics", "contact_name": "李经理"},
                temperature=0.6,
                max_tokens=180,
            ),
        ),
        (
            "English Support Desk",
            "Inbound technical support with human escalation.",
            AgentConfig(
                name="English Support Desk",
                role=AgentRole.SUPPORT,
                personality=Personality.EMPATHETIC,
                speaking_style=SpeakingStyle.WARM,
                response_length=ResponseLength.MEDIUM,
                goal="Resolve the caller's issue, or route them to the right specialist.",
                system_prompt=(
                    "You are the first-line support agent for Rapid X. You can help with "
                    "account access, billing questions and basic troubleshooting. "
                    "Anything involving a refund or a security incident goes to a human."
                ),
                conversation_instructions=(
                    "Always confirm you have understood the problem before proposing a fix. "
                    "Ask for the account email early. If the caller sounds frustrated, "
                    "acknowledge it before continuing."
                ),
                first_message="Thanks for calling Rapid X support, this is Ava. What can I help you with?",
                end_call_message="Thanks for calling, and have a great day.",
                language=LanguageConfig(input_language="en-US", output_language="en-US"),
                voice=VoiceConfig(voice_id="21m00Tcm4TlvDq8ikWAM", voice_name="Rachel", stability=0.55),
                stt=_chain((STTProviderId.DEEPGRAM, "nova-3"), (STTProviderId.ASSEMBLYAI, "universal-streaming")),
                tts=_chain((TTSProviderId.ELEVENLABS, "eleven_flash_v2_5"), (TTSProviderId.CARTESIA, "sonic-2")),
                llm=_chain((LLMProviderId.OPENAI, "gpt-4o-mini"), (LLMProviderId.GROQ, "openai/gpt-oss-20b")),
                tools=list(BUILTIN_TOOL_CONFIGS.values()),
                transfer_number="+14155550142",
                temperature=0.7,
            ),
        ),
        (
            "Hindi Appointment Setter",
            "Books clinic appointments in Hindi and Indian English.",
            AgentConfig(
                name="Hindi Appointment Setter",
                role=AgentRole.APPOINTMENT_SETTER,
                personality=Personality.FRIENDLY,
                speaking_style=SpeakingStyle.NATURAL,
                response_length=ResponseLength.SHORT,
                goal="Book the caller into an available appointment slot and confirm it back.",
                system_prompt=(
                    "You are the receptionist for Sunrise Clinic. Available slots are "
                    "weekdays 9am-1pm and 4pm-7pm. Consultations cost 500 rupees."
                ),
                conversation_instructions=(
                    "Offer two specific times rather than asking when they are free. "
                    "Always repeat the agreed date and time back before ending."
                ),
                first_message="नमस्ते, Sunrise Clinic में आपका स्वागत है। मैं आपकी क्या मदद कर सकती हूँ?",
                language=LanguageConfig(
                    input_language="hi-IN",
                    output_language="hi-IN",
                    auto_detect=True,
                    detect_candidates=list(INDIAN_LANGUAGE_CODES),
                ),
                voice=VoiceConfig(voice_id="ritu_hi_customer", voice_name="Ritu"),
                stt=_chain((STTProviderId.SARVAM, "saaras:v4"), (STTProviderId.DEEPGRAM, "nova-3")),
                tts=_chain((TTSProviderId.SARVAM, "bulbul:v4-flash")),
                llm=default_llm_chain(),
                tools=[BUILTIN_TOOL_CONFIGS["end_call"], BUILTIN_TOOL_CONFIGS["get_current_time"]],
            ),
        ),
        (
            "Arabic Receptionist",
            "Right-to-left demo agent for Gulf-market clients.",
            AgentConfig(
                name="Arabic Receptionist",
                role=AgentRole.RECEPTIONIST,
                personality=Personality.FORMAL,
                speaking_style=SpeakingStyle.AUTHORITATIVE,
                response_length=ResponseLength.SHORT,
                goal="Answer common questions and route callers to the right department.",
                system_prompt="You are the main receptionist for a Dubai-based trading company.",
                first_message="مرحباً، كيف يمكنني مساعدتك؟",
                language=LanguageConfig(
                    input_language="ar-AE",
                    output_language="ar-AE",
                    auto_detect=True,
                    detect_candidates=["ar-AE", "en-US"],
                ),
                voice=VoiceConfig(voice_id="ar-AE-FatimaNeural", voice_name="Fatima"),
                stt=_chain((STTProviderId.AZURE, "conversation"), (STTProviderId.OPENAI, "whisper-1")),
                tts=_chain((TTSProviderId.ELEVENLABS, "eleven_multilingual_v2"), (TTSProviderId.AZURE, "neural")),
                llm=_chain((LLMProviderId.OPENAI, "gpt-4o-mini"), (LLMProviderId.GEMINI, "gemini-2.5-flash")),
                tools=[BUILTIN_TOOL_CONFIGS["end_call"], BUILTIN_TOOL_CONFIGS["transfer_call"]],
            ),
        ),
    ]


#: Realistic-looking sample calls so analytics is not an empty state.
_SAMPLE_TRANSCRIPTS = [
    ("Caller confirmed budget approval for Q3 and booked a demo for Thursday.",
     CallOutcome.GOAL_ACHIEVED, Sentiment.POSITIVE),
    ("Caller was busy and asked to be called back next week.",
     CallOutcome.CALLBACK_REQUESTED, Sentiment.NEUTRAL),
    ("Caller asked detailed billing questions; escalated to a human agent.",
     CallOutcome.TRANSFERRED_TO_HUMAN, Sentiment.NEUTRAL),
    ("Caller said they already use a competitor and were not interested.",
     CallOutcome.NOT_INTERESTED, Sentiment.NEGATIVE),
    ("Reached voicemail; no conversation took place.",
     CallOutcome.VOICEMAIL, Sentiment.NEUTRAL),
    ("Appointment booked for Tuesday at 10am and confirmed back to the caller.",
     CallOutcome.GOAL_ACHIEVED, Sentiment.POSITIVE),
]

_PROVIDERS = [
    {"stt": "deepgram", "tts": "elevenlabs", "llm": "openai"},
    {"stt": "azure", "tts": "azure", "llm": "openai"},
    {"stt": "deepgram", "tts": "cartesia", "llm": "groq"},
    {"stt": "sarvam", "tts": "sarvam", "llm": "groq"},
    {"stt": "assemblyai", "tts": "elevenlabs", "llm": "anthropic"},
]


async def seed_calls(agents: list[Agent], count: int = 140) -> int:
    """Generate plausible call history across the last three weeks."""
    now = datetime.now(timezone.utc)
    created = 0

    async with session_scope() as session:
        for i in range(count):
            agent = random.choice(agents)
            config = agent.config
            language = (config.get("language") or {}).get("output_language", "en-US")

            # Weight recent days more heavily - looks like a ramping deployment.
            days_ago = int(abs(random.gauss(0, 6))) % 21
            started = now - timedelta(
                days=days_ago, hours=random.randint(8, 19), minutes=random.randint(0, 59)
            )

            roll = random.random()
            if roll < 0.08:
                status, duration = CallStatus.NO_ANSWER, 0.0
            elif roll < 0.13:
                status, duration = CallStatus.FAILED, 0.0
            elif roll < 0.17:
                status, duration = CallStatus.BUSY, 0.0
            else:
                status = CallStatus.COMPLETED
                duration = round(random.uniform(35, 340), 1)

            summary, outcome, sentiment = random.choice(_SAMPLE_TRANSCRIPTS)
            connected = status == CallStatus.COMPLETED

            turns = max(1, int(duration / 22)) if connected else 0
            latency = round(random.uniform(520, 1150), 1) if connected else 0.0
            providers = random.choice(_PROVIDERS)

            cost_llm = round(duration * 0.00042, 6)
            cost_tts = round(duration * 0.00061, 6)
            cost_stt = round(duration * 0.00010, 6)
            cost_tel = round(duration / 60 * 0.014, 6)

            session.add(
                Call(
                    workspace_id=agent.workspace_id,
                    agent_id=agent.id,
                    direction=CallDirection.OUTBOUND,
                    status=status,
                    phone_number=f"+1415555{random.randint(1000, 9999)}",
                    started_at=started,
                    answered_at=started if connected else None,
                    ended_at=started + timedelta(seconds=duration),
                    duration_s=duration,
                    summary=summary if connected else None,
                    outcome=outcome if connected else CallOutcome.UNREACHABLE,
                    sentiment=sentiment if connected else Sentiment.NEUTRAL,
                    turns=turns,
                    interruptions=random.randint(0, max(1, turns // 3)),
                    avg_latency_ms=latency,
                    cost_total=round(cost_llm + cost_tts + cost_stt + cost_tel, 6),
                    cost_breakdown={
                        "llm": cost_llm, "tts": cost_tts,
                        "stt": cost_stt, "telephony": cost_tel,
                    },
                    providers_used=providers,
                    language=language,
                    error="SIP trunk returned 486 Busy Here" if status == CallStatus.FAILED else None,
                    created_at=started,
                    metrics={
                        "duration_s": duration,
                        "turns": turns,
                        "latency": {
                            "avg_response_ms": latency,
                            "p95_response_ms": round(latency * 1.4, 1),
                        },
                        "turn_detail": [
                            {
                                "turn": t,
                                "endpoint_ms": round(random.uniform(60, 180), 1),
                                "llm_ttft_ms": round(random.uniform(180, 480), 1),
                                "tts_ttfb_ms": round(random.uniform(120, 340), 1),
                                "response_ms": round(random.uniform(480, 1200), 1),
                            }
                            for t in range(turns)
                        ],
                    },
                )
            )
            created += 1

    return created


async def run(*, reset: bool, agents_only: bool) -> None:
    await init_db()

    async with session_scope() as session:
        if reset:
            await session.execute(delete(Call))
            await session.execute(delete(Agent))
            print("cleared existing agents and calls")

        existing = {
            row.name for row in (await session.execute(select(Agent))).scalars().all()
        }

        created: list[Agent] = []
        for name, description, config in demo_agents():
            if name in existing:
                print(f"  = {name} (already exists)")
                continue
            agent = Agent(
                name=name,
                description=description,
                config=config.model_dump(mode="json"),
            )
            session.add(agent)
            created.append(agent)
            print(f"  + {name}")

        await session.flush()

    async with session_scope() as session:
        all_agents = list((await session.execute(select(Agent))).scalars().all())

    if not agents_only and all_agents:
        count = await seed_calls(all_agents)
        print(f"\nseeded {count} sample calls across {len(all_agents)} agents")

    print("\nDone. Start the API with:  uvicorn control_plane.main:app --reload")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed demo data")
    parser.add_argument("--reset", action="store_true", help="delete existing data first")
    parser.add_argument("--agents-only", action="store_true", help="skip sample call history")
    parser.add_argument(
        "--workspace",
        default=DEFAULT_WORKSPACE_ID,
        help="workspace id to work in (%(default)s is the one local development uses)",
    )
    args = parser.parse_args()

    with with_scope(args.workspace):
        asyncio.run(run(reset=args.reset, agents_only=args.agents_only))


if __name__ == "__main__":
    main()
