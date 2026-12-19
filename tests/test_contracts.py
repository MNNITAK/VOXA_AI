"""W0-1 frozen contracts: they import, hold their invariants, and change no behaviour."""

from __future__ import annotations

import json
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
from control_plane.tenancy import with_scope  # noqa: E402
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
from tests.calls import run_dials  # noqa: E402
from tests.db import system_session  # noqa: E402

#: These tests are about what happens once a call may be made.
pytestmark = pytest.mark.usefixtures("gate_open")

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


async def test_every_refusal_is_audited_and_carries_no_permit(db):
    with with_scope(DEFAULT_WORKSPACE_ID):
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
            assert (decision.allowed, decision.permit) == (False, None)
            assert decision.reasons == (ReasonCode.GATE_ERROR,)  # no attempt to bind a permit to
            row = await get_scoped_audit(session, decision.audit_id)
            assert (row.verdict, row.kind, row.reason_codes) == ("defer", "dial", ["GATE_ERROR"])


async def get_scoped_audit(session, audit_id):
    return (
        await session.execute(select(ComplianceAudit).where(ComplianceAudit.id == audit_id))
    ).scalar_one()


async def test_legacy_launch_is_audited(client):
    from core.config.schemas import AgentConfig

    config = AgentConfig(name="Contract", goal="Confirm the appointment.")
    agent = (
        await client.post(f"{API}/agents", json={"name": "Contract", "config": config.model_dump(mode="json")})
    ).json()
    for provider in ("sarvam", "groq"):  # placeholder secrets in the throwaway test DB
        await client.put(f"{API}/admin/credentials", json={"provider": provider, "secret": "test-not-a-key"})
    created = await client.post(f"{API}/calls", json={"agent_id": agent["id"], "phone_number": "+919800000199"})
    assert created.status_code == 201, created.text
    call_id = created.json()["id"]
    await run_dials(call_id)

    async with system_session() as session:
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
        ("GET", f"{API}/account/export"),
        ("GET", f"{API}/personal/profile"),
        ("GET", f"{API}/admin/users"),
    ],
)
async def test_planned_routers_answer_501(client, method, path):
    headers = {"X-Service-Token": os.environ["SERVICE_TOKEN"]}
    response = await client.request(method, path, headers=headers)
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


# --------------------------------------------------------------------------- #
#  Review fixes: the frozen interfaces
# --------------------------------------------------------------------------- #


async def test_place_call_uses_the_injected_clock(monkeypatch):
    """A permit issued on simulated time is valid on that clock, not on wall time."""
    from control_plane.services import telephony
    from core.utils.clock import FakeClock

    class Backend:
        async def place_call(self, permit, plan, journal):
            return telephony.DispatchResult(room_name="sim", call_id=plan.call_id)

    monkeypatch.setitem(telephony._backends, "fake", Backend())
    clock = FakeClock(datetime(2020, 1, 1, tzinfo=timezone.utc))
    plan = CallPlan(
        call_id="c1", workspace_id="w", purpose="service", timezone="UTC", phone="+919800000001"
    )
    permit = issue_permit(attempt_id="a", call_id="c1", phone=plan.phone, now=clock.now())

    result = await telephony.place_call(permit, plan, None, clock=clock)  # type: ignore[arg-type]
    assert result.room_name == "sim"
    with pytest.raises(PermitInvalid):
        await telephony.place_call(permit, plan, None)  # type: ignore[arg-type]
    clock.advance(PERMIT_TTL_S)
    with pytest.raises(PermitInvalid):
        await telephony.place_call(permit, plan, None, clock=clock)  # type: ignore[arg-type]


def test_transfer_contract_takes_now_and_returns_the_number():
    import inspect

    from control_plane.compliance.gate import Decision, can_transfer

    assert inspect.signature(can_transfer).parameters["now"].kind is inspect.Parameter.KEYWORD_ONLY
    assert Decision(verdict="block").destination_e164 is None


async def test_verification_attempts_share_the_journal_table(db):
    from sqlalchemy.exc import IntegrityError

    from control_plane.db.models import BriefAttempt

    async with system_session() as session:
        session.add(
            BriefAttempt(workspace_id=DEFAULT_WORKSPACE_ID, kind="verification", attempt_no=1)
        )
    for bad in ({"kind": "brief"}, {"kind": "verification", "brief_id": "b"}, {"kind": "other"}):
        with pytest.raises(IntegrityError, match="ck_attempt_kind_brief"):
            async with system_session() as session:
                session.add(BriefAttempt(workspace_id=DEFAULT_WORKSPACE_ID, attempt_no=1, **bad))


def test_exhausted_series_completes():
    assert (
        next_brief_status(BriefStatus.SCHEDULED, BriefEvent.SERIES_COMPLETE) == BriefStatus.DONE
    )


def test_every_table_declares_how_the_guard_treats_it():
    """Exactly one marker each, so no tenant table can escape the guard unnoticed."""
    from control_plane.db.models import Base, OptionalWorkspaceMixin, PlatformMixin, WorkspaceMixin

    markers = (WorkspaceMixin, OptionalWorkspaceMixin, PlatformMixin)
    identity_tables = {"workspaces", "users"}  # resolved before a scope exists
    for mapper in Base.registry.mappers:
        found = [m.__name__ for m in markers if issubclass(mapper.class_, m)]
        table = mapper.local_table.name
        assert len(found) == (0 if table in identity_tables else 1), (table, found)
        assert ("workspace_id" in mapper.columns) == (
            found not in ([], ["PlatformMixin"])
        ), table


async def test_optional_workspace_rows_are_invisible_to_a_tenant_filter(db):
    """The criteria the guard must install, on the marker rather than on each model."""
    from sqlalchemy.orm import with_loader_criteria

    from control_plane.db.models import Event, Job, OptionalWorkspaceMixin

    async with system_session() as session:
        for workspace_id in (None, "ws-a", "ws-b"):
            session.add(Event(workspace_id=workspace_id, type="test.guard"))
            session.add(Job(workspace_id=workspace_id, kind="test.guard"))
        await session.flush()
        tenant = with_loader_criteria(
            OptionalWorkspaceMixin, lambda cls: cls.workspace_id == "ws-a", include_aliases=True
        )
        for model in (Event, Job):
            rows = (await session.execute(select(model).options(tenant))).scalars().all()
            assert [r.workspace_id for r in rows] == ["ws-a"]
        await session.rollback()


def test_metered_llm_names_the_workspace_it_charges():
    from control_plane.metering.llm import MeteredLLM
    from control_plane.tenancy.scope import Scope, SystemScope
    from core.config.enums import UsagePool

    assert MeteredLLM(Scope("ws1"), UsagePool.SELF).charged_workspace_id == "ws1"
    system = MeteredLLM(SystemScope("scheduler"), UsagePool.PLATFORM)
    assert system.charged_workspace_id == "platform"
    with pytest.raises(ValueError, match="with_scope"):
        MeteredLLM(SystemScope("scheduler"), UsagePool.APPROVED)


def test_connector_tools_can_differ_per_account():
    from types import SimpleNamespace

    from control_plane.connectors.base import Connector, ConnectorTool, RiskTier, ToolResult

    class Hook(ConnectorTool):
        def __init__(self, name, tier):
            self.name, self.tier, self.description = name, tier, "hook"

        async def run(self, ctx, args):
            return ToolResult(ok=True, content="")

    class Hooks(Connector):
        id, name, auth_kind = "hooks", "Hooks", "api_key"

        def tools(self, account=None):
            return [Hook(*spec) for spec in account.settings["tools"]] if account else []

    def account(*tools):
        return SimpleNamespace(settings={"tools": tools})

    assert Hooks().tools() == []
    (read,) = Hooks().tools(account(("a.get", RiskTier.READ)))
    (send,) = Hooks().tools(account(("b.post", RiskTier.EXTERNAL_SEND)))
    assert (read.name, read.tier.requires_readback) == ("a.get", False)
    assert (send.name, send.tier.requires_readback) == ("b.post", True)


async def test_connector_tools_never_reach_a_builtin():
    from core.config.schemas import ToolConfig
    from core.engine.tools import ToolExecutionContext, ToolRegistry
    from core.providers.base import ToolCall

    # Same name as a builtin, so a fall-through would run that builtin.
    config = ToolConfig(name="get_current_time", description="", kind="connector")
    registry = ToolRegistry([config], ToolExecutionContext(call_id="c1"))
    call = ToolCall(id="t1", name="get_current_time", arguments={"x": 1})

    refused = await registry.execute(call)
    assert not refused.ok and "not available" in refused.content

    async def dispatch(cfg, arguments, context):
        return f"{cfg.name}:{arguments['x']}:{context.call_id}"

    registry.set_connector_dispatcher(dispatch)
    assert (await registry.execute(call)).content == "get_current_time:1:c1"


PLAN = {
    "call_id": "c", "workspace_id": "w", "purpose": "service",
    "timezone": "UTC", "phone": "+919800000001",
}


def test_plan_construction_rejects_unknown_fields():
    from pydantic import ValidationError

    target = {"label": "owner", "kind": "own_phone", "typo": 1}
    for extra in ({"max_duration": 60}, {"transfer_targets": [target]}):
        with pytest.raises(ValidationError):
            CallPlan(**PLAN, **extra)


def test_worker_ignores_unknown_plan_fields_but_not_unknown_guards(caplog):
    from pydantic import ValidationError

    target = {"label": "owner", "kind": "own_phone", "added_later": 1}
    plan = CallPlan.from_wire({**PLAN, "added_later": 1, "transfer_targets": [target]})
    assert plan.call_id == "c" and plan.transfer_targets[0].label == "owner"
    assert "added_later" in caplog.text

    with pytest.raises(ValidationError):
        CallPlan.from_wire({**PLAN, "guards": {"added_later": True}})
    with pytest.raises(ValidationError):  # leniency is about extra fields, not bad values
        CallPlan.from_wire({**PLAN, "mode": "added_later"})


def test_only_requested_guards_are_serialised():
    from core.briefs.plan import CallGuards

    # Changing a default changes what an omitted guard means to older workers.
    assert {k: f.default for k, f in CallGuards.model_fields.items()} == {
        "price": None, "must_not_say": [], "confirm_actions": True,
        "opt_out_confirmation": True, "pin_required": False,
    }
    assert CallPlan(**PLAN).model_dump(mode="json")["guards"] == {}

    guards = {"confirm_actions": False, "pin_required": True, "must_not_say": ["x"], "price": {"max": 5}}
    plan = CallPlan(**PLAN, guards=guards)
    assert plan.model_dump(mode="json")["guards"] == guards
    assert CallPlan.from_wire(json.loads(plan.model_dump_json())) == plan


def test_a_new_guard_reaches_older_workers_only_when_it_is_requested():
    from pydantic import ValidationError

    from core.briefs.plan import CallGuards

    class NewerGuards(CallGuards):
        added_later: bool = False

    unused = NewerGuards().model_dump(mode="json")
    assert CallPlan.from_wire({**PLAN, "guards": unused}).guards == CallGuards()
    with pytest.raises(ValidationError):
        CallPlan.from_wire({**PLAN, "guards": NewerGuards(added_later=True).model_dump(mode="json")})


async def test_check_call_reads_finished_calls_from_the_database(db, capsys):
    from control_plane.db.models import Call
    from scripts.check_call import fetch, report

    async with system_session() as session:
        session.add(
            Call(
                id="diag-1", workspace_id=DEFAULT_WORKSPACE_ID, direction="web",
                status="completed", started_at=NOW, ended_at=NOW,
                transcript=[{"timestamp": 1.0, "speaker": "agent", "text": "Namaste"}],
            )
        )
    (row,) = await fetch("diag", 1)
    assert report(row)
    assert "Namaste" in capsys.readouterr().out


def test_compose_worker_health_and_published_ports():
    import yaml

    services = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    )["services"]
    assert "http://localhost:8081/" in services["worker"]["healthcheck"]["test"]
    assert services["postgres"]["ports"] == ["127.0.0.1:5432:5432"]
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
