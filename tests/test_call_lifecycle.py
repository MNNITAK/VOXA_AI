"""One phone rings once, and every call ends with the right record (§5.2, §5.3, §5.7).

The dial runs for real - brief, gate, permit, database journal - against
``FakeTelephony``, which counts how often a phone rang.
"""

from __future__ import annotations

import asyncio
import itertools
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import func, select, update  # noqa: E402

from control_plane.briefs import lifecycle  # noqa: E402
from control_plane.compliance.permit import AttemptJournal  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    DEFAULT_WORKSPACE_ID,
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Campaign,
    CampaignContact,
    Contact,
    Job,
    UsageLedger,
)
from control_plane.db.session import init_db, session_scope  # noqa: E402
from control_plane.main import app  # noqa: E402
from control_plane.scheduler import dialer  # noqa: E402
from control_plane.scheduler.dialer import dial_call  # noqa: E402
from control_plane.scheduler.journal import DatabaseJournal  # noqa: E402
from control_plane.scheduler.reconciler import reconcile_once  # noqa: E402
from control_plane.security.calltoken import mint_call_token  # noqa: E402
from control_plane.services import calls as call_service  # noqa: E402
from control_plane.services.telephony import DialAborted  # noqa: E402
from control_plane.sim import CRASH_POINTS, CrashingJournal, Outcome, SimulatedCrash, fake_telephony  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from core.briefs.contract import AttemptState  # noqa: E402
from core.briefs.outcome import call_status_for, call_status_for_disconnect  # noqa: E402
from core.config.enums import CallStatus, FinalSource  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.calls import park_other_dials  # noqa: E402
from tests.db import system_session  # noqa: E402

#: These tests are about what happens once a call may be made.
pytestmark = pytest.mark.usefixtures("gate_open")

API = "/api/v1"
INTERNAL = "/internal/v1"
WS = DEFAULT_WORKSPACE_ID
_numbers = itertools.count(919810000001)
TRANSCRIPT = [{"speaker": "agent", "text": "Hello."}, {"speaker": "user", "text": "Yes, Tuesday."}]


def now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await init_db()

    async def ready(*_args):
        return None

    monkeypatch.setattr(call_service, "_require_ready", ready)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def make_agent() -> str:
    async with system_session() as session:
        config = AgentConfig(name="Lifecycle", goal="Confirm.").model_dump(mode="json")
        agent = Agent(workspace_id=WS, name="Lifecycle", config=config)
        session.add(agent)
    return agent.id


async def make_campaign(**values) -> tuple[str, str]:
    """``(campaign_id, phone)`` of a campaign with one contact."""
    phone = f"+{next(_numbers)}"
    agent_id = await make_agent()
    async with system_session() as session:
        campaign = Campaign(
            workspace_id=WS, name="C", agent_id=agent_id, max_attempts=3, total_contacts=1, **values
        )
        session.add(campaign)
        await session.flush()
        session.add(CampaignContact(workspace_id=WS, campaign_id=campaign.id, phone_number=phone))
    return campaign.id, phone


async def launch(**kwargs) -> str:
    agent_id = kwargs.pop("agent_id", None) or await make_agent()
    phone = kwargs.pop("phone_number", None) or f"+{next(_numbers)}"
    with with_scope(WS):
        async with session_scope() as session:
            return (
                await call_service.launch(session, agent_id=agent_id, phone_number=phone, **kwargs)
            ).id


async def dial(call_id: str, **kwargs) -> None:
    with with_scope(WS):
        await dial_call(call_id, **kwargs)


async def finalise(call_id: str, **report) -> None:
    with with_scope(WS):
        async with session_scope() as session:
            await lifecycle.finalise(session, call_id, **report)


async def rows(call_id: str) -> tuple[Call, BriefAttempt | None, CallBrief | None]:
    async with system_session() as session:
        call = await session.get(Call, call_id)
        attempt = await session.get(BriefAttempt, call.attempt_id) if call.attempt_id else None
        brief = await session.get(CallBrief, call.brief_id) if call.brief_id else None
        return call, attempt, brief


async def ledger(call_id: str) -> dict[str, Decimal]:
    async with system_session() as session:
        found = await session.execute(
            select(UsageLedger.category, UsageLedger.amount).where(UsageLedger.source_id == call_id)
        )
        return {category: amount for category, amount in found.all()}


async def campaign_rows(campaign_id: str) -> tuple[Campaign, CampaignContact]:
    async with system_session() as session:
        contact = (
            await session.execute(
                select(CampaignContact).where(CampaignContact.campaign_id == campaign_id)
            )
        ).scalar_one()
        return await session.get(Campaign, campaign_id), contact


async def age(call_id: str, seconds: float) -> None:
    """Make everything about a call look ``seconds`` older."""
    delta = timedelta(seconds=seconds)
    async with system_session() as session:
        call = await session.get(Call, call_id)
        for name in ("created_at", "started_at", "last_heartbeat_at"):
            if value := getattr(call, name):
                setattr(call, name, value - delta)
        if call.brief_id:
            brief = await session.get(CallBrief, call.brief_id)
            if brief.next_attempt_at:
                brief.next_attempt_at -= delta
        if call.attempt_id:
            attempt = await session.get(BriefAttempt, call.attempt_id)
            for name in ("lease_until", "sip_requested_at"):
                if value := getattr(attempt, name):
                    setattr(attempt, name, value - delta)


class Rooms:
    """What LiveKit says about every room."""

    def __init__(self, exists: bool | None) -> None:
        self.exists = exists
        self.deleted: list[str] = []

    async def room_exists(self, room_name: str) -> bool | None:
        return self.exists

    async def hangup(self, room_name: str) -> bool:
        self.deleted.append(room_name)
        return True

    def deletions_for(self, call_id: str) -> int:
        """The reconciler also deletes the rooms of other tests' cancelled calls."""
        return self.deleted.count(f"call-{call_id[:12]}")


# --------------------------------------------------------------------------- #
#  Outcome mapping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "codes,status",
    [
        ((200,), "answered"),
        ((486, 600), "busy"),
        ((408, 480, 487), "no_answer"),
        ((603, 607, 608), "declined"),
        ((403, 404, 484, 500, 503, 606), "failed"),
    ],
)
def test_sip_codes(codes, status):
    assert {call_status_for(code) for code in codes} == {status}


def test_disconnect_reasons():
    """``USER_REJECTED`` covers busy as well, so it takes the status that never redials."""
    reasons = ("USER_REJECTED", "USER_UNAVAILABLE", "SIP_TRUNK_FAILURE", "timeout", "ROOM_DELETED", "", None)
    assert [call_status_for_disconnect(r) for r in reasons] == [
        "declined", "no_answer", "failed", "no_answer", "no_answer", "no_answer", "no_answer",
    ]


@pytest.mark.parametrize(
    "outcome,status,code,retried",
    [
        (Outcome.BUSY, "busy", 486, True),
        (Outcome.NO_ANSWER, "no_answer", 480, True),
        (Outcome.PROVIDER_ERROR, "failed", 503, True),
        (Outcome.REJECTED, "declined", 603, False),
    ],
)
async def test_the_sip_outcome_decides_who_a_campaign_calls_again(outcome, status, code, retried):
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    with fake_telephony(default=outcome) as fake:
        await dial(call_id)
    assert fake.sip_requests == [phone] and not fake.rooms

    call, attempt, brief = await rows(call_id)
    assert (call.status, call.sip_status_code, call.final_source) == (status, code, "reconciled")
    assert call.answered_at is None and call.ended_at is not None and call.duration_s == 0
    assert (attempt.state, attempt.call_status, attempt.sip_status_code) == ("ended", status, code)
    assert (brief.status, brief.failure_reason) == ("failed", status.upper())
    refused = code == 503  # at once: no channel was free and nothing rang
    assert await ledger(call_id) == {"calls": 0 if refused else 1, "seconds": 0, "usd": 0}

    campaign, contact = await campaign_rows(campaign_id)
    assert contact.status == ("queued" if retried else status)
    assert (contact.attempts, campaign.completed_contacts) == (1, 0 if retried else 1)


async def test_an_answered_call_is_never_called_again():
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    with fake_telephony():
        await dial(call_id)
    call, attempt, brief = await rows(call_id)
    assert (call.status, attempt.state, brief.status) == ("in_progress", "answered", "in_progress")
    await finalise(call_id, status="failed", error="the model went away")
    assert (await campaign_rows(campaign_id))[1].status == "failed"


# --------------------------------------------------------------------------- #
#  Crash points
# --------------------------------------------------------------------------- #

#: Where the dialer dies -> (phone rang, attempt and reason once reconciled).
CRASHES = {
    "before:consume_permit": (False, "abandoned", "dialer_lost"),
    "after:consume_permit": (False, "abandoned", "dialer_lost"),
    "before:record_dispatch": (False, "abandoned", "dialer_lost"),
    "after:record_dispatch": (False, "abandoned", "dialer_lost"),
    "before:still_wanted": (False, "abandoned", "dialer_lost"),
    "after:still_wanted": (False, "abandoned", "dialer_lost"),
    "before:mark_sip_requested": (False, "abandoned", "dialer_lost"),
    "after:mark_sip_requested": (False, "unknown", "unknown_outcome"),
    "before:record_sip_outcome": (True, "unknown", "unknown_outcome"),
    "after:record_sip_outcome": (True, "ended", "no_answer"),
}


def test_every_crash_point_is_covered():
    assert set(CRASHES) == set(CRASH_POINTS)


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_a_dialer_crash_never_rings_twice_and_always_ends_the_call(point, monkeypatch):
    rang, state, reason = CRASHES[point]
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)

    with fake_telephony(default=Outcome.NO_ANSWER) as fake:
        with monkeypatch.context() as patched:
            patched.setattr(
                dialer, "DatabaseJournal", lambda **kw: CrashingJournal(DatabaseJournal(**kw), point)
            )
            with pytest.raises(SimulatedCrash):
                await dial(call_id)
        assert len(fake.sip_requests) == rang

        # Another dialer looks at it.
        await dial(call_id, owner="second")
        assert len(fake.sip_requests) == rang

        rooms = Rooms(exists=False)
        if state != "ended":
            await reconcile_once(rooms=rooms)
            assert (await rows(call_id))[0].ended_at is None, "too early to give up"
        await age(call_id, 700)
        await reconcile_once(rooms=rooms)
        await dial(call_id, owner="third")
        assert len(fake.sip_requests) == rang

    call, attempt, brief = await rows(call_id)
    assert (attempt.state, call.ended_reason, brief.status) == (state, reason, "failed")
    assert call.status == ("no_answer" if reason == "no_answer" else "failed")
    assert attempt.attempt_no == brief.attempts_made == 1
    # Unknown counts as an attempt; nothing dialled costs nothing.
    assert (await ledger(call_id)).get("calls", 0) == (state != "abandoned")
    if state != "ended":
        assert rooms.deletions_for(call_id) == 1

    # Only a person who was certainly not reached is called again.
    _, contact = await campaign_rows(campaign_id)
    assert contact.status == ("failed" if state == "unknown" else "queued")


async def test_the_database_journal_is_an_attempt_journal():
    journal = DatabaseJournal(workspace_id=WS, call_id="c", attempt_id="a", owner="o")
    assert isinstance(journal, AttemptJournal)


async def test_a_permit_is_consumed_once_even_in_a_race(monkeypatch):
    """Two dialers with the same permit, and the same attempt, at the same moment."""
    seen = {}

    async def capture(permit, plan, journal, *, clock):
        seen.update(permit=permit, journal=journal)

    monkeypatch.setattr(dialer, "place_call", capture)
    await dial(await launch())
    results = await asyncio.gather(*(seen["journal"].consume_permit(seen["permit"]) for _ in range(5)))
    assert sorted(results) == [False] * 4 + [True]


async def test_two_dialers_claim_a_call_once():
    call_id = await launch()
    with fake_telephony() as fake:
        await asyncio.gather(*(dial(call_id, owner=f"d{n}") for n in range(4)))
    assert len(fake.sip_requests) == 1


@pytest.mark.parametrize("step", ["consume_permit", "record_dispatch", "still_wanted", "mark_sip_requested"])
@pytest.mark.parametrize("by", ["hangup", "worker", "reconciler"])
async def test_a_call_that_is_over_is_not_dialled(step, by, monkeypatch):
    """Cancelled, failed by the worker, or given up on, just before any step."""
    call_id = await launch()

    class Interrupted(DatabaseJournal):
        pass

    real = getattr(DatabaseJournal, step)

    async def interrupt(self, *args):
        if by == "hangup":
            with with_scope(WS):
                async with session_scope() as session:
                    await call_service.hang_up(session, call_id)
        elif by == "worker":
            await finalise(call_id, status="failed", error="no credentials")
        else:
            await age(call_id, 100)
            await reconcile_once(rooms=Rooms(exists=None))
        return await real(self, *args)

    setattr(Interrupted, step, interrupt)
    monkeypatch.setattr(dialer, "DatabaseJournal", Interrupted)
    with fake_telephony() as fake:
        await dial(call_id)
        assert fake.sip_requests == [] and not fake.rooms
    call, attempt, brief = await rows(call_id)
    assert attempt.state == AttemptState.ABANDONED
    expected = {
        "hangup": ("canceled", "cancelled"), "worker": ("failed", "failed"), "reconciler": ("failed", "failed"),
    }
    assert (call.status, brief.status) == expected[by]
    assert call.final_source != FinalSource.NONE and call.ended_at is not None
    if by == "worker":
        assert call.error == "no credentials"
    assert not any((await ledger(call_id)).values())  # the gate's booking is undone


async def test_the_phone_stops_ringing_when_the_call_is_cancelled(monkeypatch):
    call_id = await launch()

    class CancelledWhileRinging(DatabaseJournal):
        async def mark_sip_requested(self):
            await super().mark_sip_requested()
            with with_scope(WS):
                async with session_scope() as session:
                    await call_service.hang_up(session, call_id)

    monkeypatch.setattr(dialer, "DatabaseJournal", CancelledWhileRinging)
    with fake_telephony(default=Outcome.ANSWERED) as fake:
        await dial(call_id)
        assert len(fake.sip_requests) == 1 and not fake.rooms
    call, attempt, _ = await rows(call_id)
    assert (call.status, call.answered_at, attempt.state) == ("canceled", None, "ended")


async def test_queued_calls_are_not_dialled_hours_later():
    call_id = await launch()
    await age(call_id, 3700)
    with fake_telephony() as fake:
        await dial(call_id)
    assert fake.sip_requests == []
    assert (await rows(call_id))[0].ended_reason == "expired"


async def test_do_not_call_set_while_queued_stops_the_dial():
    call_id = await launch()
    contact_id = (await rows(call_id))[0].contact_id
    async with system_session() as session:
        (await session.get(Contact, contact_id)).do_not_call = True
    with fake_telephony() as fake:
        await dial(call_id)
    assert fake.sip_requests == []
    assert (await rows(call_id))[0].ended_reason == "blocked"


async def test_a_refused_dial_is_recorded_and_not_retried(monkeypatch):
    from control_plane.compliance.gate import Decision, ReasonCode

    async def refuse(_session, _request):
        return Decision("block", (ReasonCode.ON_DNC,))

    monkeypatch.setattr(dialer, "can_dial", refuse)
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    with fake_telephony() as fake:
        await dial(call_id)
    call, attempt, _ = await rows(call_id)
    assert fake.sip_requests == [] and attempt.state == "abandoned"
    assert (call.status, call.error) == ("failed", "blocked by the compliance gate: ON_DNC")
    assert (await campaign_rows(campaign_id))[1].status == "failed"


async def test_the_stored_plan_holds_no_call_token():
    call_id = await launch()
    with fake_telephony() as fake:
        await dial(call_id)
        (room,) = fake.rooms.values()
        token = room.plan.call_token
    call, _, _ = await rows(call_id)
    assert token and "call_token" not in call.call_metadata["plan"]


# --------------------------------------------------------------------------- #
#  Finalise
# --------------------------------------------------------------------------- #


def report(**values) -> dict:
    return {
        "status": "completed",
        "transcript": TRANSCRIPT,
        "metrics": {"duration_s": 42.5, "turns": 2, "cost": {"total": 0.0314}},
        "answered_at": now() - timedelta(seconds=50),
        **values,
    }


async def answered_call(**kwargs) -> str:
    call_id = await launch(**kwargs)
    with fake_telephony():
        await dial(call_id)
    return call_id


async def analysis_jobs(call_id: str) -> int:
    async with system_session() as session:
        return (
            await session.execute(
                select(func.count()).select_from(Job).where(Job.idempotency_key.like(f"%:analyze:{call_id}:%"))
            )
        ).scalar_one()


async def test_a_replayed_report_changes_nothing():
    campaign_id, phone = await make_campaign()
    call_id = await answered_call(phone_number=phone, campaign_id=campaign_id)
    await finalise(call_id, **report())
    before, _, brief = await rows(call_id)
    await finalise(call_id, **report(status="failed", metrics={"duration_s": 1, "cost": {"total": 9}}))
    await finalise(call_id, source=FinalSource.RECONCILED, status="failed", ended_reason="worker_lost")

    call, _, _ = await rows(call_id)
    assert (call.status, call.duration_s, call.finalised_at) == ("completed", 42.5, before.finalised_at)
    assert brief.status == "done"
    assert await ledger(call_id) == {"calls": 1, "seconds": Decimal("42.5"), "usd": Decimal("0.0314")}
    campaign, contact = await campaign_rows(campaign_id)
    assert (contact.attempts, campaign.completed_contacts) == (1, 1)
    async with system_session() as session:
        assert (await session.get(Contact, call.contact_id)).call_count == 1
    assert (call.analysis_rev, await analysis_jobs(call_id)) == (1, 1)


async def test_simultaneous_reports_count_once():
    call_id = await answered_call()
    await asyncio.gather(*(finalise(call_id, **report()) for _ in range(5)))
    call, _, _ = await rows(call_id)
    async with system_session() as session:
        assert (await session.get(Contact, call.contact_id)).call_count == 1
    assert await analysis_jobs(call_id) == 1


async def test_a_late_report_upgrades_a_reconciled_call_without_counting_twice():
    campaign_id, phone = await make_campaign()
    call_id = await answered_call(phone_number=phone, campaign_id=campaign_id)
    await age(call_id, 700)
    await reconcile_once(rooms=Rooms(exists=False))
    call, _, _ = await rows(call_id)
    assert (call.final_source, call.status, call.ended_reason) == ("reconciled", "failed", "worker_lost")
    assert call.analysis_status == "skipped"

    await finalise(call_id, **report())
    call, attempt, _ = await rows(call_id)
    assert (call.final_source, call.status, call.ended_reason, call.error) == (
        "reported", "completed", None, None,
    )
    assert call.transcript == TRANSCRIPT and attempt.state == "ended"
    assert (call.analysis_rev, call.analysis_status) == (1, "pending")
    # Nobody knows how long the line stayed open, so what was kept for it stands.
    assert await ledger(call_id) == {"calls": 1, "seconds": 300, "usd": Decimal("0.15")}
    campaign, contact = await campaign_rows(campaign_id)
    assert (contact.attempts, contact.status, campaign.completed_contacts) == (1, "completed", 1)
    async with system_session() as session:
        assert (await session.get(Contact, call.contact_id)).call_count == 1


async def test_a_late_answer_takes_the_contact_out_of_the_retry_queue():
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    with fake_telephony(default=Outcome.NO_ANSWER):
        await dial(call_id)
    assert (await campaign_rows(campaign_id))[1].status == "queued"
    # They picked up in the instant the ring timed out, and the worker talked to them.
    await finalise(call_id, **report())
    campaign, contact = await campaign_rows(campaign_id)
    assert (contact.status, contact.next_attempt_at, campaign.completed_contacts) == ("completed", None, 1)
    assert (await rows(call_id))[0].status == "completed"


async def test_the_sip_code_corrects_what_the_worker_could_only_guess():
    """USER_REJECTED may be a busy line; and a "no answer" may have been a refusal."""
    for guess, code, status in (("declined", 486, "busy"), ("no_answer", 603, "declined")):
        campaign_id, phone = await make_campaign()
        call_id = await launch(phone_number=phone, campaign_id=campaign_id)
        with fake_telephony(default=Outcome.NO_ANSWER) as fake:
            real = DatabaseJournal.record_sip_outcome

            async def worker_first(self, **outcome):
                await finalise(call_id, status=guess, ended_reason=guess)
                await real(self, **{**outcome, "call_status": status, "sip_status_code": code})

            with pytest.MonkeyPatch.context() as patched:
                patched.setattr(DatabaseJournal, "record_sip_outcome", worker_first)
                await dial(call_id)
            assert len(fake.sip_requests) == 1
        call, attempt, _ = await rows(call_id)
        assert (call.status, call.sip_status_code, call.final_source) == (status, code, "reported")
        assert (attempt.call_status, attempt.sip_status_code) == (status, code)
        campaign, contact = await campaign_rows(campaign_id)
        retried = status == "busy"
        assert contact.status == ("queued" if retried else status)
        assert (contact.attempts, campaign.completed_contacts) == (1, 0 if retried else 1)


async def test_the_workers_guess_does_not_replace_the_sip_code():
    call_id = await launch()
    with fake_telephony(default=Outcome.REJECTED):
        await dial(call_id)
    # Also what an older worker sends: "failed", with the greeting it spoke into the ringing.
    await finalise(call_id, status="failed", transcript=TRANSCRIPT[:1])
    call, _, _ = await rows(call_id)
    assert (call.status, call.sip_status_code, call.final_source) == ("declined", 603, "reported")
    assert (await ledger(call_id))["seconds"] == 0


async def test_an_operators_hangup_keeps_its_status_and_the_transcript():
    call_id = await answered_call()
    with with_scope(WS):
        async with session_scope() as session:
            await call_service.hang_up(session, call_id)
        async with session_scope() as session:
            with pytest.raises(ValueError, match="ended"):
                await finalise(call_id, **report())
                await call_service.hang_up(session, call_id)
    call, _, brief = await rows(call_id)
    assert (call.status, call.ended_reason, brief.status) == ("canceled", "operator_hangup", "cancelled")
    assert call.transcript == TRANSCRIPT and call.final_source == "reported"


async def test_one_bad_value_does_not_lose_the_report(client):
    """Postgres stores neither NaN nor NUL; another worker may know other statuses."""
    call_id = await answered_call()
    headers = {**await with_token(call_id), "Content-Type": "application/json"}
    body = (
        '{"status": "exploded", "error": "a\\u0000b", "transcript": [{"speaker": "user", "text": "Hi\\u0000"}],'
        ' "metrics": {"duration_s": NaN, "turns": "x", "cost": {"total": -1}}, "events": "not a list"}'
    )
    answer = await client.post(f"{INTERNAL}/calls/{call_id}/ended", content=body, headers=headers)
    assert answer.json() == {"status": "recorded"}
    call, _, _ = await rows(call_id)
    assert (call.status, call.error, call.turns, call.cost_total) == ("failed", "ab", 0, 0.0)
    assert call.transcript == [{"speaker": "user", "text": "Hi"}]


async def test_a_spooled_report_keeps_the_time_the_call_ended():
    call_id = await answered_call()
    await age(call_id, 3 * 3600)
    async with system_session() as session:
        await session.execute(
            update(Call).where(Call.id == call_id).values(answered_at=now() - timedelta(hours=3))
        )
    ended = now() - timedelta(hours=2)
    await finalise(call_id, **report(ended_at=ended, metrics=None))
    call, _, _ = await rows(call_id)
    assert call.ended_at == ended
    assert call.duration_s == pytest.approx(3600, abs=5)


@pytest.fixture
def livekit(monkeypatch):
    """Dial on the real backend with a scripted LiveKit client."""
    from types import SimpleNamespace

    from control_plane.services import telephony as module

    def use(client):
        settings = SimpleNamespace(fake_telephony=False, sip_trunk_id="ST_1", livekit_configured=True)
        monkeypatch.setitem(module._backends, "fake", module.LiveKitDialBackend())
        monkeypatch.setattr(module, "CANCEL_POLL_S", 0.05)
        monkeypatch.setattr(module.telephony, "settings", settings)
        monkeypatch.setattr(module.telephony, "dial_client", lambda: client)
        monkeypatch.setattr(module.telephony, "_client", lambda: client)
        return client

    return use


@pytest.mark.parametrize("echo", [None, 487])
@pytest.mark.parametrize("status,contact_status", [("declined", "declined"), ("failed", "queued")])
async def test_our_own_hangup_says_nothing_about_the_person(livekit, echo, status, contact_status):
    """The worker reports while LiveKit's SIP answer is still on its way.

    The dialer then cancels the request. The 487 that produces is ours.
    """
    from tests.test_dial_backend import FakeClient, sip_error

    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    client = livekit(FakeClient(ring_s=20, cancelled=sip_error(echo)))
    ringing = asyncio.create_task(dial(call_id))
    while not client.sip_requests:
        await asyncio.sleep(0.01)
    await finalise(call_id, status=status, ended_reason=status, error="why")
    await asyncio.wait_for(ringing, 30)
    call, _, _ = await rows(call_id)
    assert (call.status, call.ended_reason, call.error, call.sip_status_code) == (status, status, "why", None)
    assert (await campaign_rows(campaign_id))[1].status == contact_status


async def test_a_cancelled_request_does_not_hide_that_the_person_declined():
    """The same 487, recorded before the worker's report."""
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    with fake_telephony(default=Outcome.NO_ANSWER), pytest.MonkeyPatch.context() as patched:
        real = DatabaseJournal.record_sip_outcome

        async def cancelled(self, **outcome):
            await real(self, **{**outcome, "sip_status_code": 487})

        patched.setattr(DatabaseJournal, "record_sip_outcome", cancelled)
        await dial(call_id)
    await finalise(call_id, status="declined", ended_reason="declined")
    assert (await rows(call_id))[0].status == "declined"
    assert (await campaign_rows(campaign_id))[1].status == "declined"


async def test_a_late_report_does_not_reopen_a_completed_campaign(client):
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    unknown = {"source": FinalSource.RECONCILED, "status": "failed", "ended_reason": "unknown_outcome"}
    await finalise(call_id, **unknown)
    started = await client.post(f"{API}/campaigns/{campaign_id}/start")
    assert started.json()["status"] == "completed"
    await finalise(call_id, status="no_answer", ended_reason="no_answer")
    campaign, contact = await campaign_rows(campaign_id)
    assert (campaign.status, campaign.completed_contacts) == ("completed", 1)
    assert (contact.status, contact.next_attempt_at) == ("no_answer", None)


async def test_an_answer_recorded_last_stops_the_retry():
    """The worker gave up, then LiveKit says the phone had been answered."""
    campaign_id, phone = await make_campaign()
    call_id = await launch(phone_number=phone, campaign_id=campaign_id)
    real = DatabaseJournal.record_sip_outcome

    async def worker_first(self, **outcome):
        await finalise(call_id, status="no_answer", ended_reason="no_answer")
        assert (await campaign_rows(campaign_id))[1].status == "queued"
        await real(self, **outcome)

    with fake_telephony(), pytest.MonkeyPatch.context() as patched:
        patched.setattr(DatabaseJournal, "record_sip_outcome", worker_first)
        await dial(call_id)
    call, _, _ = await rows(call_id)
    assert call.answered_at is not None
    campaign, contact = await campaign_rows(campaign_id)
    assert (contact.status, contact.next_attempt_at, campaign.completed_contacts) == ("no_answer", None, 1)


# --------------------------------------------------------------------------- #
#  Reconciler
# --------------------------------------------------------------------------- #


async def live_call(**values) -> str:
    async with system_session() as session:
        call = Call(
            **{
                "workspace_id": WS, "direction": "inbound", "status": "in_progress",
                "started_at": now(), "room_name": "inbound-x", **values,
            }
        )
        session.add(call)
    return call.id


@pytest.mark.parametrize("took_s,worker,refused", [
    (1, None, True), (1, "fails first", True), (25, None, False), (-2, None, False),
    (1, "saw it ring first", False), (1, "saw it ring later", False),
])
async def test_whether_the_carrier_refused_a_dial_is_decided_once(client, took_s, worker, refused):
    """By our clock, never the worker's, and any sign of ringing decides against it."""
    call_id = await launch()
    with fake_telephony():
        await dial(call_id)
    async with system_session() as session:
        call = await session.get(Call, call_id)
        call.status, call.answered_at, call.sip_status_code = "dialing", None, None
        attempt = await session.get(BriefAttempt, call.attempt_id)
        attempt.state, attempt.answered_at, attempt.sip_status_code = "sip_requested", None, None
        attempt.sip_requested_at = now()
        (await session.get(CallBrief, call.brief_id)).status = "dialing"
        asked = attempt.sip_requested_at
        of = {"workspace_id": call.workspace_id, "attempt_id": attempt.id, "owner": attempt.lease_owner or "me"}

    async def report():
        body = {"reason": "SIP_TRUNK_FAILURE", "ended_at": asked.timestamp() + 1, "rang": "ring" in worker}
        answer = await client.post(
            f"{INTERNAL}/calls/{call_id}/not-answered", json=body, headers=await with_token(call_id)
        )
        assert answer.status_code == 200

    if worker and "first" in worker:
        await report()
    journal = DatabaseJournal(call_id=call_id, clock=FakeClock(asked + timedelta(seconds=took_s)), **of)
    await journal.record_sip_outcome(answered=False, sip_call_id=None, call_status="failed", sip_status_code=503)
    if worker and "later" in worker:
        assert (await rows(call_id))[1].refused_at is not None
        await report()
    _, attempt, _ = await rows(call_id)
    assert (attempt.refused_at is not None) is refused


async def test_a_lost_worker_is_noticed_by_its_heartbeat():
    call_id = await live_call(last_heartbeat_at=now() - timedelta(seconds=60))
    await reconcile_once(rooms=Rooms(exists=False))
    assert (await rows(call_id))[0].final_source == "none"
    await age(call_id, 40)
    for exists in (True, None):  # somebody may still be talking; or LiveKit is away
        await reconcile_once(rooms=Rooms(exists=exists))
        assert (await rows(call_id))[0].final_source == "none"
    await reconcile_once(rooms=Rooms(exists=False))
    call, _, _ = await rows(call_id)
    assert (call.status, call.ended_reason) == ("failed", "worker_lost")


async def test_a_worker_that_still_beats_keeps_its_room(monkeypatch):
    """Its ``started`` was lost, the dialer died, and LiveKit cannot be asked."""
    call_id = await launch()
    with fake_telephony(), monkeypatch.context() as patched:
        point = "before:record_sip_outcome"
        patched.setattr(dialer, "DatabaseJournal", lambda **kw: CrashingJournal(DatabaseJournal(**kw), point))
        with pytest.raises(SimulatedCrash):
            await dial(call_id)
    await age(call_id, 605)
    async with system_session() as session:
        (await session.get(Call, call_id)).last_heartbeat_at = now()
    for exists in (None, False):
        rooms = Rooms(exists=exists)
        await reconcile_once(rooms=rooms)
        assert (await rows(call_id))[0].final_source == "none"
        assert rooms.deletions_for(call_id) == 0
    await age(call_id, 100)
    await reconcile_once(rooms=Rooms(exists=None))
    assert (await rows(call_id))[0].ended_reason == "unknown_outcome"


async def test_calls_stuck_by_an_old_outage_are_settled_in_the_end():
    """Rows from before this version: no attempt, no heartbeat, and no LiveKit to ask."""
    stuck = await live_call(direction="outbound", status="dialing", started_at=now() - timedelta(hours=5))
    web = await live_call(direction="web", status="in_progress", started_at=now() - timedelta(hours=5))
    fresh = await live_call()
    await reconcile_once(rooms=Rooms(exists=None))
    assert (await rows(stuck))[0].ended_reason == "unknown_outcome"
    assert (await rows(web))[0].ended_reason == "worker_lost"
    assert (await rows(fresh))[0].final_source == "none"


async def test_a_report_during_reconciliation_wins():
    call_id = await live_call(last_heartbeat_at=now() - timedelta(seconds=100))

    class Reporting(Rooms):
        async def room_exists(self, room_name):
            await finalise(call_id, **report())
            return False

    await reconcile_once(rooms=Reporting(exists=False))
    assert (await rows(call_id))[0].status == "completed"


# --------------------------------------------------------------------------- #
#  Endpoints
# --------------------------------------------------------------------------- #


async def with_token(call_id: str) -> dict[str, str]:
    token, token_hash = mint_call_token()
    async with system_session() as session:
        (await session.get(Call, call_id)).call_token_hash = token_hash
    return {"X-Service-Token": os.environ["SERVICE_TOKEN"], "X-Call-Token": token}


async def test_worker_reports_over_http(client):
    call_id = await launch()
    with fake_telephony(default=Outcome.NO_ANSWER):
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(
                dialer, "DatabaseJournal",
                lambda **kw: CrashingJournal(DatabaseJournal(**kw), "before:record_sip_outcome"),
            )
            with pytest.raises(SimulatedCrash):
                await dial(call_id)
    headers = await with_token(call_id)
    url = f"{INTERNAL}/calls/{call_id}"

    # The dialer died while it rang; the worker saw them pick up.
    at = now().timestamp() - 3
    assert (await client.post(f"{url}/started", json={"answered_at": at}, headers=headers)).status_code == 200
    call, attempt, _ = await rows(call_id)
    assert (call.status, attempt.state) == ("in_progress", "answered")
    assert call.answered_at.timestamp() == pytest.approx(at, abs=0.01) and call.last_heartbeat_at

    assert (await client.post(f"{url}/heartbeat", json={}, headers=headers)).status_code == 200
    body = {"status": "completed", "transcript": TRANSCRIPT, "answered_at": at, "ended_at": at + 2}
    answers = [(await client.post(f"{url}/ended", json=body, headers=headers)).json() for _ in range(2)]
    assert answers == [{"status": "recorded"}, {"status": "duplicate"}]


async def test_not_answered_over_http(client):
    call_id = await launch()
    headers = await with_token(call_id)
    url = f"{INTERNAL}/calls/{call_id}/not-answered"
    assert (await client.post(url, json={"reason": "USER_REJECTED"}, headers=headers)).status_code == 200
    assert (await rows(call_id))[0].status == "declined"


async def test_a_report_that_could_not_be_stored_is_not_acknowledged(client, monkeypatch):
    call_id = await live_call()
    headers = await with_token(call_id)

    async def broken(*_args, **_kwargs):
        raise ConnectionError("the database went away")

    with monkeypatch.context() as patched:
        patched.setattr(lifecycle, "finalise", broken)
        with pytest.raises(ConnectionError):  # a 500 to the worker
            await client.post(f"{INTERNAL}/calls/{call_id}/ended", json=report_json(), headers=headers)
    again = await client.post(f"{INTERNAL}/calls/{call_id}/ended", json=report_json(), headers=headers)
    assert again.json() == {"status": "recorded"}


def report_json() -> dict:
    return {"status": "completed", "transcript": TRANSCRIPT, "events": "not a list", "answered_at": "soon"}


@pytest.mark.parametrize("path", ["started", "not-answered", "heartbeat", "ended"])
async def test_reports_need_the_calls_own_token(client, path):
    mine, other = await live_call(), await live_call()
    headers = await with_token(other)
    assert (
        await client.post(f"{INTERNAL}/calls/{mine}/{path}", json={}, headers=headers)
    ).status_code == 401


async def test_a_campaign_started_twice_calls_each_contact_once(client):
    campaign_id, _ = await make_campaign()
    answers = await asyncio.gather(*(client.post(f"{API}/campaigns/{campaign_id}/start") for _ in range(3)))
    assert sum(a.json()["dispatched"] for a in answers) == 1, [a.text for a in answers]
    await client.post(f"{API}/campaigns/{campaign_id}/pause")
    assert (await client.post(f"{API}/campaigns/{campaign_id}/start")).status_code == 400


async def test_bulk_retry_calls_nobody_twice(client):
    agent_id = await make_agent()
    outcomes = (Outcome.NO_ANSWER, Outcome.REJECTED)
    ids = []
    for outcome in outcomes:
        call_id = await launch(agent_id=agent_id)
        with fake_telephony(default=outcome):
            await dial(call_id)
        ids.append(call_id)
    url = f"{API}/calls/retry-failed?agent_id={agent_id}"
    first = (await client.post(url)).json()
    assert [r["original_call_id"] for r in first["results"]] == ids[:1]  # not the one who declined
    second = (await client.post(url)).json()
    assert (first["retried"], second["retried"]) == (1, 0)


async def test_two_calls_to_a_new_number_share_one_contact():
    """Losing the insert race must not roll back the rest of the transaction."""
    agent_id, phone = await make_agent(), f"+{next(_numbers)}"
    ids = await asyncio.gather(*(launch(agent_id=agent_id, phone_number=phone) for _ in range(4)))
    contacts = {(await rows(call_id))[0].contact_id for call_id in ids}
    assert len(contacts) == 1 and len(set(ids)) == 4


async def test_a_lost_lease_stops_the_old_dialer():
    call_id = await launch()
    clock = FakeClock(now())
    seen = {}

    async def capture(permit, plan, journal, *, clock):
        seen.update(permit=permit, journal=journal)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(dialer, "place_call", capture)
        await dial(call_id, clock=clock)
    clock.advance(91)
    assert not await seen["journal"].consume_permit(seen["permit"])
    with pytest.raises(DialAborted):
        await seen["journal"].mark_sip_requested()
    assert (await rows(call_id))[0].status == CallStatus.DIALING  # the reconciler's to settle


# --------------------------------------------------------------------------- #
#  The loops
# --------------------------------------------------------------------------- #


async def test_the_background_loops_dial_queued_calls_and_stop():
    from control_plane.scheduler.loop import run_background

    call_id = await launch()
    await park_other_dials(call_id)
    stop = asyncio.Event()
    with fake_telephony(default=Outcome.BUSY):
        running = asyncio.create_task(run_background(stop))
        for _ in range(600):
            if (await rows(call_id))[0].ended_at:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(running, 30)
    assert (await rows(call_id))[0].status == "busy"


async def test_the_background_loops_send_notices_while_every_other_job_is_stuck(monkeypatch):
    from control_plane.jobs import queue
    from control_plane.notify import NOTIFY_JOB
    from control_plane.scheduler import loop

    sent, stuck, release, stop = asyncio.Event(), asyncio.Semaphore(0), asyncio.Event(), asyncio.Event()
    mark = uuid4().hex

    async def hang(job):
        stuck.release()
        await release.wait()

    async def send(job):
        if job.payload.get("mark") == mark:
            sent.set()

    monkeypatch.setattr(loop, "JOB_HANDLERS", {mark: hang})
    monkeypatch.setattr(loop, "run_notify_job", send)

    async def add(kind, n):
        with with_scope(WS):
            async with session_scope() as session:
                await queue.enqueue(session, kind, {"mark": mark}, key=f"{mark}:{n}", run_at=now(), priority=1)

    for n in range(loop.JOB_SLOTS):
        await add(mark, n)
    running = asyncio.create_task(loop.run_background(stop))
    try:
        for _ in range(loop.JOB_SLOTS - 1):  # one workspace never gets the last slot
            await asyncio.wait_for(stuck.acquire(), 30)
        await add(NOTIFY_JOB, "notice")
        await asyncio.wait_for(sent.wait(), 30)
    finally:
        release.set()
        stop.set()
        await asyncio.wait_for(running, 30)


async def test_a_call_that_was_dialled_is_not_due_again():
    call_id = await launch()
    await park_other_dials(call_id)
    with fake_telephony() as fake:
        await dialer.Dialer().drain()
        await dialer.Dialer().drain()
        assert len(fake.sip_requests) == 1
