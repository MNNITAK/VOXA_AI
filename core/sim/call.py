"""Run one whole call headlessly: the real :class:`VoiceSession`, a fake phone."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from core.briefs.plan import CallGuards
from core.config.enums import CallStatus
from core.config.schemas import AgentConfig, LanguageConfig
from core.engine import guards as speech_guards
from core.engine.analysis import analyse_call
from core.engine.events import Event, EventType
from core.engine.session import VoiceSession
from core.engine.tools.context import ConnectorDispatcher, ToolHandler
from core.providers.chain import BREAKERS
from core.sim.agent import AgentBrain
from core.sim.caller import Caller
from core.sim.line import FRAME_S, Latency, SimLine, registered
from core.sim.providers import SIM_CREDENTIALS, with_sim_providers
from core.sim.vtime import wait_until

EndedBy = Literal["caller", "agent"]


def sim_agent_config(**overrides: Any) -> AgentConfig:
    """A minimal agent for tests. ``SimCall`` swaps the provider chains itself."""
    return AgentConfig(
        **{
            "name": "Sim Agent",
            "goal": "Help the caller.",
            "first_message": "Hello, this is the Voxa assistant.",
            "language": LanguageConfig(input_language="en-IN", output_language="en-IN"),
            **overrides,
        }
    )


@dataclass
class SimResult:
    """Everything a test may want to know about a finished simulated call."""

    call_id: str
    ended_by: EndedBy
    #: The call record the worker would report; feed it to ``finalise()``.
    payload: dict[str, Any]
    events: list[Event]
    dtmf: str
    transfers: list[str]
    #: Caller stops talking → first agent audio, for each exchange.
    response_gaps_ms: list[float]
    #: What the agent did while the phone was still ringing, when nobody could
    #: hear it: speech and silence prompts. Anything here is an engine bug.
    while_ringing: list[Event]
    #: The closed session, for assertions this class does not cover.
    session: VoiceSession = field(repr=False)
    line: SimLine = field(repr=False)

    @property
    def transcript(self) -> list[tuple[str, str]]:
        return [(e["speaker"], e["text"]) for e in self.payload["transcript"]]

    def lines(self, speaker: str) -> list[str]:
        """``speaker`` is ``agent`` or ``user``."""
        return [text for who, text in self.transcript if who == speaker]

    def agent_said(self, pattern: str) -> bool:
        return any(re.search(pattern, text, re.IGNORECASE) for text in self.lines("agent"))

    def of_type(self, event_type: EventType) -> list[Event]:
        return [e for e in self.events if e.type == event_type]

    @property
    def tools(self) -> list[str]:
        return [e.data["tool"] for e in self.of_type(EventType.TOOL_CALL_STARTED)]

    @property
    def metrics(self) -> dict[str, Any]:
        return self.payload["metrics"]

    @property
    def cost_usd(self) -> float:
        return self.metrics["cost"]["total"]

    @property
    def duration_s(self) -> float:
        return self.metrics["duration_s"]


class SimCall:
    """One call between a configured agent and a simulated caller.

    Runs on any loop; use :func:`core.sim.vtime.run_virtual` (or
    ``in_virtual_time`` from an async test) unless you want to wait for it.
    """

    def __init__(
        self,
        config: AgentConfig,
        brain: AgentBrain,
        caller: Caller,
        *,
        call_id: str | None = None,
        phone_number: str = "+919800000001",
        direction: str = "outbound",
        metadata: dict[str, Any] | None = None,
        extra_context: str | None = None,
        first_message_interruptible: bool = True,
        latency: Latency | None = None,
        tools: dict[str, ToolHandler] | None = None,
        connector_dispatcher: ConnectorDispatcher | None = None,
        on_session: Callable[[VoiceSession, SimLine], None] | None = None,
        analyse: bool = True,
        answered: asyncio.Event | None = None,
        ring_s: float = 0.0,
        guards: CallGuards | None = None,
    ) -> None:
        self.call_id = call_id or str(uuid.uuid4())
        self.config = config
        self.caller = caller
        self.phone_number = phone_number
        self.direction = direction
        self.metadata = metadata or {}
        self.extra_context = extra_context
        self.first_message_interruptible = first_message_interruptible
        self.tools = tools or {}
        self.connector_dispatcher = connector_dispatcher
        #: Called before the session starts; install guards, DTMF handlers
        #: (``line.on("sip_dtmf_received", ...)``) or event subscribers here.
        self.on_session = on_session
        self.analyse = analyse
        #: Set when the callee picks up. The session starts at once, as the
        #: worker's does, but no caller and no inbound audio exist until then.
        #: None means the line is already up, or rings for ``ring_s`` first.
        self.answered = answered
        self.ring_s = ring_s
        self.guards = guards or CallGuards()
        self.line = SimLine(self.call_id, brain, latency or Latency())

    async def run(self) -> SimResult:
        for key in BREAKERS.all():
            if key.endswith(f":sim:{self.line.key}"):  # a previous call with this id
                BREAKERS.reset(key)
        with registered(self.line) as line:
            session = VoiceSession(
                call_id=self.call_id,
                config=with_sim_providers(self.config, line.key),
                credentials=SIM_CREDENTIALS,
                call_control=line,
                phone_number=self.phone_number,
                metadata=self.metadata,
                direction=self.direction,
                extra_context=self.extra_context,
                first_message_interruptible=self.first_message_interruptible,
                await_answer=self.direction == "outbound",
            )
            speech_guards.install(session, self.guards)
            for name, handler in self.tools.items():
                session.tools.register(name, handler)
            session.tools.set_connector_dispatcher(self.connector_dispatcher)
            events: list[Event] = []
            session.events.subscribe(None, events.append)
            if self.on_session is not None:
                self.on_session(session, line)
            answered = self.answered
            if answered is None:
                answered = asyncio.Event()
                if self.ring_s:
                    asyncio.get_running_loop().call_later(self.ring_s, answered.set)
                else:
                    answered.set()
                    session.mark_answered()  # before any audio, as on a line that is already up
            line.on("sip_dtmf_received", lambda _event: session.note_keypress())
            while_ringing: list[Event] = []

            def unheard(event: Event) -> None:
                if not answered.is_set():
                    while_ringing.append(event)

            session.events.subscribe(EventType.AGENT_SPEECH_STARTED, unheard)
            session.events.subscribe(EventType.SILENCE_TIMEOUT, unheard)

            async def talk() -> None:
                await answered.wait()
                session.mark_answered()
                await self.caller.run(session, line)

            media = asyncio.create_task(self._media(session, line, answered), name="sim-media")
            engine = asyncio.create_task(self._engine(session), name="sim-engine")
            caller = asyncio.create_task(talk(), name="sim-caller")
            hung_up = asyncio.create_task(line.hung_up.wait(), name="sim-hangup")
            tasks = (media, engine, caller, hung_up)
            try:
                waiting = set(tasks)
                while not (engine.done() or hung_up.done()):
                    done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()  # a broken script or pump fails the call
                ended_by: EndedBy = "agent" if engine.done() else "caller"
                status = session.status if engine.done() else CallStatus.COMPLETED
                payload = await self._payload(session, status)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await session.aclose()

            return SimResult(
                call_id=self.call_id,
                ended_by=ended_by,
                payload=payload,
                events=events,
                dtmf=line.dtmf,
                transfers=list(line.transfers),
                response_gaps_ms=list(line.response_gaps_ms),
                while_ringing=while_ringing,
                session=session,
                line=line,
            )

    @staticmethod
    async def _engine(session: VoiceSession) -> None:
        await session.start()
        while session.state.value != "ended":
            await asyncio.sleep(0.05)
        closed = await wait_until(
            lambda: any(e.type is EventType.SESSION_ENDED for e in session.events.history()), timeout_s=5.0
        )
        assert closed, "the agent ended the call, but the session never finished closing"

    @staticmethod
    async def _media(session: VoiceSession, line: SimLine, answered: asyncio.Event) -> None:
        """Both directions at exactly real-time rate, 20 ms at a time.

        While the phone rings the agent's audio is consumed and lost, and
        nothing arrives from the other side.
        """
        loop = asyncio.get_running_loop()
        out_bytes = int(session.output_format.bytes_per_second * FRAME_S)
        started, tick = loop.time(), 0
        while True:
            heard = session.read_audio_nowait(out_bytes)
            if answered.is_set():
                if heard:
                    line.on_agent_audio()
                await session.push_audio(line.next_frame())
            tick += 1
            await asyncio.sleep(started + tick * FRAME_S - loop.time())

    async def _payload(self, session: VoiceSession, status: str) -> dict[str, Any]:
        """Same shape as ``worker.agent._finalise`` (a test keeps them aligned)."""
        session.metrics.finalise()
        text = session.context.transcript_text()
        analysis: dict[str, Any] = {}
        if self.analyse and text.strip():
            analysis = await analyse_call(session.llm_chain, self.config, text)
        metrics = session.metrics.summary()
        metrics["providers"] = {
            "stt": session.stt_chain.active_provider,
            "tts": session.tts_chain.active_provider,
            "llm": session.llm_chain.active_provider,
        }
        follow_up = {"follow_up": analysis["follow_up"]} if analysis.get("follow_up") else {}
        return {
            "status": str(status),
            "transcript": [entry.to_dict() for entry in session.context.transcript],
            "events": [event.to_dict() for event in session.events.history()],
            "metrics": metrics,
            "summary": analysis.get("summary"),
            "outcome": analysis.get("outcome"),
            "sentiment": analysis.get("sentiment"),
            "extracted": {**(analysis.get("extracted") or {}), **follow_up},
            "error": None,
            "language": session.context.active_language,
        }
