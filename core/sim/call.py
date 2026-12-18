"""Run one whole call headlessly: the real :class:`VoiceSession`, a fake phone."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from core.config.enums import CallStatus
from core.config.schemas import AgentConfig, LanguageConfig
from core.engine.analysis import analyse_call
from core.engine.events import Event, EventType
from core.engine.session import VoiceSession
from core.engine.tools.context import ConnectorDispatcher, ToolHandler
from core.sim.agent import AgentBrain
from core.sim.caller import Caller
from core.sim.line import FRAME_S, Latency, SimLine, registered
from core.sim.providers import SIM_CREDENTIALS, with_sim_providers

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


async def _unstick_monitor(session: VoiceSession) -> None:
    """Free a session whose monitor loop is waiting for itself.

    When the engine hangs up from its monitor loop (caller silence, maximum
    duration), ``aclose()`` cancels and gathers that same task and never
    returns. Nothing here changes what the call did; it only lets the loop
    close. Remove once ``aclose()`` skips the current task
    (``test_known_engine_gap_*`` in ``tests/test_sim.py``).
    """
    await asyncio.sleep(0.05)
    task = session._monitor_task
    waiter = getattr(task, "_fut_waiter", None)
    if task is not None and not task.done() and task in getattr(waiter, "_children", ()):
        asyncio.Future.cancel(waiter)
        await asyncio.wait({task})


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
        latency: Latency | None = None,
        tools: dict[str, ToolHandler] | None = None,
        connector_dispatcher: ConnectorDispatcher | None = None,
        on_session: Callable[[VoiceSession, SimLine], None] | None = None,
        analyse: bool = True,
    ) -> None:
        self.call_id = call_id or str(uuid.uuid4())
        self.config = config
        self.caller = caller
        self.phone_number = phone_number
        self.direction = direction
        self.metadata = metadata or {}
        self.tools = tools or {}
        self.connector_dispatcher = connector_dispatcher
        #: Called before the session starts; install guards, DTMF handlers
        #: (``line.on("sip_dtmf_received", ...)``) or event subscribers here.
        self.on_session = on_session
        self.analyse = analyse
        self.line = SimLine(self.call_id, brain, latency or Latency())

    async def run(self) -> SimResult:
        with registered(self.line) as line:
            session = VoiceSession(
                call_id=self.call_id,
                config=with_sim_providers(self.config, line.key),
                credentials=SIM_CREDENTIALS,
                call_control=line,
                phone_number=self.phone_number,
                metadata=self.metadata,
                direction=self.direction,
            )
            for name, handler in self.tools.items():
                session.tools.register(name, handler)
            session.tools.set_connector_dispatcher(self.connector_dispatcher)
            events: list[Event] = []
            session.events.subscribe(None, events.append)
            if self.on_session is not None:
                self.on_session(session, line)
            if hasattr(session, "answered_at"):
                # ARCHITECTURE E1: the transport says when the phone was answered.
                session.answered_at = time.monotonic()

            media = asyncio.create_task(self._media(session, line), name="sim-media")
            engine = asyncio.create_task(self._engine(session), name="sim-engine")
            caller = asyncio.create_task(self.caller.run(session, line), name="sim-caller")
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
                session=session,
                line=line,
            )

    @staticmethod
    async def _engine(session: VoiceSession) -> None:
        await session.start()
        while session.state.value != "ended":
            await asyncio.sleep(0.05)
        await _unstick_monitor(session)

    @staticmethod
    async def _media(session: VoiceSession, line: SimLine) -> None:
        """Both directions at exactly real-time rate, 20 ms at a time."""
        loop = asyncio.get_running_loop()
        out_bytes = int(session.output_format.bytes_per_second * FRAME_S)
        started, tick = loop.time(), 0
        while True:
            if session.read_audio_nowait(out_bytes):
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
