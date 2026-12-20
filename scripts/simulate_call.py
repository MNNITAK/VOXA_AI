"""Drive a simulated call through the live-monitoring pipeline.

Runs a real :class:`VoiceSession` against in-memory providers and streams its
events to the control plane exactly as the worker does — so the Live Monitor
page can be demonstrated, and the whole monitoring path verified, without a SIP
trunk or a single provider credential.

Usage::

    python -m scripts.simulate_call
    python -m scripts.simulate_call --agent-id <id> --turns 6
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from control_plane.db.models import DEFAULT_WORKSPACE_ID, Agent, Call
from control_plane.db.session import init_db, session_scope
from control_plane.security.calltoken import mint_call_token
from control_plane.tenancy import with_scope
from control_plane.tenancy.queries import require_scoped
from core.config.schemas import AgentConfig, ProviderChain, ProviderLink
from core.config.settings import get_settings
from core.engine.session import VoiceSession
from core.providers.registry import DictCredentialResolver
from core.utils.logging import configure_logging
from tests import fakes
from worker.delivery import Delivery
from worker.reporter import MonitorReporter

CREDENTIALS = DictCredentialResolver(
    {"fake_stt": "x", "backup_stt": "x", "fake_tts": "x", "backup_tts": "x",
     "fake_llm": "x", "backup_llm": "x"}
)

#: A short scripted conversation so the transcript reads like a real call.
SCRIPT = [
    ("Hi, I saw your whitepaper about voice agents.",
     "Thanks for taking my call. Are you looking at this for inbound support or outbound sales?"),
    ("Mostly outbound, we run about two thousand calls a week.",
     "That's a good fit. Are you evaluating platforms this quarter, or is it further out?"),
    ("This quarter, we want something running before September.",
     "Understood. Would a twenty minute technical walkthrough on Thursday work for you?"),
    ("Thursday afternoon works.",
     "Perfect, I'll send an invite for two o'clock. Anything specific you want covered?"),
    ("Mainly how failover works if a provider goes down.",
     "I'll make sure we cover that in detail. Thanks for your time today."),
]


def demo_config(name: str) -> AgentConfig:
    """An agent wired to the in-memory providers."""
    def chain(primary: str, fallback: str) -> ProviderChain:
        return ProviderChain(
            links=[
                ProviderLink(provider=primary, timeout_ms=4_000),
                ProviderLink(provider=fallback, timeout_ms=4_000),
            ]
        )

    return AgentConfig(
        name=name,
        role="lead_qualification",
        goal="Qualify the lead and book a technical walkthrough.",
        first_message="Hello, this is the Voice OS demo agent. Do you have a moment?",
        end_call_message="Thanks again, goodbye.",
        stt=chain("fake_stt", "backup_stt"),
        tts=chain("fake_tts", "backup_tts"),
        llm=chain("fake_llm", "backup_llm"),
    )


async def run(agent_id: str | None, turns: int, force_failover: bool) -> None:
    settings = get_settings()
    fakes.reset_fakes()
    await init_db()

    name = "Simulated Agent"
    resolved_agent_id = agent_id

    async with session_scope() as session:
        agent = (
            await require_scoped(session, Agent, agent_id)
            if agent_id
            else (await session.execute(select(Agent).limit(1))).scalar_one_or_none()
        )
        if agent:
            name = agent.name
            resolved_agent_id = agent.id

    config = demo_config(name)
    call_id = str(uuid.uuid4())
    call_token, call_token_hash = mint_call_token()

    # Create the call row up front, exactly as the launcher does. Without it
    # the worker's end-of-call report has nothing to write to, and the call
    # never appears in history.
    async with session_scope() as session:
        session.add(
            Call(
                id=call_id,
                agent_id=resolved_agent_id,
                direction="outbound",
                status="in_progress",
                phone_number="+14155550199",
                room_name=f"sim-{call_id[:8]}",
                started_at=__import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ),
                call_metadata={"simulated": True},
                call_token_hash=call_token_hash,
            )
        )

    # Feed the scripted replies to the fake model.
    fakes.FakeLLM.replies = [reply for _, reply in SCRIPT[:turns]]
    fakes.FakeTTS.chunk_delay_s = 0.03  # stretch playback so it looks live

    reporter = MonitorReporter(
        url := f"http://127.0.0.1:{settings.api_port}",
        service_token=settings.service_token,
        call_token=call_token,
        delivery=Delivery(url, settings.service_token, settings.worker_spool_dir),
    )
    await reporter.start()

    session = VoiceSession(
        call_id=call_id,
        config=config,
        credentials=CREDENTIALS,
        phone_number="+14155550199",
    )
    await reporter.attach(session)

    print(f"\n  Simulated call {call_id[:8]} — open http://localhost:3000/monitor\n")

    # A consumer is required for played_ms to advance, which is what barge-in
    # truncation is measured against.
    frame = int(session.output_format.bytes_per_second * 0.02)
    stop = asyncio.Event()

    async def transport() -> None:
        while not stop.is_set():
            session.read_audio_nowait(frame)
            await asyncio.sleep(0.02)

    pump = asyncio.create_task(transport())

    try:
        await session.start()
        await asyncio.sleep(2.0)

        for index, (caller_line, _) in enumerate(SCRIPT[:turns]):
            stream = fakes.FakeSTT.last_stream or fakes.BackupSTT.last_stream
            if stream is None:
                break

            print(f"  caller: {caller_line}")
            stream.inject(caller_line)

            # Silence keeps the VAD and turn detector ticking.
            for _ in range(10):
                await session.push_audio(fakes.quiet(20))
                await asyncio.sleep(0.02)

            await asyncio.sleep(2.6)

            if force_failover and index == 1:
                print("  ! simulating a primary LLM outage")
                fakes.FakeLLM.fail = True

            if index == 2:
                # Talk over the agent to exercise barge-in.
                print("  ! caller interrupts")
                for _ in range(20):
                    await session.push_audio(fakes.tone(20))
                    await asyncio.sleep(0.02)
                await asyncio.sleep(1.0)

        await session.end_call("demo_complete")

    finally:
        stop.set()
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)

        summary = session.metrics.summary()
        await reporter.report_call_ended(
            call_id,
            {
                "status": "completed",
                "transcript": [e.to_dict() for e in session.context.transcript],
                "events": [e.to_dict() for e in session.events.history()],
                "metrics": {
                    **summary,
                    "providers": {
                        "stt": session.stt_chain.active_provider,
                        "tts": session.tts_chain.active_provider,
                        "llm": session.llm_chain.active_provider,
                    },
                },
                "summary": "Simulated qualification call — walkthrough booked for Thursday.",
                "outcome": "goal_achieved",
                "sentiment": "positive",
                "extracted": {"meeting": "Thursday 2pm", "weekly_call_volume": "2000"},
                "language": session.context.active_language,
            },
        )
        await reporter.aclose()
        await session.aclose()

        print(f"\n  Done — {summary['turns']} turns, "
              f"{summary['latency']['avg_response_ms']}ms avg response, "
              f"{summary['interruptions']} interruption(s), "
              f"failovers={summary['failovers']}\n")


def main() -> None:
    configure_logging(level="WARNING")
    parser = argparse.ArgumentParser(description="Simulate a call for the live monitor")
    parser.add_argument("--agent-id", help="Use this agent's name")
    parser.add_argument("--turns", type=int, default=5)
    parser.add_argument(
        "--workspace",
        default=DEFAULT_WORKSPACE_ID,
        help="workspace id to work in (%(default)s is the one local development uses)",
    )
    parser.add_argument(
        "--no-failover", action="store_true", help="Do not simulate a provider outage"
    )
    args = parser.parse_args()

    with with_scope(args.workspace):
        asyncio.run(run(args.agent_id, args.turns, not args.no_failover))


if __name__ == "__main__":
    main()
