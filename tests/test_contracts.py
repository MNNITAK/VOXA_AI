"""W0-1 frozen contracts: they import, hold their invariants, and change no behaviour."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")
os.environ.pop("API_KEY", None)

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.compliance.gate import DialRequest, ReasonCode, can_dial  # noqa: E402
from control_plane.compliance.permit import (  # noqa: E402
    PERMIT_TTL_S,
    AttemptJournal,
    PermitInvalid,
    issue_permit,
    verify_permit,
)
from control_plane.db.models import DEFAULT_WORKSPACE_ID, ComplianceAudit  # noqa: E402
from control_plane.db.session import init_db, session_scope  # noqa: E402
from core.briefs.contract import (  # noqa: E402
    AttemptState,
    BriefEvent,
    BriefStatus,
    InvalidTransition,
    can_advance_attempt,
    derive_purpose,
    next_brief_status,
)
from core.briefs.plan import CallPlan  # noqa: E402

API = "/api/v1"
NOW = datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc)

_db_ready = False


@pytest.fixture
async def db():
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True
    yield


@pytest.fixture
async def client(db):
    from control_plane.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# --------------------------------------------------------------------------- #
#  Brief state machine
# --------------------------------------------------------------------------- #


def test_brief_happy_path():
    s = BriefStatus.DRAFT
    s = next_brief_status(s, BriefEvent.SCHEDULE)
    s = next_brief_status(s, BriefEvent.CLAIM_ALLOW)
    s = next_brief_status(s, BriefEvent.ANSWERED)
    assert next_brief_status(s, BriefEvent.ENDED, BriefStatus.DONE) == BriefStatus.DONE


def test_brief_terminal_states_reject_everything():
    for terminal in (BriefStatus.DONE, BriefStatus.FAILED, BriefStatus.CANCELLED):
        for event in BriefEvent:
            with pytest.raises(InvalidTransition):
                next_brief_status(terminal, event)


def test_ambiguous_transition_needs_a_target():
    with pytest.raises(InvalidTransition):
        next_brief_status(BriefStatus.DIALING, BriefEvent.NOT_ANSWERED)
    with pytest.raises(InvalidTransition):
        next_brief_status(BriefStatus.DIALING, BriefEvent.NOT_ANSWERED, BriefStatus.DONE)


def test_possibly_dialed_attempts_never_go_back():
    for state in AttemptState:
        if state.possibly_dialed:
            assert not can_advance_attempt(state, AttemptState.ABANDONED)
            assert not can_advance_attempt(state, AttemptState.DISPATCHING)
    assert not can_advance_attempt(AttemptState.ENDED, AttemptState.ANSWERED)


def test_purpose_is_derived_not_requested():
    assert derive_purpose("errand", preset=None, target_is_own_verified_phone=True) == "personal_self"
    assert derive_purpose("recall", preset=None, target_is_own_verified_phone=False) != "personal_self"


# --------------------------------------------------------------------------- #
#  DialPermit
# --------------------------------------------------------------------------- #


def test_permit_roundtrip_and_binding():
    permit = issue_permit(attempt_id="a1", call_id="c1", phone="+919800000001", now=NOW)
    verify_permit(permit, call_id="c1", phone="+919800000001", now=NOW)
    assert permit.exp - int(NOW.timestamp()) <= PERMIT_TTL_S

    with pytest.raises(PermitInvalid):
        verify_permit(permit, call_id="c2", phone="+919800000001", now=NOW)
    with pytest.raises(PermitInvalid):
        verify_permit(permit, call_id="c1", phone="+919800000002", now=NOW)
    with pytest.raises(PermitInvalid):
        verify_permit(permit, call_id="c1", phone="+919800000001", now=NOW + timedelta(seconds=PERMIT_TTL_S))


def test_forged_permit_is_rejected():
    from dataclasses import replace

    permit = issue_permit(attempt_id="a1", call_id="c1", phone="+919800000001", now=NOW)
    for forged in (
        replace(permit, phone="+919800000009"),
        replace(permit, exp=permit.exp + 3600),
        replace(permit, sig="0" * 64),
    ):
        with pytest.raises(PermitInvalid):
            verify_permit(forged, call_id=forged.call_id, phone=forged.phone, now=NOW)


def test_ttl_is_capped():
    permit = issue_permit(attempt_id=None, call_id="c", phone="+91", now=NOW, ttl_s=3600)
    assert permit.exp - int(NOW.timestamp()) == PERMIT_TTL_S


async def test_place_call_verifies_the_permit_before_any_backend():
    from control_plane.services.telephony import place_call

    class Journal:
        async def consume_permit(self, permit):  # pragma: no cover - must not be reached
            raise AssertionError("journal touched with an invalid permit")

    plan = CallPlan(
        call_id="c1", workspace_id=DEFAULT_WORKSPACE_ID, purpose="service",
        timezone="Asia/Kolkata", phone="+919800000001",
    )
    stale = issue_permit(attempt_id="a", call_id="c1", phone="+919800000001", now=NOW - timedelta(hours=1))
    with pytest.raises(PermitInvalid):
        await place_call(stale, plan, Journal())  # type: ignore[arg-type]


def test_attempt_journal_protocol_is_runtime_checkable():
    class Journal:
        async def consume_permit(self, permit): return True
        async def record_dispatch(self, dispatch_id, room_name): ...
        async def still_wanted(self): return True
        async def mark_abandoned(self, reason): ...
        async def mark_sip_requested(self): ...
        async def record_sip_outcome(self, **kw): ...

    assert isinstance(Journal(), AttemptJournal)


def test_pytest_forces_fake_telephony():
    from core.config.settings import get_settings

    assert get_settings().fake_telephony


# --------------------------------------------------------------------------- #
#  Stub gate
# --------------------------------------------------------------------------- #


async def test_stub_gate_allows_and_audits(db):
    async with session_scope() as session:
        decision = await can_dial(
            session,
            DialRequest(
                call_id="contract-call", attempt_id=None, phone="+919800000001",
                caller_id_number_id=None, requested_purpose=None, self_demo=False,
                workspace_id=DEFAULT_WORKSPACE_ID, user_id=None, agent_id=None, brief_id=None,
                contact_id=None, actor="system:test", is_admin_actor=False, recipient_tz=None,
                disclose_ai=True, window=None, now=datetime.now(timezone.utc),
            ),
        )
        assert decision.allowed and decision.permit is not None and decision.audit_id
        row = await session.get(ComplianceAudit, decision.audit_id)
        assert row is not None and row.verdict == "allow" and row.kind == "dial"
    assert ReasonCode("ON_DNC") is ReasonCode.ON_DNC


async def test_legacy_launch_is_audited(client, monkeypatch):
    from control_plane.services.telephony import DispatchResult, telephony

    async def fake_place_call(**kwargs):
        return DispatchResult(room_name="r", call_id=kwargs["call_id"])

    monkeypatch.setattr(telephony, "place_call", fake_place_call)
    from core.config.schemas import AgentConfig

    config = AgentConfig(name="Contract", goal="Confirm the appointment.")
    agent = (
        await client.post(f"{API}/agents", json={"name": "Contract", "config": config.model_dump(mode="json")})
    ).json()
    for provider in ("sarvam", "groq"):  # placeholder secrets in the throwaway test DB
        await client.put(f"{API}/credentials", json={"provider": provider, "secret": "test-not-a-key"})
    created = await client.post(f"{API}/calls", json={"agent_id": agent["id"], "phone_number": "+14155550199"})
    assert created.status_code == 201, created.text
    call_id = created.json()["id"]

    async with session_scope() as session:
        rows = (
            await session.execute(select(ComplianceAudit).where(ComplianceAudit.call_id == call_id))
        ).scalars().all()
    assert [r.actor for r in rows] == ["api:legacy_launch"]


# --------------------------------------------------------------------------- #
#  Router registry
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", f"{API}/me"),
        ("POST", f"{API}/briefs"),
        ("GET", f"{API}/briefs/abc/attempts"),
        ("GET", f"{API}/compliance/dnc"),
        ("GET", f"{API}/connectors"),
        ("GET", f"{API}/personal/profile"),
        ("GET", f"{API}/admin/users"),
        ("POST", f"{API}/hooks/telegram"),
        ("GET", "/internal/v1/calls/abc/plan"),
    ],
)
async def test_planned_routers_answer_501(client, method, path):
    response = await client.request(method, path)
    assert response.status_code == 501, (path, response.status_code)


async def test_existing_routers_are_not_shadowed(client):
    assert (await client.get(f"{API}/agents")).status_code == 200
    assert (await client.get(f"{API}/calls", params={"limit": 1})).status_code == 200
    assert (await client.get(f"{API}/meta/enums")).status_code in (200, 404)


# --------------------------------------------------------------------------- #
#  Small contracts
# --------------------------------------------------------------------------- #


def test_event_types_are_stable_strings():
    from control_plane.events.types import EventType

    assert EventType.CALL_ENDED == "call.ended"
    assert EventType.SYSTEM_JOB_DEAD.admin_only and not EventType.CALL_ENDED.admin_only
    assert len({e.value for e in EventType}) == len(EventType)


def test_fake_clock():
    from core.utils.clock import FakeClock

    clock = FakeClock(NOW)
    clock.advance(90)
    assert clock.now() == NOW + timedelta(seconds=90) and clock.monotonic() == 90


def test_tools_package_keeps_its_public_surface():
    from core.engine import tools

    assert set(tools.BUILTIN_HANDLERS) == {"end_call", "transfer_call", "get_current_time"}
    assert set(tools.BUILTIN_TOOL_CONFIGS) == set(tools.BUILTIN_HANDLERS)
    assert tools.ToolRegistry and tools.ToolExecutionContext and tools.CallControl


def test_scope_contextvar():
    from control_plane.tenancy import ScopeMissing, get_scope, system_scope, with_scope
    from control_plane.tenancy.platform import in_platform_read, platform_read

    with pytest.raises(ScopeMissing):
        get_scope()
    with pytest.raises(ScopeMissing), platform_read():
        pass
    with system_scope("test"), with_scope("ws1") as scope:
        assert get_scope() is scope
        with platform_read():
            assert in_platform_read()
    assert not in_platform_read()
