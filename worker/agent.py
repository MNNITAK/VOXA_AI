"""Voice agent worker.

Registers with LiveKit as a dispatchable agent. On each job it builds a
:class:`VoiceSession` from the dispatched configuration, bridges the room's
audio to it, runs the call, then reports the result to the control plane.

Run with::

    python -m worker.agent dev      # local, hot-reloading
    python -m worker.agent start    # production

Note this uses ``livekit.agents`` only for **job dispatch and room
connection** - the conversation itself runs on our own engine, not
``AgentSession``. That is the whole point of the architecture: turn detection,
barge-in, failover and instrumentation are ours.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from livekit import agents, api, rtc

from core.config.enums import CallStatus
from core.config.prompt import AGENT_NAME
from core.config.schemas import AgentConfig, merge_variables
from core.config.settings import get_settings
from core.engine.analysis import analyse_call
from core.engine.session import VoiceSession
from core.providers.registry import (
    ChainedCredentialResolver,
    DictCredentialResolver,
    EnvCredentialResolver,
)
from core.utils.logging import configure_logging
from worker.reporter import MonitorReporter, NullReporter
from worker.transport import LiveKitTransport

logger = logging.getLogger("worker")

#: Grace period after the caller hangs up, so the tail of the last sentence and
#: the final metrics are not lost.
SHUTDOWN_GRACE_S = 2.0


def _parse_job(ctx: agents.JobContext) -> dict[str, Any]:
    """Read the dispatch payload.

    Job metadata is the primary channel; room metadata is a fallback so a call
    created directly against LiveKit (bypassing our control plane) still works.
    """
    payload: dict[str, Any] = {}

    for source in (ctx.job.metadata, ctx.room.metadata):
        if not source:
            continue
        try:
            data = json.loads(source)
            if isinstance(data, dict):
                payload.update(data)
        except json.JSONDecodeError:
            logger.warning("ignoring non-JSON metadata: %.120s", source)

    return payload


#: How long to wait for the SIP participant on an inbound job. LiveKit creates
#: the room and dispatches us before the carrier's INVITE completes, so the
#: participant carrying the dialled number arrives slightly after we do.
INBOUND_PARTICIPANT_TIMEOUT_S = 8.0


async def _await_sip_participant(
    room: rtc.Room, timeout: float = INBOUND_PARTICIPANT_TIMEOUT_S
) -> rtc.RemoteParticipant | None:
    """Wait for the caller, whose attributes carry the numbers we route on."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    while loop.time() < deadline:
        for participant in room.remote_participants.values():
            if participant.attributes.get("sip.trunkPhoneNumber") or participant.kind == (
                rtc.ParticipantKind.PARTICIPANT_KIND_SIP
            ):
                return participant
        await asyncio.sleep(0.05)
    return None


async def _resolve_inbound(ctx: agents.JobContext, settings: Any) -> dict[str, Any] | None:
    """Ask the control plane who should answer this inbound call.

    Returns None when the call must not be answered, in which case the caller
    is dropped. Answering an unroutable number with an arbitrary agent would
    leak one customer's agent to another customer's caller, so a failure here
    is deliberately fatal rather than falling back to a default.
    """
    import httpx

    participant = await _await_sip_participant(ctx.room)
    if participant is None:
        logger.error("inbound: no SIP participant joined room %s", ctx.room.name)
        return None

    attrs = participant.attributes or {}
    dialled = attrs.get("sip.trunkPhoneNumber") or ""
    caller = attrs.get("sip.phoneNumber") or participant.identity

    if not dialled:
        logger.error("inbound: SIP participant carried no dialled number; attrs=%s", dict(attrs))
        return None

    url = _control_plane_url(settings)
    if not url:
        logger.error("inbound: no control plane URL - cannot resolve who answers")
        return None

    headers = {"X-API-Key": settings.api_key} if settings.api_key else {}
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            response = await client.post(
                f"{url}/api/v1/numbers/inbound/resolve",
                json={
                    "dialled": dialled,
                    "caller": caller,
                    "room_name": ctx.room.name,
                    "sip_call_id": attrs.get("sip.callID"),
                },
                headers=headers,
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("inbound: control plane unreachable: %s", exc)
        return None

    if response.status_code == 409:
        logger.warning("inbound: %s refused - %s", dialled, response.text)
        return None
    if response.status_code >= 400:
        logger.error("inbound: resolve failed %s %s", response.status_code, response.text)
        return None

    logger.info("inbound: %s answered by agent for call %s", dialled, response.json().get("call_id"))
    return response.json()


async def entrypoint(ctx: agents.JobContext) -> None:
    """Run one call, inbound or outbound."""
    settings = get_settings()
    await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)

    payload = _parse_job(ctx)

    # No config in the dispatch means nobody pushed this job to us, so it is an
    # inbound call arriving via a SIP dispatch rule. The configuration has to be
    # pulled instead, keyed on the number the caller dialled.
    if not payload.get("agent_config"):
        resolved = await _resolve_inbound(ctx, settings)
        if resolved is None:
            ctx.shutdown(reason="inbound call could not be routed")
            return
        payload = {**payload, **resolved}

    call_id = payload.get("call_id") or ctx.room.name
    phone_number = payload.get("phone_number")

    logger.info("call %s: starting in room %s", call_id, ctx.room.name)

    # -- configuration -----------------------------------------------------
    try:
        config = AgentConfig.model_validate(payload["agent_config"])
    except Exception as exc:  # noqa: BLE001
        logger.error("call %s: invalid agent config: %s", call_id, exc)
        ctx.shutdown(reason="invalid agent configuration")
        return

    if variables := payload.get("variables"):
        config.variables = merge_variables(config.variables, variables)

    # ``CallPlan.first_message`` replaces the agent's greeting. Its
    # interruptible flag is about that message only, never the agent's own.
    disclosure = payload.get("first_message")
    if disclosure:
        config.first_message = disclosure

    # Credentials arrive with the dispatch so the call does not need database
    # access on its critical path; the environment is a development fallback.
    resolver = ChainedCredentialResolver(
        DictCredentialResolver(payload.get("credentials") or {}),
        EnvCredentialResolver(),
    )

    # -- monitoring --------------------------------------------------------
    control_plane_url = payload.get("control_plane_url") or _control_plane_url(settings)
    reporter: MonitorReporter | NullReporter
    if control_plane_url:
        reporter = MonitorReporter(control_plane_url, api_key=settings.api_key)
        await reporter.start()
    else:
        logger.info("no control plane configured - running without live monitoring")
        reporter = NullReporter()

    # -- session -----------------------------------------------------------
    lkapi = api.LiveKitAPI(
        url=settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )

    session = VoiceSession(
        call_id=call_id,
        config=config,
        credentials=resolver,
        phone_number=phone_number,
        metadata=payload.get("metadata") or {},
        direction=payload.get("direction"),
        extra_context=payload.get("extra_context"),
        first_message_interruptible=(
            not disclosure or payload.get("first_message_interruptible", False)
        ),
        # Dialled calls are dispatched before they ring; the transport reports
        # the answer. Inbound and browser callers are already there.
        await_answer=payload.get("direction") == "outbound",
    )

    transport = LiveKitTransport(
        ctx.room,
        session,
        lkapi=lkapi,
        participant_identity=_find_caller(ctx.room),
    )
    # The transport satisfies the CallControl protocol, so the transfer and
    # hangup tools work without the engine knowing about LiveKit.
    session.tools.context.call_control = transport

    await reporter.attach(session)

    status = CallStatus.COMPLETED
    error: str | None = None

    try:
        await transport.start()
        await session.start()

        # Run until the caller leaves or the engine ends the call itself.
        caller_gone = asyncio.create_task(transport.wait_for_caller_hangup())
        engine_done = asyncio.create_task(_wait_until_closed(session))

        done, pending = await asyncio.wait(
            {caller_gone, engine_done}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

        if caller_gone in done and session.state.value not in ("ending", "ended"):
            status = CallStatus.COMPLETED
            logger.info("call %s: caller disconnected", call_id)
        else:
            status = session.status

    except Exception as exc:  # noqa: BLE001
        logger.exception("call %s: failed", call_id)
        status = CallStatus.FAILED
        error = str(exc)

    finally:
        await asyncio.sleep(SHUTDOWN_GRACE_S)
        result = await _finalise(session, config, status=status, error=error)

        await transport.aclose()
        await session.aclose()

        # Trace first: the call-ended message is what removes the call from
        # the live monitor, and a trace that arrives after that has nowhere to
        # attach. Suppressed separately so a failed upload cannot stop the
        # durable call record from being written.
        with contextlib.suppress(Exception):
            await reporter.report_vad_final(session)

        with contextlib.suppress(Exception):
            await reporter.report_call_ended(call_id, result)
        await reporter.aclose()
        with contextlib.suppress(Exception):
            await lkapi.aclose()

        logger.info(
            "call %s: ended (%s, %.1fs, $%.4f)",
            call_id,
            status,
            session.metrics.duration_s,
            session.metrics.cost.total,
        )


async def _wait_until_closed(session: VoiceSession) -> None:
    """Poll until the engine decides the call is over."""
    while session.state.value not in ("ended",):
        await asyncio.sleep(0.25)


def _find_caller(room: rtc.Room) -> str | None:
    """Identify the SIP participant, if one is already present."""
    for participant in room.remote_participants.values():
        return participant.identity
    return None


async def _finalise(
    session: VoiceSession,
    config: AgentConfig,
    *,
    status: str,
    error: str | None,
) -> dict[str, Any]:
    """Build the durable call record, including post-call analysis."""
    session.metrics.finalise()
    transcript_text = session.context.transcript_text()

    analysis: dict[str, Any] = {}
    if transcript_text.strip():
        try:
            analysis = await asyncio.wait_for(
                analyse_call(session.llm_chain, config, transcript_text), timeout=35.0
            )
        except Exception as exc:  # noqa: BLE001
            # Analysis is a nicety; the call record itself is not.
            logger.warning("call %s: post-call analysis failed: %s", session.call_id, exc)

    metrics = session.metrics.summary()
    metrics["providers"] = {
        "stt": session.stt_chain.active_provider,
        "tts": session.tts_chain.active_provider,
        "llm": session.llm_chain.active_provider,
    }

    return {
        "status": status,
        "transcript": [entry.to_dict() for entry in session.context.transcript],
        "events": [event.to_dict() for event in session.events.history()],
        "metrics": metrics,
        "summary": analysis.get("summary"),
        "outcome": analysis.get("outcome"),
        "sentiment": analysis.get("sentiment"),
        "extracted": {
            **(analysis.get("extracted") or {}),
            **({"follow_up": analysis["follow_up"]} if analysis.get("follow_up") else {}),
        },
        "error": error,
        "language": session.context.active_language,
    }


def _control_plane_url(settings: Any) -> str | None:
    import os

    if url := os.getenv("CONTROL_PLANE_URL"):
        return url.rstrip("/")
    # Sensible default for the single-host deployment the docs describe.
    return f"http://127.0.0.1:{settings.api_port}"


def main() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)

    if not settings.livekit_configured:
        raise SystemExit(
            "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY and "
            "LIVEKIT_API_SECRET in .env before starting the worker."
        )

    # Importing registers every provider adapter.
    import core.providers  # noqa: F401

    # livekit-agents reads its connection details from the process environment
    # by default. Ours come from .env via pydantic-settings, which never touches
    # os.environ - so they have to be handed over explicitly or the worker
    # aborts with "ws_url is required".
    agents.cli.run_app(
        agents.WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name=AGENT_NAME,
            ws_url=settings.livekit_url or "",
            api_key=settings.livekit_api_key or "",
            api_secret=settings.livekit_api_secret or "",
        )
    )


if __name__ == "__main__":
    main()
