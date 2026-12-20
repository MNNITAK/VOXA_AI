"""Voice agent worker.

Registers with LiveKit as a dispatchable agent. On each job it builds a
:class:`VoiceSession` from the plan it fetches from the control plane, bridges
the room's audio to it, runs the call, then reports the result.

LiveKit carries only ``{call_id, call_token}`` (ARCHITECTURE A8); the plan and
the provider keys come from ``/internal/v1`` (``worker/bridge.py``).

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
import time
from typing import Any

from livekit import agents, api, rtc

from core.briefs.plan import CallGuards, CallPlan
from core.config.enums import CallStatus
from core.config.prompt import AGENT_NAME
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from core.engine import guards
from core.engine.session import VoiceSession
from core.providers.registry import (
    ChainedCredentialResolver,
    DictCredentialResolver,
    EnvCredentialResolver,
)
from core.utils.logging import configure_logging
from worker import compliance, connector_tools, reminders, scripted
from worker.bridge import ControlPlaneClient, ControlPlaneError
from worker.delivery import Delivery, start_drainer
from worker.heartbeat import start_heartbeat
from worker.line import SIP_STATUS, Line
from worker.reporter import MonitorReporter
from worker.transport import LiveKitTransport

logger = logging.getLogger("worker")

#: Grace period after the caller hangs up, so the tail of the last sentence and
#: the final metrics are not lost.
SHUTDOWN_GRACE_S = 2.0
#: How long the last voice-activity trace may hold up the call record.
FINAL_TRACE_S = 5.0


#: Deleting a room must not hold up the report for longer than this.
DELETE_ROOM_S = 5.0


class CannotRun(Exception):
    """This job must not become a call. The message says why."""


def _parse_job(metadata: str | None) -> tuple[str, str] | None:
    """``(call_id, call_token)`` from the dispatch, or ``None`` for an inbound call.

    A dispatch rule creates inbound jobs, with no metadata. Anything else that
    is not exactly ours is refused rather than treated as inbound: it would
    come from a control plane of another version, or not from us at all.
    """
    if not metadata:
        return None
    try:
        payload = json.loads(metadata)
        return payload["call_id"], payload["call_token"]
    except (ValueError, KeyError, TypeError):
        raise CannotRun(
            "job metadata is not {call_id, call_token}; is the control plane the same version?"
        ) from None


#: Plan fields this worker does not act on yet. Each changes what may be said on
#: the call, so a plan that sets one is refused instead of running without it.
_UNSUPPORTED = ("mode", "guards", "tools", "transfer_targets")


def _check_supported(plan: CallPlan) -> None:
    if plan.mode == "scripted_tts" and plan.script_ciphertext:
        plan = plan.model_copy(update={"mode": "conversational"})  # worker/scripted.py
    try:
        guards.for_plan(plan.guards)
    except ValueError as exc:
        raise CannotRun(f"the plan's guards cannot be enforced: {exc}") from None
    # There is code for these: worker/connector_tools.py asks for the PIN, and
    # core/engine/guards.py keeps the rest.
    ours = {"pin_required", "price", "must_not_say", "no_card_details"}
    if plan.guards == CallGuards(**plan.guards.model_dump(include=ours)):
        plan = plan.model_copy(update={"guards": CallGuards()})
    for name in _UNSUPPORTED:
        if getattr(plan, name) != CallPlan.model_fields[name].get_default():
            raise CannotRun(f"the plan sets {name!r}, which this worker does not support")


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


async def _resolve_inbound(
    room: rtc.Room, client: ControlPlaneClient
) -> tuple[CallPlan, str]:
    """Ask the control plane who should answer this inbound call.

    Any failure is fatal to the call. Answering an unroutable number with an
    arbitrary agent would leak one customer's agent to another customer's
    caller, so there is no default to fall back to.
    """
    participant = await _await_sip_participant(room)
    if participant is None:
        raise CannotRun(f"no SIP participant joined room {room.name}")

    attrs = participant.attributes or {}
    dialled = attrs.get("sip.trunkPhoneNumber") or ""
    if not dialled:
        raise CannotRun(f"SIP participant carried no dialled number; attrs={sorted(attrs)}")

    plan, call_token = await client.resolve_inbound(
        dialled=dialled,
        caller=attrs.get("sip.phoneNumber") or participant.identity,
        room_name=room.name,
        sip_call_id=attrs.get("sip.callID"),
    )
    logger.info("inbound: %s answered by agent for call %s", dialled, plan.call_id)
    return plan, call_token


async def _prepare(
    ctx: agents.JobContext, client: ControlPlaneClient
) -> tuple[CallPlan, str, AgentConfig, dict[str, str]]:
    """Fetch everything the call needs, or raise without starting it."""
    job = _parse_job(ctx.job.metadata)
    if job is None:
        plan, call_token = await _resolve_inbound(ctx.room, client)
        call_id = plan.call_id
    else:
        call_id, call_token = job
        plan = None

    try:
        if plan is None:
            plan = await client.fetch_plan(call_id, call_token)
        _check_supported(plan)
        config = connector_tools.config_of(plan)
        return plan, call_token, config, await client.fetch_credentials()
    except Exception as exc:
        # The call exists and will not run, so its record should say so. Except
        # on a 409: the call has already ended, and its result must stand.
        if not (isinstance(exc, ControlPlaneError) and exc.status == 409):
            with contextlib.suppress(ControlPlaneError):
                await client.report_ended(
                    call_id, call_token, {"status": CallStatus.FAILED, "error": str(exc)}
                )
        raise


async def _delete_room(lkapi: api.LiveKitAPI, name: str) -> None:
    """Hang up on everybody in the room."""
    try:
        await asyncio.wait_for(
            lkapi.room.delete_room(api.DeleteRoomRequest(room=name)), DELETE_ROOM_S
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("room %s: could not be deleted: %r", name, exc)


async def _abandon(ctx: agents.JobContext, lkapi: api.LiveKitAPI, reason: str) -> None:
    """Hang up on a call we cannot run.

    Leaving the job is not enough: the caller would stay in the room, listening
    to silence.
    """
    logger.error("room %s: not running this call: %s", ctx.room.name, reason)
    await _delete_room(lkapi, ctx.room.name)
    with contextlib.suppress(Exception):
        await lkapi.aclose()
    ctx.shutdown(reason="call could not be started")


async def entrypoint(ctx: agents.JobContext) -> None:
    """Run one call, inbound or outbound."""
    settings = get_settings()
    await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)

    lkapi = api.LiveKitAPI(
        url=settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )
    control_plane_url = _control_plane_url(settings)
    client = ControlPlaneClient(control_plane_url, settings.service_token)

    # -- configuration -----------------------------------------------------
    try:
        plan, call_token, config, keys = await _prepare(ctx, client)
    except Exception as exc:  # noqa: BLE001
        await _abandon(ctx, lkapi, str(exc))
        return

    call_id = plan.call_id
    logger.info("call %s: starting in room %s", call_id, ctx.room.name)

    # The vault wins; the environment is a development fallback.
    resolver = ChainedCredentialResolver(
        DictCredentialResolver(keys, client.provider_options),
        EnvCredentialResolver(),
    )

    delivery = Delivery(control_plane_url, settings.service_token, settings.worker_spool_dir)
    if plan.mode == "scripted_tts":
        await scripted.run(
            ctx.room, plan, call_token, config, resolver, client=client, delivery=delivery,
            service_token=settings.service_token, hang_up=lambda: _delete_room(lkapi, ctx.room.name),
        )
        with contextlib.suppress(Exception):
            await lkapi.aclose()
        return

    # -- monitoring --------------------------------------------------------
    line = Line(ctx.room, delivery, call_id, call_token, dialled=plan.direction == "outbound")
    line.start()
    reporter = MonitorReporter(
        control_plane_url,
        service_token=settings.service_token,
        call_token=call_token,
        delivery=delivery,
    )
    await reporter.start()

    # -- session -----------------------------------------------------------
    session = VoiceSession(
        call_id=call_id,
        config=config,
        credentials=resolver,
        phone_number=plan.phone or None,
        # The time tool reads the zone from here.
        metadata={"timezone": plan.timezone, **plan.metadata},
        direction=plan.direction,
        extra_context=plan.extra_context,
        # The plan's flag is about the plan's message, never the agent's own.
        first_message_interruptible=(
            plan.first_message is None or plan.first_message_interruptible
        ),
        # Dialled calls are dispatched before they ring; the transport reports
        # the answer. Inbound and browser callers are already there.
        await_answer=plan.direction == "outbound",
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
    keypad = connector_tools.install(
        session, ctx.room, client, plan, call_token, lambda: transport.participant_identity
    )
    for name, handler in reminders.handlers(
        client, plan, call_token, lambda: session.context.transcript
    ).items():
        session.tools.register(name, handler)
    compliance.install(session, transport, client, plan, call_token)
    guards.install(session, plan.guards)

    await reporter.attach(session)

    status = CallStatus.COMPLETED
    error: str | None = None

    try:
        await transport.start()
        await session.start()

        # Run until the caller leaves or the engine ends the call itself.
        caller_gone = asyncio.create_task(transport.wait_for_caller_hangup())
        engine_done = asyncio.create_task(_wait_until_closed(session))

        unanswered = asyncio.create_task(line.wait_unanswered())
        ending = {caller_gone, engine_done, unanswered}

        try:
            done, _ = await asyncio.wait(ending, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in ending:
                task.cancel()
            await asyncio.gather(*ending, return_exceptions=True)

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
        if keypad is not None:
            await keypad.aclose()
        await _wind_down(
            session, transport, line, reporter, delivery, lkapi, status=status, error=error
        )


async def _wind_down(
    session: VoiceSession,
    transport: LiveKitTransport,
    line: Line,
    reporter: MonitorReporter,
    delivery: Delivery,
    lkapi: api.LiveKitAPI,
    *,
    status: str,
    error: str | None,
) -> None:
    """Report the call and close everything.

    livekit-agents cancels this 15 s after the room is gone, so the report goes to
    disk before anything that waits. If it is cut short, a later worker sends it.
    """
    call_id = line.call_id
    ended_at = time.time()
    # Decided once: deleting the room below makes a phone that still rings look
    # like one nobody answered, and only one kind of report may go out.
    not_answered = line.failure is not None

    def final_record() -> dict[str, Any]:
        record = _finalise(session, status=status, error=error)
        return {**record, "answered_at": line.answered_at, "ended_at": ended_at}

    if not_answered:
        line.hold_not_answered()
        logger.warning(
            "call %s: not answered (%s; %s: %s)",
            call_id, line.failure, SIP_STATUS, transport.sip_status or "never reported",
        )
        # At once: somebody may be on the line after all, hearing nothing. The
        # dialer deletes the room too, if it is alive.
        await _delete_room(lkapi, line.room.name)
    else:
        delivery.hold(call_id, line.call_token, "ended", final_record())

    # The engine has drained its closing line; this covers what is still queued
    # in LiveKit (``TARGET_QUEUE_MS``). It also gives the dialer's SIP code, which
    # says why nobody answered, time to arrive first.
    # Meanwhile the caller's last "yes" is carried out, which needs the call still open.
    await asyncio.gather(asyncio.sleep(SHUTDOWN_GRACE_S), connector_tools.finish(session))
    # We ended the call, so hang up on the other side too. Not after a transfer:
    # then the caller is talking to somebody else.
    if not (not_answered or transport.caller_gone or session.transferred):
        await _delete_room(lkapi, line.room.name)
    result = final_record()

    await transport.aclose()
    await session.aclose()

    # Trace first: the call-ended message is what removes the call from
    # the live monitor, and a trace that arrives after that has nowhere to
    # attach. Suppressed separately so a failed upload cannot stop the
    # durable call record from being written.
    with contextlib.suppress(Exception):
        await asyncio.wait_for(reporter.report_vad_final(session), FINAL_TRACE_S)

    with contextlib.suppress(Exception):
        if not_answered:
            await line.report_not_answered()
        else:
            await reporter.report_call_ended(call_id, result)
    await line.aclose()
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


def _finalise(session: VoiceSession, *, status: str, error: str | None) -> dict[str, Any]:
    """Build the durable call record.

    Without the summary: the control plane analyses the transcript afterwards,
    so a slow model cannot hold up, or lose, the record itself.
    """
    session.metrics.finalise()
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
        "error": error,
        "language": session.context.active_language,
    }


def _control_plane_url(settings: Any) -> str:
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

    if not settings.service_token:
        raise SystemExit(
            "SERVICE_TOKEN is not set. The worker fetches every call's plan and the "
            "provider keys from the control plane with it; set the same value for both."
        )

    # Importing registers every provider adapter.
    import core.providers  # noqa: F401

    # Reports that did not get through, from this worker or one before it.
    start_drainer(
        Delivery(_control_plane_url(settings), settings.service_token, settings.worker_spool_dir)
    )

    start_heartbeat(_control_plane_url(settings), settings.service_token)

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
