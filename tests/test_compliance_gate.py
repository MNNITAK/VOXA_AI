"""The compliance gate: every refusal, every limit under a race, and no way around it (§6.2, §6.8)."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from control_plane.briefs import lifecycle  # noqa: E402
from control_plane.compliance import costguard, gate  # noqa: E402
from control_plane.compliance.gate import ReasonCode, can_dial, can_transfer, preview_dial  # noqa: E402
from control_plane.compliance.permit import PermitInvalid, issue_permit  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    DEFAULT_WORKSPACE_ID, Agent, BriefAttempt, Call, ComplianceAudit, ConsentRecord, Contact, DncEntry, DndRegistry, PhoneNumber,
    PlatformDnc, SystemFlag, UsageLedger, User, UserPhone, Workspace,
)
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.metering import brakes, pools  # noqa: E402
from control_plane.scheduler.dialer import dial_call  # noqa: E402
from control_plane.scheduler.journal import DatabaseJournal  # noqa: E402
from control_plane.services import calls as call_service  # noqa: E402
from control_plane.services.telephony import DialAborted, place_call  # noqa: E402
from control_plane.sim import fake_telephony  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from control_plane.tenancy.queries import require_scoped  # noqa: E402
from core.briefs.contract import AttemptState  # noqa: E402
from core.briefs.plan import CallPlan  # noqa: E402
from core.config.settings import REPO_ROOT, get_settings  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.compliance_world import NOW, clean_slate, make_world, number, roomy, window  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.gate import dnd_list_exists  # noqa: E402

R = ReasonCode
COVERED: set[str] = set()


@pytest.fixture(autouse=True)
async def _slate(monkeypatch):
    await clean_slate()
    roomy(monkeypatch)
    yield
    await clean_slate()


@pytest.fixture
async def approved():
    return await make_world()


@pytest.fixture
async def sandbox():
    return await make_world(trust="sandbox", did=False)


def setting(monkeypatch, **values) -> None:
    for name, value in values.items():
        monkeypatch.setattr(get_settings(), name, value)


async def add(*rows) -> None:
    async with system_session() as session:
        session.add_all(rows)


async def edit(model, id_: str, **values) -> None:
    async with system_session() as session:
        row = await session.get(model, id_)
        for name, value in values.items():
            setattr(row, name, value)


async def flag(key: str, value) -> None:
    async with system_session() as session:
        await session.merge(SystemFlag(key=key, value=value))


async def caps(world, pool: str = "approved", **values) -> None:
    await flag(f"caps:{world.workspace_id}", {pool: values})


async def spent(*, usd: float, pool: str, workspace_id: str, updated_at: datetime = NOW) -> None:
    await add(
        UsageLedger(
            workspace_id=workspace_id, day=NOW.date(), source_kind="llm", source_id=str(uuid.uuid4()),
            category="usd", pool=pool, amount=usd, updated_at=updated_at,
        )
    )


def refused(decision, verdict: str, *codes: ReasonCode) -> None:
    assert (decision.verdict, set(decision.reasons)) == (verdict, set(codes)), decision.checks
    assert decision.permit is None and decision.destination_e164 is None and decision.max_duration_s is None
    assert (decision.retry_at is not None) == (verdict == "defer")


def allowed(decision, purpose: str) -> None:
    assert (decision.verdict, decision.reasons) == ("allow", ()), decision.checks
    assert decision.effective_purpose == purpose and decision.permit is not None


# --------------------------------------------------------------------------- #
#  What is allowed
# --------------------------------------------------------------------------- #


async def test_an_approved_workspace_calls_from_its_own_registered_number(approved):
    decision = await approved.ask(max_duration_s=300)
    allowed(decision, "service")
    assert decision.caller_id_e164 == approved.did and decision.outbound_trunk_id
    assert decision.max_duration_s == 300 and not decision.exempt
    (audit,) = await approved.audits(approved.asked[0])
    assert (audit.kind, audit.verdict, audit.gate_version, audit.id) == (
        "dial", "allow", gate.GATE_VERSION, decision.audit_id,
    )
    assert [c["check"] for c in audit.checks][:5] == ["dialing", "workspace", "number", "purpose", "trust"]


async def test_the_sandbox_may_call_its_own_phone_at_any_hour(sandbox):
    """The demo: a bargaining agent rings the user who set it up, at midnight."""
    decision = await sandbox.ask(
        sandbox.own_phone, self_demo=True, disclose_ai=False, now=NOW + timedelta(hours=13)
    )
    allowed(decision, "personal_self")
    assert decision.exempt and decision.caller_id_number_id is None  # the shared number


async def test_verification_of_a_phone_the_user_entered(sandbox):
    phone = number()
    await add(UserPhone(workspace_id=sandbox.workspace_id, user_id=sandbox.user_id, e164=phone))
    decision = await sandbox.ask(phone, requested_purpose="verification")
    allowed(decision, "verification")
    (audit,) = await sandbox.audits(sandbox.asked[0])
    assert audit.kind == "verification"


async def test_verification_is_no_way_to_call_a_stranger(sandbox):
    refused(await sandbox.ask(requested_purpose="verification"), "block", R.GATE_ERROR)


# --------------------------------------------------------------------------- #
#  One test per refusal
# --------------------------------------------------------------------------- #


def refusal(code: ReasonCode):
    """Marks the test that proves a code; the last test here counts them."""
    COVERED.add(code)
    return lambda test: test


@refusal(R.DIALING_PAUSED)
@pytest.mark.parametrize("state", [{"paused": True}, True, {"paused": "no"}, {}, "false"])
async def test_the_kill_switch(approved, state):
    await flag("dialing_paused", state)
    refused(await approved.ask(), "defer", R.DIALING_PAUSED)
    refused(await approved.ask(approved.own_phone, kind="wakeup"), "block", R.DIALING_PAUSED)
    await flag("dialing_paused", {"paused": False})
    allowed(await approved.ask(), "service")


async def test_an_expensive_hour_trips_the_breaker(approved, monkeypatch):
    setting(monkeypatch, global_hourly_spike_usd=1.0)
    await spent(usd=1.01, pool="platform", workspace_id=approved.workspace_id, updated_at=NOW - timedelta(minutes=5))
    refused(await approved.ask(), "defer", R.DIALING_PAUSED)
    async with system_session() as session:
        assert await brakes.dialing_paused(session), "until an admin resumes"
        await brakes.resume_dialing(session, actor="admin:test", at=NOW)
    allowed(await approved.ask(now=NOW + timedelta(minutes=1)), "service")


@refusal(R.WORKSPACE_SUSPENDED)
@pytest.mark.parametrize("who", ["workspace", "trust", "owner"])
async def test_a_suspended_workspace(approved, who):
    if who == "owner":
        await edit(User, approved.user_id, is_active=False)
    else:
        values = {"is_active": False} if who == "workspace" else {"trust_level": "suspended"}
        await edit(Workspace, approved.workspace_id, **values)
    refused(await approved.ask(), "block", R.WORKSPACE_SUSPENDED)
    refused(await approved.ask(approved.own_phone), "block", R.WORKSPACE_SUSPENDED)


@refusal(R.INVALID_NUMBER)
@pytest.mark.parametrize("phone", ["", "98000", "9800000000", "+91180012345", "+911800123456", "+91980000000012"])
async def test_not_a_phone_number(approved, phone):
    refused(await approved.ask(phone), "block", R.INVALID_NUMBER)


@refusal(R.COUNTRY_NOT_ALLOWED)
async def test_another_country(approved):
    refused(await approved.ask("+14155550123"), "block", R.COUNTRY_NOT_ALLOWED)


@refusal(R.CALLER_ID_NOT_REGISTERED)
async def test_no_registered_number_to_call_from():
    world = await make_world(did=False)
    refused(await world.ask(), "block", R.CALLER_ID_NOT_REGISTERED)
    base = {"workspace_id": world.workspace_id, "outbound_caller_id": True}
    ids = [str(uuid.uuid4()) for _ in range(5)]
    old = NOW - timedelta(days=1)
    await add(
        PhoneNumber(id=ids[0], e164=number(), outbound_trunk_id="ST", **base),  # not registered
        PhoneNumber(id=ids[1], e164=number(), registered_at=old, **base),  # no trunk
        PhoneNumber(id=ids[2], e164=number(), registered_at=old, outbound_trunk_id="ST", is_active=False, **base),
        PhoneNumber(id=ids[3], e164=number(), registered_at=NOW + timedelta(days=1), outbound_trunk_id="ST", **base),
        PhoneNumber(id=ids[4], e164=number(), registered_at=old, outbound_trunk_id="ST", is_shared=True, **base),
    )
    other = await make_world()
    async with system_session() as session:
        theirs = (
            await session.execute(select(PhoneNumber.id).where(PhoneNumber.e164 == other.did))
        ).scalar_one()
    for number_id in (None, *ids, theirs, "no-such-number"):
        refused(await world.ask(caller_id_number_id=number_id), "block", R.CALLER_ID_NOT_REGISTERED)


async def test_a_call_to_oneself_needs_the_shared_number(sandbox, monkeypatch):
    setting(monkeypatch, shared_did=None)
    refused(await sandbox.ask(sandbox.own_phone), "block", R.CALLER_ID_NOT_REGISTERED)


@refusal(R.NOT_APPROVED)
async def test_the_sandbox_calls_nobody_else(sandbox):
    refused(await sandbox.ask(), "block", R.NOT_APPROVED)
    refused(await sandbox.ask(self_demo=True), "block", R.NOT_APPROVED)
    refused(await sandbox.ask(requested_purpose="personal_self"), "block", R.NOT_APPROVED)
    # Entered but not verified, and verified but still disputed by its last owner.
    typed, disputed, another = number(), number(), number()
    ids = {"workspace_id": sandbox.workspace_id, "user_id": sandbox.user_id}
    other = await make_world()
    await add(
        UserPhone(e164=typed, **ids),
        UserPhone(e164=disputed, verified_at=NOW, pending_claim_until=NOW + timedelta(hours=1), **ids),
    )
    for phone in (typed, disputed, another, other.own_phone):
        refused(await sandbox.ask(phone), "block", R.NOT_APPROVED)


@refusal(R.GLOBAL_POOL_EXHAUSTED)
@pytest.mark.parametrize("limit", ["self", "approved", "platform", "calls"])
async def test_the_platform_budget(approved, monkeypatch, limit):
    other = await make_world()
    if limit == "calls":
        setting(monkeypatch, global_daily_calls=1)
        allowed(await other.ask(state=AttemptState.ABANDONED), "service")
        refused(await approved.ask(), "defer", R.GLOBAL_POOL_EXHAUSTED)
        refused(await approved.ask(approved.own_phone), "defer", R.GLOBAL_POOL_EXHAUSTED)
        return
    setting(monkeypatch, global_hourly_spike_usd=1_000)
    await flag("pools", {limit: 2.0})
    await spent(usd=1.99, pool=limit, workspace_id=other.workspace_id)
    phone = number()
    await add(UserPhone(workspace_id=approved.workspace_id, user_id=approved.user_id, e164=phone))
    calls = {
        "self": (approved.own_phone, {}), "approved": (number(), {}),
        "platform": (phone, {"requested_purpose": "verification"}),
    }
    for pool, (to, over) in calls.items():
        decision = await approved.ask(to, state=AttemptState.ABANDONED, **over)
        if pool == limit:
            refused(decision, "block" if over else "defer", R.GLOBAL_POOL_EXHAUSTED)
        else:
            assert decision.allowed, (pool, decision.reasons)


@refusal(R.USER_CAP_CALLS)
async def test_the_days_calls(approved):
    await caps(approved, calls=1)
    allowed(await approved.ask(state=AttemptState.ENDED), "service")
    decision = await approved.ask()
    refused(decision, "defer", R.USER_CAP_CALLS)
    assert decision.retry_at == datetime(2026, 3, 3, 18, 30, tzinfo=timezone.utc)  # midnight in India
    allowed(await approved.ask(approved.own_phone), "personal_self")  # another pool
    allowed(await approved.ask(now=NOW + timedelta(days=1)), "service")


@refusal(R.USER_CAP_MINUTES)
async def test_the_days_minutes(approved):
    await caps(approved, minutes=10)
    first = await approved.ask(state=AttemptState.ENDED, max_duration_s=540)
    assert first.max_duration_s == 540
    last = await approved.ask(state=AttemptState.ENDED, max_duration_s=540)
    assert last.max_duration_s == 60, "a call gets what is left"
    refused(await approved.ask(), "defer", R.USER_CAP_MINUTES)


@refusal(R.USER_CAP_USD)
async def test_the_days_money(approved):
    await caps(approved, usd=0.30)  # ten minutes at $0.03
    assert (await approved.ask(state=AttemptState.ENDED)).max_duration_s == 600
    refused(await approved.ask(), "defer", R.USER_CAP_USD)


@refusal(R.USER_CAP_TARGETS)
async def test_how_many_people_in_a_day(approved, monkeypatch):
    setting(monkeypatch, ws_daily_unique_targets=2)
    first = number()
    for phone in (first, number()):
        await approved.rang(phone, ago=timedelta(hours=1))
    refused(await approved.ask(), "defer", R.USER_CAP_TARGETS)
    allowed(await approved.ask(first), "service")


@refusal(R.CONCURRENCY)
async def test_lines_in_use(approved, monkeypatch):
    allowed(await approved.ask(), "service")
    refused(await approved.ask(), "defer", R.CONCURRENCY)  # one third-party call at a time
    for verdict in ("allow", "defer"):  # and one to oneself
        mine = await approved.ask(approved.own_phone, max_duration_s=60)
        assert mine.verdict == verdict
    assert mine.reasons == (R.CONCURRENCY,)
    other = await make_world()
    setting(monkeypatch, max_concurrent_calls=2)
    refused(await other.ask(), "defer", R.CONCURRENCY)
    # Others may not take the lines kept for people's own calls.
    setting(monkeypatch, max_concurrent_calls=4, personal_reserve_pct=50)
    allowed(await other.ask(), "service")
    third = await make_world()
    refused(await third.ask(), "defer", R.CONCURRENCY)
    allowed(await third.ask(third.own_phone), "personal_self")


@refusal(R.ON_DNC)
async def test_do_not_call_lists(approved):
    everywhere, here, contact, cleared = (number() for _ in range(4))
    ws = {"workspace_id": approved.workspace_id}
    await add(
        PlatformDnc(phone=everywhere, source="opt_out_confirmed"),
        PlatformDnc(phone=cleared, source="admin", cleared_at=NOW),
        PlatformDnc(phone=approved.own_phone, source="opt_out_confirmed"),
        DncEntry(phone=here, source="manual", **ws),
        Contact(phone_number=contact, do_not_call=True, **ws),
    )
    for phone in (everywhere, here, contact, approved.own_phone):
        refused(await approved.ask(phone), "block", R.ON_DNC)
    allowed(await approved.ask(cleared, state=AttemptState.ABANDONED), "service")
    other = await make_world()
    allowed(await other.ask(here, state=AttemptState.ABANDONED), "service")  # only that workspace's list
    refused(await other.ask(everywhere), "block", R.ON_DNC)


@refusal(R.DND_REGISTERED)
async def test_the_dnd_register(approved, monkeypatch):
    """B-4: a promotional recall to a registered number is refused and logged."""
    listed, agreed, withdrew, rang_us = (number() for _ in range(4))
    await dnd_list_exists()
    ws = {"workspace_id": approved.workspace_id}
    consents = [
        ConsentRecord(phone=phone, kind="marketing", status=status, recorded_at=NOW - timedelta(days=days), **ws)
        for phone, status, days in ((agreed, "granted", 1), (withdrew, "granted", 2), (withdrew, "withdrawn", 1))
    ]
    await add(
        *(DndRegistry(phone=p, preference="fully_blocked", source="seed_test") for p in (listed, agreed, withdrew, rang_us)),
        *consents,
        Call(phone_number=rang_us, direction="inbound", status="completed", ended_at=NOW, **ws),
    )
    setting(monkeypatch, compliance_allow_promotional=True)
    refused(await approved.ask(listed, kind="recall"), "block", R.DND_REGISTERED)
    (audit,) = await approved.audits(approved.asked[-1])
    assert (audit.purpose, audit.reason_codes) == ("promotional", ["DND_REGISTERED"])
    refused(await approved.ask(listed), "block", R.DND_REGISTERED)
    refused(await approved.ask(withdrew), "block", R.DND_REGISTERED)
    refused(await approved.ask(agreed, kind="campaign"), "block", R.DND_REGISTERED)
    for phone in (agreed, rang_us):
        allowed(await approved.ask(phone, state=AttemptState.ABANDONED), "service")
    allowed(await approved.ask(kind="recall"), "promotional")


@refusal(R.PROMOTIONAL_NOT_ALLOWED)
@pytest.mark.parametrize(
    "over", [{"kind": "recall"}, {"kind": "campaign"}, {"preset": "survey"}, {"requested_purpose": "promotional"}]
)
async def test_promotion_is_off_until_switched_on(approved, monkeypatch, over):
    await dnd_list_exists()
    refused(await approved.ask(**over), "block", R.PROMOTIONAL_NOT_ALLOWED)
    setting(monkeypatch, compliance_allow_promotional=True)
    async with system_session() as session:
        for row in (await session.execute(select(DndRegistry))).scalars():
            await session.delete(row)
    refused(await approved.ask(**over), "block", R.PROMOTIONAL_NOT_ALLOWED)  # no list to check against


def india(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, 3, hour, minute, tzinfo=gate.COUNTRY_TZ["+91"]).astimezone(timezone.utc)


@refusal(R.OUTSIDE_HOURS)
async def test_calling_hours_are_the_callees(approved):
    late = await approved.ask(now=india(21))
    refused(late, "defer", R.OUTSIDE_HOURS)
    assert late.retry_at == india(9) + timedelta(days=1)
    early = await approved.ask(now=india(8, 59))
    refused(early, "defer", R.OUTSIDE_HOURS)
    assert early.retry_at == india(9)
    for at in (india(9), india(20, 59)):
        allowed(await approved.ask(now=at, state=AttemptState.ABANDONED), "service")
    # A zone typed into a contact narrows the hours and never widens them.
    refused(await approved.ask(now=india(23), recipient_tz="America/New_York"), "defer", R.OUTSIDE_HOURS)
    refused(await approved.ask(now=india(10), recipient_tz="America/New_York"), "defer", R.OUTSIDE_HOURS)
    refused(await approved.ask(now=india(10), window=window("14:00", "15:00")), "defer", R.OUTSIDE_HOURS)
    refused(
        await approved.ask(approved.own_phone, now=india(10), window=window("14:00", "15:00")),
        "defer", R.OUTSIDE_HOURS,
    )


async def test_a_wider_window_setting_does_not_reach_a_request(approved):
    refused(await approved.ask(now=india(22), window=window("00:00", "23:59")), "defer", R.OUTSIDE_HOURS)


@refusal(R.FREQ_CAP_24H)
async def test_three_calls_a_day_to_one_person_from_everybody(approved):
    phone, others = number(), [await make_world() for _ in range(3)]
    for hours, world in zip((23, 5, 1), others, strict=True):
        await world.rang(phone, ago=timedelta(hours=hours))
    decision = await approved.ask(phone)
    refused(decision, "defer", R.FREQ_CAP_24H)
    assert decision.retry_at == NOW + timedelta(hours=1)
    allowed(await approved.ask(phone, now=NOW + timedelta(hours=1, minutes=1)), "service")


@refusal(R.FREQ_CAP_7D)
async def test_seven_calls_a_week_to_one_person(approved):
    phone, other = number(), await make_world()
    for hours in (167, 140, 120, 100, 70, 50, 30):
        await other.rang(phone, ago=timedelta(hours=hours))
    decision = await approved.ask(phone)
    refused(decision, "defer", R.FREQ_CAP_7D)
    assert decision.retry_at == NOW + timedelta(hours=1)


@refusal(R.FREQ_CAP_IN_FLIGHT)
async def test_nobody_is_rung_twice_at_once(approved):
    phone, other = number(), await make_world()
    allowed(await other.ask(phone), "service")
    refused(await approved.ask(phone), "defer", R.FREQ_CAP_IN_FLIGHT)


@refusal(R.SELF_CAP)
async def test_how_often_ones_own_phone(approved, monkeypatch):
    setting(monkeypatch, self_phone_daily_calls=2)
    for _ in range(2):
        await approved.rang(approved.own_phone, ago=timedelta(hours=1), purpose="personal_self")
    refused(await approved.ask(approved.own_phone), "defer", R.SELF_CAP)
    refused(await approved.ask(approved.own_phone, kind="reminder"), "block", R.SELF_CAP)


@refusal(R.VERIFY_CAP)
@pytest.mark.parametrize("cap", ["number", "workspace"])
async def test_how_many_verification_calls(sandbox, cap):
    phone, other = number(), await make_world()
    await add(UserPhone(workspace_id=sandbox.workspace_id, user_id=sandbox.user_id, e164=phone))
    if cap == "number":  # whoever asked
        for world in (other, sandbox):
            await world.rang(phone, ago=timedelta(hours=1), purpose="verification")
    else:
        for _ in range(3):
            await sandbox.rang(number(), ago=timedelta(hours=1), purpose="verification")
    refused(await sandbox.ask(phone, requested_purpose="verification"), "block", R.VERIFY_CAP)


@refusal(R.AGENT_NOT_READY)
@pytest.mark.parametrize("problem", ["none", "unknown", "disabled", "no key", "another workspace's"])
async def test_an_agent_that_could_not_speak(approved, problem):
    agent_id = {"none": None, "unknown": "nope"}.get(problem, approved.agent_id)
    if problem == "disabled":
        await edit(Agent, agent_id, is_active=False)
    elif problem == "no key":
        await edit(Agent, agent_id, config={"stt": {"links": [{"provider": "assemblyai", "model": "x"}]}})
    elif problem == "another workspace's":
        agent_id = (await make_world()).agent_id
    refused(await approved.ask(agent_id=agent_id), "block", R.AGENT_NOT_READY)


@refusal(R.DISCLOSURE_REQUIRED)
async def test_others_are_told_they_talk_to_an_ai(approved):
    refused(await approved.ask(disclose_ai=False), "block", R.DISCLOSURE_REQUIRED)


@refusal(R.GATE_ERROR)
@pytest.mark.parametrize(
    "broken", ["pools", "caps", "unknown cap", "window", "time zone", "negative limit", "check raises", "naive clock"]
)
async def test_when_in_doubt_nobody_is_called(approved, monkeypatch, broken):
    over = {}
    if broken == "pools":
        await flag("pools", {"approved": "lots"})
    elif broken == "caps":
        await flag(f"caps:{approved.workspace_id}", ["no"])
    elif broken == "unknown cap":
        await caps(approved, call=5)
    elif broken == "window":
        setting(monkeypatch, calling_window="whenever")
    elif broken == "time zone":
        over["recipient_tz"] = "Mars/Olympus"
    elif broken == "negative limit":
        setting(monkeypatch, global_daily_calls=-1)
    elif broken == "naive clock":
        over["now"] = NOW.replace(tzinfo=None)
    else:
        async def broken_query(session, *_args, **_kwargs):
            await session.execute(select(func.no_such_function()))

        monkeypatch.setattr(gate, "_check_dnc", broken_query)
    refused(await approved.ask(**over), "defer", R.GATE_ERROR)
    (audit,) = await approved.audits(approved.asked[-1])  # written although the transaction had failed
    assert audit.reason_codes == ["GATE_ERROR"]


@pytest.mark.parametrize("lie", ["phone", "attempt of another brief", "no attempt", "decided already"])
async def test_a_request_that_contradicts_the_records(approved, lie):
    allowed(await approved.ask(), "service")
    async with system_session() as session:
        attempt = (
            await session.execute(select(BriefAttempt).where(BriefAttempt.call_id == approved.asked[0]))
        ).scalar_one()
        call = await session.get(Call, attempt.call_id)
        if lie != "decided already":
            attempt.permit_nonce = None
    req = gate.DialRequest(
        call_id=call.id, attempt_id=attempt.id, phone=call.phone_number, caller_id_number_id=None,
        requested_purpose=None, self_demo=False, workspace_id=approved.workspace_id, user_id=approved.user_id,
        agent_id=approved.agent_id, brief_id=attempt.brief_id, contact_id=None, actor="t", is_admin_actor=False,
        recipient_tz=None, disclose_ai=True, window=None, now=NOW, kind="scheduled_intent",
    )
    change = {
        "phone": {"phone": number()}, "attempt of another brief": {"brief_id": "other"},
        "no attempt": {"attempt_id": None}, "decided already": {},
    }[lie]
    with approved.scope():
        async with session_scope() as session:
            refused(await can_dial(session, replace(req, **change)), "defer", R.GATE_ERROR)


async def test_the_gate_judges_only_the_workspace_it_runs_in(approved, sandbox):
    with sandbox.scope(), pytest.raises(ValueError, match="scope"):
        async with session_scope() as session:
            await can_dial(session, gate.DialRequest(**{
                **{f: None for f in gate.DialRequest.__dataclass_fields__}, "workspace_id": approved.workspace_id,
                "phone": number(), "now": NOW,
            }))


async def test_several_reasons_are_all_reported(approved):
    phone = number()
    await add(PlatformDnc(phone=phone, source="admin"))
    refused(
        await approved.ask(phone, now=india(22), disclose_ai=False), "block",
        R.ON_DNC, R.DISCLOSURE_REQUIRED, R.OUTSIDE_HOURS,
    )


async def test_a_preview_books_and_records_nothing(approved):
    def request(**over):
        values = {f: None for f in gate.DialRequest.__dataclass_fields__}
        return gate.DialRequest(**{
            **values, "call_id": "preview", "phone": number(), "workspace_id": approved.workspace_id, "actor": "t",
            "self_demo": False, "is_admin_actor": False, "disclose_ai": True, "now": NOW,
            "kind": "scheduled_intent", **over,
        })

    with approved.scope():
        async with session_scope() as session:
            fine = await preview_dial(session, request())
            late = await preview_dial(session, request(now=india(22)))
    assert (fine.verdict, fine.permit, fine.audit_id) == ("allow", None, None)
    assert late.reasons == (R.OUTSIDE_HOURS,)
    async with system_session() as session:
        assert (await session.execute(select(func.count()).select_from(UsageLedger))).scalar_one() == 0
    assert await approved.audits("preview") == []


# --------------------------------------------------------------------------- #
#  Transfers
# --------------------------------------------------------------------------- #


async def transfer(world, destination: str, *, direction: str = "inbound", now: datetime = NOW, ended=None):
    async with system_session() as session:
        call = Call(
            workspace_id=world.workspace_id, agent_id=world.agent_id, direction=direction, phone_number=number(),
            status="in_progress", ended_at=ended,
        )
        session.add(call)
    return await ask_transfer(world, call.id, destination, now=now), call.id


async def ask_transfer(world, call_id: str, destination: str, *, now: datetime = NOW):
    with world.scope():
        async with session_scope() as session:
            return await can_transfer(session, await require_scoped(session, Call, call_id), destination, now=now)


async def front_desk(world, phone: str | None) -> str | None:
    config = {"name": "A", "goal": "Talk.", "transfer_number": phone}
    await edit(Agent, world.agent_id, config=config)
    return phone


@refusal(R.TRANSFERS_OFF)
@pytest.mark.parametrize("label", ["owner", "front_desk", "helpline"])
async def test_transfers_are_off_until_switched_on(approved, monkeypatch, label):
    setting(monkeypatch, transfers_enabled=False)
    await front_desk(approved, number())
    refused((await transfer(approved, label))[0], "block", R.TRANSFERS_OFF)


@pytest.mark.parametrize("stop", ["kill switch", "pool", "usd", "minutes", "spike"])
async def test_a_transfer_to_the_owner_is_spending_like_any_other(approved, monkeypatch, stop):
    if stop == "kill switch":
        await flag("dialing_paused", {"paused": True})
    elif stop == "pool":
        await flag("pools", {"self": 0})
    elif stop == "spike":
        setting(monkeypatch, global_hourly_spike_usd=0.1)
        await spent(usd=0.2, pool="platform", workspace_id=approved.workspace_id)
    else:
        # Nothing ends a transferred call, so it must fit whole.
        await caps(approved, "self", **{stop: {"usd": 0.29, "minutes": 9}[stop]})
    code = {"pool": R.GLOBAL_POOL_EXHAUSTED, "usd": R.USER_CAP_USD, "minutes": R.USER_CAP_MINUTES}
    refused((await transfer(approved, "owner"))[0], "block", code.get(stop, R.DIALING_PAUSED))


@refusal(R.HELPLINE_CAP)
async def test_the_helpline_needs_no_budget_but_has_a_cap_and_obeys_the_kill_switch(sandbox, monkeypatch):
    await flag("pools", {"self": 0, "sandbox": 0, "approved": 0, "platform": 0})
    decision, call_id = await transfer(sandbox, "helpline")
    assert decision.allowed
    refused(await ask_transfer(sandbox, call_id, "helpline"), "block", R.HELPLINE_CAP)
    assert (await transfer(sandbox, "helpline"))[0].allowed
    refused((await transfer(sandbox, "helpline"))[0], "block", R.HELPLINE_CAP)
    async with system_session() as session:
        assert await pools.lifetime_spent(session) == pytest.approx(2 * pools.call_cost(gate.TRANSFER_S))
    await flag("dialing_paused", {"paused": True})
    other = await make_world(trust="sandbox")
    refused((await transfer(other, "helpline"))[0], "block", R.DIALING_PAUSED)


@pytest.mark.parametrize("purpose,cap", [("service", 3), ("personal_self", 30), ("verification", 2)])
async def test_a_call_the_carrier_had_no_line_for_rang_nobody(approved, monkeypatch, purpose, cap):
    """It does not count towards the caps, but it cannot go on for ever either."""
    monkeypatch.setattr(get_settings(), "self_daily_usd", 100)
    own = purpose == "personal_self"
    phone = approved.own_phone if own else number()
    request = {"requested_purpose": purpose}
    if purpose == "verification":
        async with system_session() as session:
            session.add(UserPhone(workspace_id=approved.workspace_id, user_id=approved.user_id, e164=phone))
    ended = {"state": AttemptState.ABANDONED}

    async def before(n, **how):
        for i in range(n):
            await approved.rang(phone, ago=timedelta(minutes=10 + i), purpose=purpose, **how)

    await before(cap - 1, sip=486)
    await before(10, sip=503, after_s=1)
    await before(gate.REFUSED_DAILY - 11, sip=429, after_s=2)
    assert (await approved.ask(phone, **ended, **request)).allowed
    await before(1, sip=503, after_s=4)
    assert not (await approved.ask(phone, **ended, **request)).allowed, "a storm of refusals"
    monkeypatch.setattr(gate, "REFUSED_DAILY", 1_000)
    assert (await approved.ask(phone, **ended, **request)).allowed


@pytest.mark.parametrize("how,allowed", [
    ({"after_s": 1}, True), ({"after_s": 20}, False), ({"after_s": -2}, False), ({"after_s": 1, "ringing": True}, False),
])
async def test_a_refused_call_that_may_have_rung_counts(approved, how, allowed):
    """Whatever the code says: the carrier took long, a clock is wrong, or the worker saw it ring."""
    phone = number()
    for n in range(2):
        await approved.rang(phone, ago=timedelta(minutes=30 + n), sip=486)
    await approved.rang(phone, ago=timedelta(minutes=10), sip=503, **how)
    assert (await approved.ask(phone)).allowed is allowed


async def test_a_transferred_call_rings_the_person_like_any_other(approved):
    """It counts towards how often one person is called, by everybody."""
    phone = await front_desk(approved, number())
    await caps(approved, calls=100, minutes=1_000, usd=100)
    allowed_ones = [(await transfer(approved, "front_desk"))[0].allowed for _ in range(4)]
    assert allowed_ones == [True, True, True, False]
    refused(await (await make_world()).ask(phone), "defer", R.FREQ_CAP_24H)


@refusal(R.TRANSFER_FAILED)
async def test_a_failed_transfer_is_on_record(sandbox):
    decision, call_id = await transfer(sandbox, "owner")
    with sandbox.scope():
        async with session_scope() as session:
            call = await require_scoped(session, Call, call_id)
            assert await gate.transfer_failed(session, call, decision.audit_id, error="603", now=NOW)
            assert not await gate.transfer_failed(session, call, decision.audit_id + 10_000, error="603", now=NOW)
    asked, failed = sorted(await sandbox.audits(call_id), key=lambda row: row.id)
    assert (asked.verdict, failed.kind, failed.reason_codes) == ("allow", "transfer_failed", ["TRANSFER_FAILED"])
    assert failed.phone == sandbox.own_phone

@refusal(R.TRANSFER_DESTINATION_NOT_ALLOWED)
async def test_a_transfer_goes_to_a_label_never_to_a_number(approved):
    for destination in ("+919812345678", approved.own_phone, "", "boss", "front_desk"):
        decision, call_id = await transfer(approved, destination)
        refused(decision, "block", R.TRANSFER_DESTINATION_NOT_ALLOWED)
        (audit,) = await approved.audits(call_id)
        assert (audit.kind, audit.verdict) == ("transfer", "block")


async def test_transfer_to_the_owner_and_the_helpline(sandbox):
    decision, call_id = await transfer(sandbox, "owner", now=india(23))
    assert (decision.verdict, decision.destination_e164) == ("allow", sandbox.own_phone)
    (audit,) = await sandbox.audits(call_id)
    assert (audit.kind, audit.phone, audit.id) == ("transfer", sandbox.own_phone, decision.audit_id)
    decision, _ = await transfer(sandbox, "helpline", now=india(3))
    assert (decision.verdict, decision.destination_e164) == ("allow", get_settings().helpline_number)


async def test_the_sandbox_transfers_to_no_typed_number(sandbox):
    await front_desk(sandbox, number())
    refused((await transfer(sandbox, "front_desk"))[0], "block", R.NOT_APPROVED)
    await front_desk(sandbox, sandbox.own_phone)
    assert (await transfer(sandbox, "front_desk"))[0].destination_e164 == sandbox.own_phone


async def test_a_transfer_to_others_passes_the_whole_gate(approved):
    phone = await front_desk(approved, number())
    decision, _ = await transfer(approved, "front_desk")
    assert (decision.verdict, decision.destination_e164) == ("allow", phone)
    late, call_id = await transfer(approved, "front_desk", now=india(22))
    refused(late, "block", R.OUTSIDE_HOURS)  # nobody calls back for a transfer
    await add(PlatformDnc(phone=phone, source="admin"))
    refused((await transfer(approved, "front_desk"))[0], "block", R.ON_DNC)
    unregistered = await make_world(did=False)
    await front_desk(unregistered, number())
    refused((await transfer(unregistered, "front_desk"))[0], "block", R.CALLER_ID_NOT_REGISTERED)
    await front_desk(approved, "+14155550123")
    refused((await transfer(approved, "front_desk"))[0], "block", R.COUNTRY_NOT_ALLOWED)
    broken = await front_desk(approved, number())
    assert broken
    await flag("pools", "nonsense")
    refused((await transfer(approved, "front_desk"))[0], "block", R.GATE_ERROR)


async def test_only_a_live_phone_call_is_transferred_and_not_forever(sandbox):
    refused((await transfer(sandbox, "owner", direction="web"))[0], "block", R.TRANSFER_DESTINATION_NOT_ALLOWED)
    refused((await transfer(sandbox, "owner", ended=NOW))[0], "block", R.TRANSFER_DESTINATION_NOT_ALLOWED)
    await caps(sandbox, "self", usd=5)
    _, call_id = await transfer(sandbox, "owner")
    results = await asyncio.gather(*(ask_transfer(sandbox, call_id, "owner") for _ in range(5)))
    assert sum(r.allowed for r in results) == gate.MAX_TRANSFERS - 1
    async with system_session() as session:
        booked = await session.execute(
            select(func.sum(UsageLedger.amount)).where(
                UsageLedger.workspace_id == sandbox.workspace_id, UsageLedger.category == "seconds"
            )
        )
    assert booked.scalar_one() == gate.MAX_TRANSFERS * gate.TRANSFER_S, "transferred minutes cost money too"


# --------------------------------------------------------------------------- #
#  Races: every limit has room for one, several ask at once
# --------------------------------------------------------------------------- #


async def _one_gets_through(asks, code: ReasonCode) -> None:
    decisions = await asyncio.gather(*asks)
    assert [d.verdict for d in decisions].count("allow") == 1, [d.reasons for d in decisions]
    for decision in decisions:
        assert decision.allowed or code in decision.reasons


N = 4


@pytest.mark.parametrize("cap", ["calls", "minutes", "usd"])
async def test_race_for_the_last_call_of_a_workspace(approved, cap):
    value = {"calls": 1, "minutes": 1, "usd": 0.03}[cap]
    await caps(approved, concurrent=100, **{cap: value})
    await _one_gets_through((approved.ask() for _ in range(N)), R[f"USER_CAP_{cap.upper()}"])


@pytest.mark.parametrize("cap", ["calls", "minutes", "usd"])
async def test_race_for_the_last_call_to_oneself(sandbox, cap):
    # One call to oneself at a time, so the limit is met by calls that have ended.
    value = {"calls": 1, "minutes": 1, "usd": 0.03}[cap]
    await caps(sandbox, "self", **{cap: value})
    asks = (sandbox.ask(sandbox.own_phone, state=AttemptState.ENDED) for _ in range(N))
    await _one_gets_through(asks, R[f"USER_CAP_{cap.upper()}"])


@pytest.mark.parametrize("pool", ["self", "approved", "platform", "calls"])
async def test_race_for_the_last_of_the_platform_budget(monkeypatch, pool):
    worlds = [await make_world() for _ in range(N)]
    if pool == "calls":
        setting(monkeypatch, global_daily_calls=1)
    else:
        await flag("pools", {pool: 0.04})
    asks = []
    for world in worlds:
        if pool == "self":
            asks.append(world.ask(world.own_phone))
        elif pool == "platform":
            phone = number()
            await add(UserPhone(workspace_id=world.workspace_id, user_id=world.user_id, e164=phone))
            asks.append(world.ask(phone, requested_purpose="verification"))
        else:
            asks.append(world.ask())
    await _one_gets_through(asks, R.GLOBAL_POOL_EXHAUSTED)


async def test_race_for_the_last_line(approved, monkeypatch):
    await _one_gets_through((approved.ask() for _ in range(N)), R.CONCURRENCY)
    await clean_slate()
    setting(monkeypatch, max_concurrent_calls=1, personal_reserve_pct=0)
    worlds = [await make_world() for _ in range(N)]
    await _one_gets_through((w.ask() for w in worlds), R.CONCURRENCY)
    await clean_slate()
    await _one_gets_through((w.ask(w.own_phone) for w in worlds), R.CONCURRENCY)


async def test_race_to_ring_the_same_person(monkeypatch):
    phone, worlds = number(), [await make_world() for _ in range(N)]
    await _one_gets_through((w.ask(phone) for w in worlds), R.FREQ_CAP_IN_FLIGHT)
    for cap, code in (("freq_cap_24h", R.FREQ_CAP_24H), ("freq_cap_7d", R.FREQ_CAP_7D)):
        with monkeypatch.context() as patch:
            patch.setattr(get_settings(), cap, 1)
            await clean_slate()
            phone = number()
            await _one_gets_through((w.ask(phone, state=AttemptState.ENDED) for w in worlds), code)


async def test_race_for_the_last_new_person_of_the_day(approved, monkeypatch):
    setting(monkeypatch, ws_daily_unique_targets=1)
    await caps(approved, concurrent=100)
    await _one_gets_through((approved.ask(state=AttemptState.ENDED) for _ in range(N)), R.USER_CAP_TARGETS)


async def test_race_for_the_last_self_and_verification_call(sandbox, monkeypatch):
    setting(monkeypatch, self_phone_daily_calls=1, verify_per_target_daily=1)
    asks = (sandbox.ask(sandbox.own_phone, state=AttemptState.ENDED) for _ in range(N))
    await _one_gets_through(asks, R.SELF_CAP)
    phone = number()
    await add(UserPhone(workspace_id=sandbox.workspace_id, user_id=sandbox.user_id, e164=phone))
    verify = {"requested_purpose": "verification", "state": AttemptState.ENDED}
    await _one_gets_through((sandbox.ask(phone, **verify) for _ in range(N)), R.VERIFY_CAP)
    setting(monkeypatch, verify_per_target_daily=9, verify_per_ws_daily=2)
    phones = [number() for _ in range(N)]
    await add(*(UserPhone(workspace_id=sandbox.workspace_id, user_id=sandbox.user_id, e164=p) for p in phones))
    await _one_gets_through((sandbox.ask(p, **verify) for p in phones), R.VERIFY_CAP)


async def _admit(world, seconds: int = 600, *, direction: str = "web") -> costguard.Admission:
    with world.scope():
        async with session_scope() as session:
            return await costguard.admit(
                session, call_id=str(uuid.uuid4()), direction=direction, seconds=seconds, now=NOW
            )


@pytest.mark.parametrize(
    "cap,code", [("calls", "USER_CAP_CALLS"), ("usd", "USER_CAP_USD"), ("pool", "GLOBAL_POOL_EXHAUSTED")]
)
async def test_race_for_the_last_browser_call(sandbox, monkeypatch, cap, code):
    worlds = [sandbox] * N
    if cap == "calls":
        setting(monkeypatch, web_daily_calls=1)
    elif cap == "usd":
        await caps(sandbox, "sandbox", usd=0.04)
    else:
        await flag("pools", {"sandbox": 0.04})
        worlds = [await make_world(trust="sandbox", did=False) for _ in range(N)]
    # Unexpected exceptions keep their own traceback.
    results = await asyncio.gather(*(_admit(w) for w in worlds))
    granted = [r.seconds for r in results if r]
    assert len(granted) == 1 and granted[0] <= 600
    assert {r.reason for r in results if not r} == {code}


async def test_a_suspended_workspace_gets_no_browser_call(sandbox):
    await edit(Workspace, sandbox.workspace_id, trust_level="suspended")
    assert (await _admit(sandbox)).reason == "WORKSPACE_SUSPENDED"


# --------------------------------------------------------------------------- #
#  No way around the gate (§6.8)
# --------------------------------------------------------------------------- #


def _plan(call_id: str, phone: str, world, attempt_id: str | None) -> CallPlan:
    return CallPlan(
        call_id=call_id, workspace_id=world.workspace_id, attempt_id=attempt_id, phone=phone, direction="outbound",
        purpose="service", timezone="Asia/Kolkata", agent_config={}, max_duration_s=600, call_token="t",
        caller_id_e164=world.did,
    )


async def _attempt(call_id: str) -> BriefAttempt:
    async with system_session() as session:
        return (
            await session.execute(select(BriefAttempt).where(BriefAttempt.call_id == call_id))
        ).scalar_one()


async def test_only_a_permit_of_the_gate_dials_and_only_once(approved):
    decision = await approved.ask()
    call_id, real = approved.asked[0], decision.permit
    attempt = await _attempt(call_id)
    async with system_session() as session:
        (await session.get(BriefAttempt, attempt.id)).lease_owner = "me"
    clock = FakeClock(NOW)
    journal = DatabaseJournal(
        workspace_id=approved.workspace_id, call_id=call_id, attempt_id=attempt.id, owner="me", clock=clock
    )
    plan = _plan(call_id, real.phone, approved, attempt.id)
    # Signed with the right key for the right call, but the gate never recorded it.
    bound = {"call_id": call_id, "phone": real.phone, "caller_id": approved.did, "now": NOW}
    homemade = issue_permit(attempt_id=attempt.id, **bound)
    unbound = issue_permit(attempt_id=None, **bound)
    other = number()
    with fake_telephony() as fake:
        for permit, to, at in (
            (replace(real, sig="0" * 64), plan, NOW),
            (replace(real, phone=other), replace_phone(plan, other), NOW),
            (replace(real, exp=real.exp + 3600), plan, NOW),
            (real, replace_phone(plan, other), NOW),
            (real, plan.model_copy(update={"call_id": "other"}), NOW),
            (real, plan, NOW + timedelta(seconds=121)),
            (unbound, plan, NOW),
            (replace(real, caller_id=other), plan.model_copy(update={"caller_id_e164": other}), NOW),
            (real, plan.model_copy(update={"caller_id_e164": other}), NOW),
            (real, plan.model_copy(update={"caller_id_e164": None}), NOW),
        ):
            with pytest.raises(PermitInvalid):
                await place_call(permit, to, journal, clock=FakeClock(at))
        with pytest.raises(DialAborted):
            await place_call(homemade, plan, journal, clock=clock)
        assert fake.sip_requests == []

        await place_call(real, plan, journal, clock=clock)
        assert len(fake.sip_requests) == 1
        with pytest.raises(DialAborted):
            await place_call(real, plan, journal, clock=clock)
        assert len(fake.sip_requests) == 1
    assert (await _attempt(call_id)).permit_used_at is not None


def replace_phone(plan: CallPlan, phone: str) -> CallPlan:
    return plan.model_copy(update={"phone": phone})


async def test_every_phone_that_rings_has_a_consumed_permit_and_an_audit_row(gate_open):
    """Whatever creates a call, only the dialer rings, and only with the gate's permit."""
    ws = DEFAULT_WORKSPACE_ID
    blocked = number()
    await add(PlatformDnc(phone=blocked, source="admin"))
    async with system_session() as session:
        agent = Agent(workspace_id=ws, name="A", config={"name": "A", "goal": "Talk."})
        session.add(agent)
    with fake_telephony() as fake, with_scope(ws):
        async with session_scope() as session:
            single = await call_service.launch(session, agent_id=agent.id, phone_number=number())
            stopped = await call_service.launch(session, agent_id=agent.id, phone_number=blocked)
            batch = await call_service.launch_batch(
                session, agent_id=agent.id, contacts=[{"phone_number": number()}, {"phone_number": number()}]
            )
        assert fake.sip_requests == [], "nothing rings while a request is served"
        ids = [single.id, stopped.id, *(b["call_id"] for b in batch)]
        for call_id in ids:
            await dial_call(call_id)
    assert len(fake.sip_requests) == 3 and blocked not in fake.sip_requests
    async with system_session() as session:
        for call_id in ids:
            attempt = (
                await session.execute(select(BriefAttempt).where(BriefAttempt.call_id == call_id))
            ).scalar_one()
            (audit,) = (
                await session.execute(select(ComplianceAudit).where(ComplianceAudit.call_id == call_id))
            ).scalars()
            assert audit.id == attempt.audit_id
            if call_id == stopped.id:
                assert (audit.verdict, attempt.permit_nonce, attempt.sip_requested_at) == ("block", None, None)
            else:
                assert audit.verdict == "allow"
                assert attempt.permit_nonce and attempt.permit_used_at <= attempt.sip_requested_at


async def test_a_cancel_after_the_permit_stops_the_dial(approved):
    for before in ("consume_permit", "still_wanted"):
        world = await make_world()
        decision = await world.ask()
        attempt = await _attempt(world.asked[0])
        async with system_session() as session:
            (await session.get(BriefAttempt, attempt.id)).lease_owner = "me"

        class Cancelled(DatabaseJournal):
            pass

        async def cancel(self, *args, _step=before):
            async with system_session() as session:
                (await session.get(Call, self.call_id)).status = "canceled"
            return await getattr(DatabaseJournal, _step)(self, *args)

        setattr(Cancelled, before, cancel)
        journal = Cancelled(
            workspace_id=world.workspace_id, call_id=world.asked[0], attempt_id=attempt.id, owner="me",
            clock=FakeClock(NOW),
        )
        with fake_telephony() as fake:
            with contextlib.suppress(DialAborted):
                await place_call(
                    decision.permit, _plan(world.asked[0], decision.permit.phone, world, attempt.id), journal,
                    clock=FakeClock(NOW),
                )
            assert fake.sip_requests == [] and not fake.rooms


#: name -> (file, function) that may mention it outside its definition.
ONLY_IN = {
    "create_sip_participant": {("control_plane/services/telephony.py", "_ring")},
    "transfer_sip_participant": {("worker/transport.py", "transfer_with_approval")},
    "issue_permit": {("control_plane/compliance/gate.py", "can_dial")},
    "place_call": {
        ("control_plane/scheduler/dialer.py", "dial_call"),
        ("control_plane/sim/headless.py", "run_headless_call"),
        ("control_plane/services/telephony.py", "place_call"),  # hands over to the backend
    },
    "transfer_with_approval": {("worker/transport.py", "transfer")},
}


def test_who_can_dial_or_transfer():
    found: dict[str, set] = {name: set() for name in ONLY_IN}
    for top in ("control_plane", "core", "worker", "scripts", "bench"):
        for path in sorted((REPO_ROOT / top).rglob("*.py")):
            _uses(ast.parse(path.read_text()), path.relative_to(REPO_ROOT).as_posix(), found)
    assert found == ONLY_IN


def _uses(tree: ast.AST, file: str, found: dict[str, set], function: str = "<module>") -> None:
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in found:
                found[name].add((file, function))
            # getattr(client.sip, "create_sip_participant")
            for arg in node.args:
                if isinstance(arg, ast.Constant) and arg.value in found and name in ("getattr", "methodcaller"):
                    found[arg.value].add((file, function))
        inner = node.name if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else function
        _uses(node, file, found, inner)


async def test_the_budget_returns_what_a_call_did_not_use(approved):
    """Booked in full when allowed, settled at the end."""
    await approved.ask(max_duration_s=600)
    with approved.scope():
        async with session_scope() as session:
            booked = await pools.total(session, category="seconds", at=NOW, workspace_id=approved.workspace_id)
            assert booked == 600
            await lifecycle.finalise(session, approved.asked[0], status="canceled", now=NOW)
            assert await pools.total(session, category="seconds", at=NOW, workspace_id=approved.workspace_id) == 0
            assert await pools.total(session, category="calls", at=NOW, workspace_id=approved.workspace_id) == 0


def test_every_reason_has_a_test():
    assert COVERED == set(ReasonCode)
