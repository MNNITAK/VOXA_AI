"""One workspace for the gate to judge, at a fixed moment, with nothing else going on.

The beta's defaults fit one or two calls, so most tests ask for :func:`roomy`
limits; ``test_spending.py`` keeps the defaults.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import delete, or_, select, update

from control_plane.compliance import costguard
from control_plane.compliance.gate import Decision, DialRequest, can_dial
from control_plane.db.models import (
    Agent, BriefAttempt, Call, CallBrief, ComplianceAudit, RateLimit, SystemFlag, UsageLedger, User, UserPhone,
    Workspace,
)
from control_plane.db.session import init_db, session_scope
from control_plane.tenancy import with_scope
from core.briefs.contract import AttemptState
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from tests.db import system_session
from tests.gate import SHARED_DID, providers_ready, registered_number

#: 11:30 in India, inside calling hours.
NOW = datetime(2026, 3, 3, 6, 0, tzinfo=timezone.utc)
_numbers = itertools.count(919700000001)
_dids = itertools.count(918100000001)


def number() -> str:
    return f"+{next(_numbers)}"


#: Room for several calls, and still few enough to reach in a test.
ROOMY = {
    "pool_self_usd": 6.0, "pool_sandbox_usd": 3.0, "pool_approved_usd": 14.0, "pool_platform_usd": 2.0,
    "lifetime_cap_usd": 1_000.0, "global_daily_calls": 400, "global_hourly_spike_usd": 6.0,
    "self_daily_usd": 0.40, "max_call_seconds": 900, "max_concurrent_calls": 25, "transfers_enabled": True,
}


def roomy(monkeypatch) -> None:
    for name, value in {**ROOMY, "shared_did": SHARED_DID}.items():
        monkeypatch.setattr(get_settings(), name, value)


async def clean_slate() -> None:
    """No money spent, no line in use, no flag set: the platform's limits are shared."""
    await init_db()
    async with system_session() as session:
        for model in (UsageLedger, SystemFlag, RateLimit):
            await session.execute(delete(model).execution_options(synchronize_session=False))
        await session.execute(
            update(BriefAttempt).where(BriefAttempt.state.in_(costguard.LIVE_ATTEMPTS))
            .values(state=AttemptState.ABANDONED).execution_options(synchronize_session=False)
        )
        await session.execute(
            update(Call)
            # Ended but still "in progress" holds a line too: a test may have written that.
            .where(or_(Call.ended_at.is_(None), Call.status.in_(("dialing", "ringing", "in_progress"))))
            .values(ended_at=NOW, status="failed")
            .execution_options(synchronize_session=False)
        )


@dataclass
class World:
    workspace_id: str
    user_id: str
    agent_id: str
    own_phone: str
    did: str
    asked: list[str] = field(default_factory=list)

    def scope(self):
        return with_scope(self.workspace_id, user_id=self.user_id)

    async def ask(self, phone: str | None = None, *, state: str | None = None, **over: Any) -> Decision:
        """Ask the gate about a new call, in one transaction like the dialer.

        An allowed call stays in progress unless ``state`` says how it went on.
        """
        verification = over.get("requested_purpose") == "verification"
        values = {
            "call_id": str(uuid.uuid4()), "attempt_id": str(uuid.uuid4()), "phone": number() if phone is None else phone,
            "caller_id_number_id": None, "requested_purpose": None, "self_demo": False,
            "workspace_id": self.workspace_id, "user_id": self.user_id, "agent_id": self.agent_id,
            "brief_id": None if verification else str(uuid.uuid4()), "contact_id": None, "actor": "system:test",
            "is_admin_actor": False, "recipient_tz": None, "disclose_ai": True, "window": None, "now": NOW,
            "kind": None if verification else "scheduled_intent",
        } | over
        req = DialRequest(**values)
        self.asked.append(req.call_id)
        with self.scope():
            async with session_scope() as session:
                attempt = await self._rows(session, req, verification)
                decision = await can_dial(session, req)
                attempt.audit_id = decision.audit_id
                if decision.permit:
                    attempt.permit_nonce = decision.permit.nonce
                    attempt.effective_purpose = decision.effective_purpose
                    attempt.state = state or AttemptState.CLAIMED
                    if attempt.state not in (AttemptState.CLAIMED, AttemptState.ABANDONED):
                        attempt.sip_requested_at = req.now
                else:
                    attempt.state = AttemptState.ABANDONED
        return decision

    async def _rows(self, session, req: DialRequest, verification: bool) -> BriefAttempt:
        if req.brief_id:
            session.add(
                CallBrief(
                    id=req.brief_id, workspace_id=self.workspace_id, user_id=req.user_id, created_by="dashboard",
                    kind=req.kind, status="dialing", target_phone=req.phone, tz="Asia/Kolkata", spec={},
                    agent_id=self.agent_id,
                )
            )
        session.add(
            Call(
                id=req.call_id, workspace_id=self.workspace_id, agent_id=self.agent_id, direction="outbound",
                phone_number=req.phone, status="queued", brief_id=req.brief_id,
            )
        )
        await session.flush()
        attempt = BriefAttempt(
            id=req.attempt_id, workspace_id=self.workspace_id, brief_id=req.brief_id, attempt_no=1,
            kind="verification" if verification else "brief", call_id=req.call_id, state=AttemptState.CLAIMED,
            lease_until=req.now + timedelta(seconds=90),
        )
        session.add(attempt)
        await session.flush()
        (await session.execute(select(Call).where(Call.id == req.call_id))).scalar_one().attempt_id = attempt.id
        return attempt

    async def rang(
        self, phone: str, *, ago: timedelta, purpose: str = "service", at: datetime = NOW,
        sip: int | None = None, refused: bool = False,
    ) -> None:
        """An earlier call that is over."""
        async with system_session() as session:
            call = Call(
                workspace_id=self.workspace_id, agent_id=self.agent_id, direction="outbound", phone_number=phone,
                status="completed", ended_at=at - ago,
            )
            brief = CallBrief(
                workspace_id=self.workspace_id, user_id=self.user_id, created_by="dashboard",
                kind="scheduled_intent", status="done", target_phone=phone, tz="Asia/Kolkata", spec={},
            )
            verification = purpose == "verification"
            session.add(call)
            if not verification:
                session.add(brief)
            await session.flush()
            attempt = BriefAttempt(
                workspace_id=self.workspace_id, call_id=call.id, brief_id=None if verification else brief.id,
                attempt_no=1, kind="verification" if verification else "brief", state=AttemptState.ENDED,
                effective_purpose=purpose, sip_requested_at=at - ago,
                ended_at=at - ago, sip_status_code=sip, refused_at=at - ago if refused else None,
            )
            session.add(attempt)
            await session.flush()
            call.attempt_id = attempt.id

    async def audits(self, call_id: str) -> list[ComplianceAudit]:
        async with system_session() as session:
            found = await session.execute(select(ComplianceAudit).where(ComplianceAudit.call_id == call_id))
            return list(found.scalars())


async def make_world(*, trust: str = "approved", did: bool = True) -> World:
    await providers_ready()
    marker, own, caller_id = uuid.uuid4().hex, number(), f"+{next(_dids)}"
    async with system_session() as session:
        user = User(external_id=f"gate_{marker}", email=f"{marker}@example.test")
        session.add(user)
        await session.flush()
        workspace = Workspace(
            name="Gate", owner_user_id=user.id, trust_level=trust, timezone="Asia/Kolkata"
        )
        session.add(workspace)
        await session.flush()
        agent = Agent(
            workspace_id=workspace.id, name="A", config=AgentConfig(name="A", goal="Talk.").model_dump(mode="json")
        )
        session.add_all([
            agent,
            UserPhone(
                workspace_id=workspace.id, user_id=user.id, e164=own, is_primary=True,
                verified_at=NOW - timedelta(days=9),
            ),
        ])
    if did:
        await registered_number(workspace.id, caller_id, f"ST_{caller_id[-4:]}")
    return World(workspace.id, user.id, agent.id, own, caller_id)


def window(start: str, end: str) -> tuple[time, time]:
    return time.fromisoformat(start), time.fromisoformat(end)


__all__ = ["NOW", "SHARED_DID", "World", "clean_slate", "make_world", "number", "roomy", "window"]
