"""One call from compliance gate to stored record, with nothing real in between.

gate → permit → journalled dial → ringing → conversation → ``finalise()``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from control_plane.compliance.gate import Decision, DialRequest, can_dial
from control_plane.compliance.permit import AttemptJournal
from control_plane.db.models import Call
from control_plane.db.session import session_scope
from control_plane.services.calls import finalise
from control_plane.services.telephony import DispatchResult, place_call
from control_plane.sim.journal import MemoryJournal
from control_plane.sim.telephony import FakeRoom, FakeTelephony
from control_plane.tenancy.scope import with_scope
from core.briefs.plan import CallPlan
from core.config.enums import CallStatus
from core.config.schemas import AgentConfig
from core.sim.agent import AgentBrain
from core.sim.call import SimCall, SimResult
from core.sim.caller import Caller
from core.sim.vtime import LoopClock, real_io
from core.utils.clock import Clock

#: A worker gives up on a phone that was never answered (§5.2).
ANSWER_TIMEOUT_S = 45.0


@dataclass
class HeadlessResult:
    decision: Decision
    journal: AttemptJournal | None = None
    dispatch: DispatchResult | None = None
    #: None when nobody picked up.
    conversation: SimResult | None = None


def sim_worker(brain: AgentBrain, caller: Caller, **sim_kwargs: Any) -> Any:
    """A fake worker process: wait for the answer, then hold the conversation."""
    async def run(room: FakeRoom) -> SimResult | None:
        try:
            await asyncio.wait_for(room.answered.wait(), ANSWER_TIMEOUT_S)
        except asyncio.TimeoutError:
            return None
        plan = room.plan
        if plan.mode != "conversational":
            raise ValueError(f"the sim worker cannot run a {plan.mode!r} plan")
        config = AgentConfig.model_validate(plan.agent_config)
        config = config.model_copy(
            update={
                "first_message": plan.first_message or config.first_message,
                "max_call_duration_s": min(config.max_call_duration_s, plan.max_duration_s),
                "variables": {**config.variables, **plan.variables},
            }
        )
        return await SimCall(
            config,
            brain,
            caller,
            call_id=plan.call_id,
            phone_number=plan.phone,
            metadata=plan.metadata,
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
    **sim_kwargs: Any,
) -> HeadlessResult:
    """Dial ``plan`` through the real gate and ``place_call``, then store the call.

    ``fake`` must be the registered ``fake`` backend (``with fake_telephony()``).
    Pass ``journal`` to use the database journal; the default is in memory.
    """
    clock = clock or LoopClock()
    with with_scope(plan.workspace_id, user_id=plan.user_id):
        with real_io():
            async with session_scope() as session:
                session.add(
                    Call(
                        id=plan.call_id,
                        workspace_id=plan.workspace_id,
                        direction="outbound",
                        status=CallStatus.QUEUED,
                        phone_number=plan.phone,
                        started_at=clock.now(),
                        call_metadata={"simulated": True},
                    )
                )
                decision = await can_dial(session, _dial_request(plan, clock))
        if decision.permit is None:
            await _store(plan, {"status": CallStatus.FAILED, "error": ", ".join(decision.reasons)})
            return HeadlessResult(decision)

        journal = journal or MemoryJournal.for_permit(decision.permit, clock=clock)
        fake.staff(plan.call_id, sim_worker(brain, caller, **sim_kwargs))
        dispatch = await place_call(decision.permit, plan, journal, clock=clock)

        room = fake.room_for(plan.call_id)
        conversation: SimResult | None = None
        if room is not None and room.worker is not None:
            conversation = await room.worker
            await fake.hangup(room.name)
        if conversation is not None:
            await _store(plan, conversation.payload)
        else:
            await _store(plan, {"status": getattr(journal, "call_status", None) or CallStatus.CANCELED})
        return HeadlessResult(decision, journal, dispatch, conversation)


async def _store(plan: CallPlan, payload: dict[str, Any]) -> None:
    with real_io():
        async with session_scope() as session:
            await finalise(session, plan.call_id, **payload)


def _dial_request(plan: CallPlan, clock: Clock) -> DialRequest:
    return DialRequest(
        call_id=plan.call_id,
        attempt_id=plan.attempt_id,
        phone=plan.phone,
        caller_id_number_id=plan.caller_id_number_id,
        requested_purpose=plan.purpose,
        self_demo=False,
        workspace_id=plan.workspace_id,
        user_id=plan.user_id,
        agent_id=None,
        brief_id=plan.brief_id,
        contact_id=None,
        actor="system:sim",
        is_admin_actor=False,
        recipient_tz=plan.timezone,
        disclose_ai=True,
        window=None,
        now=clock.now(),
        kind=plan.kind,
        preset=plan.preset,
        max_duration_s=plan.max_duration_s,
    )
