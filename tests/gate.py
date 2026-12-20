"""What the compliance gate needs before it lets a call out.

Use the ``gate_open`` fixture where a test is about what happens after the gate;
tests of the gate itself are in ``test_compliance_gate.py`` and build their own.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from control_plane.compliance.audit import record_decision
from control_plane.compliance.gate import Decision
from control_plane.compliance.permit import issue_permit
from control_plane.crypto import encrypt
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Credential, DndRegistry, PhoneNumber, SystemFlag, Workspace
from control_plane.tenancy.queries import get_scoped
from core.config.enums import TrustLevel
from core.config.settings import get_settings
from tests.db import system_session

SHARED_DID = "+918000000001"
LONG_AGO = datetime(2020, 1, 1, tzinfo=timezone.utc)
#: Nobody is ever called at this number: it only shows that a DND list exists.
SOMEBODY_ON_DND = "+912222222222"

LIMITS = {
    "freq_cap_24h", "freq_cap_7d", "max_concurrent_calls", "global_daily_calls", "global_hourly_spike_usd",
    "pool_self_usd", "pool_sandbox_usd", "pool_approved_usd", "pool_platform_usd", "approved_daily_calls",
    "approved_daily_minutes", "approved_daily_usd", "sandbox_daily_usd", "ws_daily_unique_targets",
    "web_daily_calls", "lifetime_cap_usd", "verify_per_target_weekly", "verify_per_ws_weekly",
}


async def providers_ready() -> None:
    """Keys that open nothing, for every provider a test agent names."""
    async with system_session() as session:
        for provider in ("sarvam", "deepgram", "groq"):
            stmt = insert(Credential).values(
                id=f"test-{provider}", provider=provider, label=provider, ciphertext=encrypt("not-a-key"),
                hint="", settings={}, is_active=True,
            )
            await session.execute(stmt.on_conflict_do_nothing())


async def registered_number(workspace_id: str, e164: str, trunk: str = "ST_own") -> None:
    async with system_session() as session:
        stmt = insert(PhoneNumber).values(
            id=f"did-{e164}", workspace_id=workspace_id, e164=e164, label="registered", outbound_caller_id=True,
            registered_at=LONG_AGO, outbound_trunk_id=trunk,
        )
        await session.execute(stmt.on_conflict_do_nothing())


async def dnd_list_exists() -> None:
    async with system_session() as session:
        stmt = insert(DndRegistry).values(phone=SOMEBODY_ON_DND, preference="fully_blocked", source="seed_test")
        await session.execute(stmt.on_conflict_do_nothing())


async def open_the_gate(
    monkeypatch, workspace_id: str = DEFAULT_WORKSPACE_ID, did: str = "+918000000002"
) -> None:
    """``did``: a number belongs to one workspace, so another one needs its own."""
    settings = get_settings()
    for name in LIMITS:
        monkeypatch.setattr(settings, name, 1_000_000)
    monkeypatch.setattr(settings, "shared_did", SHARED_DID)
    monkeypatch.setattr(settings, "calling_window", "00:00-23:59:59.999999")
    monkeypatch.setattr(settings, "compliance_allow_promotional", True)
    await providers_ready()
    await dnd_list_exists()
    await registered_number(workspace_id, did)
    caps = {"approved": {"concurrent": 1_000_000}}
    async with system_session() as session:
        stmt = insert(SystemFlag).values(key=f"caps:{workspace_id}", value=caps)
        await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": caps}))
        # Earlier tests may have tripped the spike breaker.
        await session.execute(delete(SystemFlag).where(SystemFlag.key == "dialing_paused"))
        # test_bootstrap.py hands the default workspace to a user, as a sandbox.
        workspace = await session.get(Workspace, workspace_id)
        workspace.trust_level, workspace.is_active = TrustLevel.APPROVED, True


async def allow(session, req) -> Decision:
    """A gate that lets everybody call anybody, on record and with a real permit."""
    purpose = req.requested_purpose or "service"
    own = await get_scoped(session, PhoneNumber, req.caller_id_number_id) if req.caller_id_number_id else None
    caller_id = own.e164 if own else SHARED_DID
    permit = issue_permit(
        attempt_id=req.attempt_id, call_id=req.call_id, phone=req.phone, caller_id=caller_id, now=req.now
    )
    audit_id = await record_decision(
        session, workspace_id=req.workspace_id, kind="dial", verdict="allow", phone=req.phone, purpose=purpose,
        reasons=(), exempt=False, checks=[], actor=req.actor, brief_id=req.brief_id, attempt_id=req.attempt_id,
        call_id=req.call_id, occurred_at=req.now,
    )
    return Decision(
        verdict="allow", effective_purpose=purpose, audit_id=audit_id, permit=permit, caller_id_e164=caller_id,
        caller_id_number_id=own.id if own else None, outbound_trunk_id=own.outbound_trunk_id if own else None,
        max_duration_s=req.max_duration_s,
    )


__all__ = [
    "SHARED_DID", "allow", "dnd_list_exists", "open_the_gate", "providers_ready", "registered_number",
]
