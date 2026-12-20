"""One call from compliance gate to stored record, with nothing real in between.

gate → permit → journalled dial → ringing → conversation → ``finalise()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from control_plane.compliance.gate import Decision, DialRequest, can_dial
from control_plane.compliance.permit import AttemptJournal
from control_plane.db.models import BriefAttempt, Call, CallBrief
from control_plane.db.session import session_scope
from control_plane.briefs.lifecycle import finalise
from control_plane.services.telephony import DispatchResult, get_dial_backend, place_call
from control_plane.sim.journal import MemoryJournal
from control_plane.sim.telephony import FakeRoom, FakeTelephony, FakeTelephonyForbidden, Worker
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import with_scope
from core.briefs.contract import BriefConstraints
from core.briefs.plan import CallPlan
from core.config.enums import CallStatus
from core.config.schemas import AgentConfig, merge_variables
from core.sim.agent import AgentBrain
from core.sim.call import SimCall, SimResult
from core.sim.caller import Caller
from core.sim.vtime import LoopClock, real_io
from core.utils.clock import Clock

@dataclass
class HeadlessResult:
    decision: Decision
    journal: AttemptJournal | None = None
    dispatch: DispatchResult | None = None
    #: None when nobody picked up.
    conversation: SimResult | None = None


def sim_worker(brain: AgentBrain, caller: Caller, **sim_kwargs: Any) -> Worker:
    """A fake worker process. Like ``worker/agent.py`` it starts the session as
    soon as it is dispatched, while the phone is still ringing."""

    async def run(room: FakeRoom) -> SimResult:
        plan = room.plan
        if plan.mode != "conversational":
            raise ValueError(f"the sim worker cannot run a {plan.mode!r} plan")
        config = AgentConfig.model_validate(plan.agent_config)
        config = config.model_copy(
            update={
                "first_message": plan.first_message or config.first_message,
                "max_call_duration_s": min(config.max_call_duration_s, plan.max_duration_s),
                "variables": merge_variables(config.variables, plan.variables),
            }
        )
        return await SimCall(
            config,
            brain,
            caller,
            call_id=plan.call_id,
            phone_number=plan.phone,
            direction=plan.direction,
            metadata={"timezone": plan.timezone, **plan.metadata},
            extra_context=plan.extra_context,
            guards=plan.guards,
            first_message_interruptible=plan.first_message is None or plan.first_message_interruptible,
            answered=room.answered,
            **sim_kwargs,
        ).run()

    return run


async def run_headless_call(
    plan: CallPlan,
    brain: AgentBrain,
    caller: Caller,
    *,
    fake: FakeTelephony,
    clock: Clock | None = None,
    journal: AttemptJournal | None = None,
    agent_id: str | None = None,
    contact_id: str | None = None,
    disclose_ai: bool = False,
    **sim_kwargs: Any,
) -> HeadlessResult:
    """Dial ``plan`` through the real gate and ``place_call``, then store the call.

    ``fake`` must be the registered ``fake`` backend (``with fake_telephony()``).
    Pass ``journal`` to use the database journal; the default is in memory.

    What the gate is told about the agent, the contact and AI disclosure comes
    from the plan's brief when it is in the database. Without a brief it comes
    from the arguments, and ``disclose_ai`` is False unless the test says
    otherwise, so the gate's disclosure check is never satisfied by accident.
    """
    if get_dial_backend() is not fake:
        raise FakeTelephonyForbidden("`fake` is not the registered dial backend; use `with fake_telephony()`")
    clock = clock or LoopClock()
    with with_scope(plan.workspace_id, user_id=plan.user_id):
        with real_io():
            async with session_scope() as session:
                self_demo = False
                brief = await get_scoped(session, CallBrief, plan.brief_id) if plan.brief_id else None
                # The in-memory journal has an attempt id but no attempt row to point at.
                attempt = (
                    await get_scoped(session, BriefAttempt, plan.attempt_id) if plan.attempt_id else None
                )
                if brief is not None:
                    agent_id, contact_id, self_demo = brief.agent_id, brief.contact_id, brief.self_demo
                    constraints = BriefConstraints.model_validate(brief.spec.get("constraints") or {})
                    disclose_ai = constraints.disclose_ai
                call = Call(
                    id=plan.call_id,
                    workspace_id=plan.workspace_id,
                    agent_id=agent_id,
                    contact_id=contact_id,
                    brief_id=brief.id if brief else None,
                    attempt_id=attempt.id if attempt else None,
                    direction="outbound",
                    status=CallStatus.QUEUED,
                    phone_number=plan.phone,
                    started_at=clock.now(),
                    call_metadata={"simulated": True},
                )
                session.add(call)
                await session.flush()
                decision = await can_dial(
                    session, _dial_request(plan, call, clock, disclose_ai=disclose_ai, self_demo=self_demo)
                )
        if decision.permit is None:
            error = ", ".join(decision.reasons) or decision.verdict
            await _store(plan, {"status": CallStatus.FAILED, "error": error}, clock)
            return HeadlessResult(decision)

        plan = plan.model_copy(
            update={
                "purpose": decision.effective_purpose,
                "caller_id_e164": decision.caller_id_e164,
                "max_duration_s": min(plan.max_duration_s, decision.max_duration_s or 0),
            }
        )
        journal = journal or MemoryJournal.for_permit(decision.permit, clock=clock)
        worker = sim_worker(brain, caller, **sim_kwargs)
        failures: list[Exception] = []

        async def watched(room: FakeRoom) -> SimResult:
            try:
                return await worker(room)
            except Exception as exc:
                failures.append(exc)
                raise

        fake.staff(plan.call_id, watched)
        dispatch = await place_call(decision.permit, plan, journal, clock=clock)
        if failures:
            # Also when nobody picked up: the room, and the task with it, is gone then.
            raise failures[0]

        room = fake.room_for(plan.call_id)
        conversation: SimResult | None = None
        answered_at = None
        if room is not None and room.worker is not None:
            answered_at = room.answered_at
            conversation = await room.worker
            await fake.hangup(room.name)
        if conversation is not None:
            await _store(plan, conversation.payload, clock, answered_at)
        else:
            status = getattr(journal, "call_status", None) or CallStatus.CANCELED
            await _store(plan, {"status": status}, clock)
        return HeadlessResult(decision, journal, dispatch, conversation)


async def _store(
    plan: CallPlan, payload: dict[str, Any], clock: Clock, answered_at: datetime | None = None
) -> None:
    with real_io():
        async with session_scope() as session:
            call = await finalise(session, plan.call_id, **payload)
            assert call is not None and call.started_at is not None
            # finalise() stamps the machine's date; put the call back on its own clock.
            call.answered_at = answered_at
            call.ended_at = clock.now()
            if not payload.get("metrics"):
                call.duration_s = (call.ended_at - call.started_at).total_seconds()


def _dial_request(
    plan: CallPlan, call: Call, clock: Clock, *, disclose_ai: bool, self_demo: bool
) -> DialRequest:
    return DialRequest(
        call_id=call.id,
        attempt_id=plan.attempt_id,
        phone=plan.phone,
        caller_id_number_id=plan.caller_id_number_id,
        requested_purpose=plan.purpose,
        self_demo=self_demo,
        workspace_id=plan.workspace_id,
        user_id=plan.user_id,
        agent_id=call.agent_id,
        brief_id=plan.brief_id,
        contact_id=call.contact_id,
        actor="system:sim",
        is_admin_actor=False,
        recipient_tz=plan.timezone,
        disclose_ai=disclose_ai,
        window=None,
        now=clock.now(),
        kind=plan.kind,
        preset=plan.preset,
        max_duration_s=plan.max_duration_s,
    )
