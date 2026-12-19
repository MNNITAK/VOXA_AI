"""The call that speaks a phone's verification code (ARCHITECTURE §11.1 P1).

The real gate, dialer, journal, worker and routes; only LiveKit and the voice are fake.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from control_plane.db.models import (
    BriefAttempt, Call, ComplianceAudit, ConsentRecord, Contact, Event, PlatformDnc, SystemFlag, UserPhone, UserProfile,
)
from control_plane.scheduler import dialer
from control_plane.scheduler.dialer import Dialer, finish_dials, fire_verification
from control_plane.scheduler.journal import DatabaseJournal
from control_plane.scheduler.reconciler import reconcile_once
from control_plane.sim import CRASH_POINTS, CrashingJournal, Dial, Outcome, SimulatedCrash, fake_telephony
from control_plane.verification import script
from control_plane.verification import service as verification
from core.briefs.script import CannotOpen, seal, unseal
from core.config.settings import get_settings
from core.utils.clock import FakeClock
from tests.calls import park_other_dials
from tests.compliance_world import NOW, clean_slate, make_world, number, roomy
from tests.connector_kit import API, INTERNAL, SERVICE, Person, http_client, signed_in
from tests.db import system_session
from tests.gate import SHARED_DID, dnd_list_exists
from tests.test_scheduler import NoRooms
from tests.verification_kit import Handset, Mouth, Source

P = f"{API}/personal"


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    await dnd_list_exists()
    roomy(monkeypatch)
    monkeypatch.setattr(get_settings(), "calling_window", "00:00-23:59:59.999999")


@pytest.fixture
async def world():
    world = await make_world(trust="sandbox", did=False)
    async with system_session() as session:
        session.add(
            UserProfile(user_id=world.user_id, workspace_id=world.workspace_id, personal_agent_id=world.agent_id)
        )
        await session.execute(text("DELETE FROM user_phones WHERE e164 = :own").bindparams(own=world.own_phone))
    return world


@pytest.fixture
async def client(world):
    with signed_in(Person(world.user_id, world.workspace_id)):
        async with http_client() as http:
            yield http


async def add(client, phone: str | None = None) -> str:
    made = await client.post(f"{P}/phones", json={"phone": phone or number()})
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def status_of(client, phone_id: str) -> str:
    return next(p["status"] for p in (await client.get(f"{P}/phones")).json() if p["id"] == phone_id)


async def confirm(client, phone_id: str, code: str) -> int:
    return (await client.post(f"{P}/phones/{phone_id}/confirm", json={"code": code})).status_code


async def rows(model, *where):
    async with system_session() as session:
        return list((await session.execute(select(model).where(*where))).scalars())


async def asked(client, fake, handset, phone_id: str):
    """Ask for a call and let it run to its end."""
    answer = await client.post(f"{P}/phones/{phone_id}/verify")
    await finish_dials()
    await handset.finished(fake)
    return answer


async def everything_stored() -> str:
    """Every row of every table, as text."""
    async with system_session() as session:
        tables = await session.execute(
            text("SELECT quote_ident(tablename) FROM pg_tables WHERE schemaname = 'public'")
        )
        found = []
        for table in tables.scalars().all():
            found += (await session.execute(text(f"SELECT t::text FROM {table} t"))).scalars().all()
    return "\n".join(found)


async def test_the_code_is_heard_twice_typed_in_and_kept_nowhere(client, world, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    handset = Handset(monkeypatch, tmp_path)
    phone = number()
    phone_id = await add(client, phone)
    with fake_telephony(worker=handset) as fake:
        answer = await asked(client, fake, handset, phone_id)
        assert answer.status_code == 202, answer.text
        assert fake.sip_requests == [phone]
    notice, warning, *_ = handset.mouth.said
    assert "automated A I call" in notice and "ignore this call" in warning and "press nine" in warning
    (code, again) = handset.mouth.codes
    assert code == again and re.fullmatch(r"\d{6}", code)
    assert handset.hung_up == [answer.json()["call_id"]]

    stored, logged = await everything_stored(), caplog.text
    for heard in (stored, logged, answer.text, str(handset.plans), "".join(p.name for p in tmp_path.iterdir())):
        assert not re.search(rf"(?<![0-9a-f.]){code}(?![0-9a-f])", heard)
        assert handset.mouth.said[2] not in heard
    assert not list(tmp_path.iterdir()), "the report was delivered"

    (call,) = await rows(Call, Call.id == answer.json()["call_id"])
    (attempt,) = await rows(BriefAttempt, BriefAttempt.call_id == call.id)
    (audit,) = await rows(ComplianceAudit, ComplianceAudit.call_id == call.id)
    assert (call.status, call.redacted, call.contact_id) == ("completed", True, None)
    assert call.transcript == [{"speaker": "agent", "text": "[verification call]"}]
    assert call.call_metadata["plan"]["script_ciphertext"] is None and call.call_metadata["plan"]["purpose"] == "verification"
    assert (attempt.kind, attempt.state, attempt.audit_id) == ("verification", "ended", audit.id)
    assert (audit.kind, audit.verdict) == ("verification", "allow")
    assert await rows(Contact, Contact.phone_number == phone) == []
    assert not [e for e in await rows(Event, Event.workspace_id == world.workspace_id) if e.type.startswith("call.")]
    (told,) = await rows(ConsentRecord, ConsentRecord.phone == phone)
    assert (told.kind, told.status) == ("ai_disclosure", "notified")

    assert await confirm(client, phone_id, f"{(int(code) + 1) % 10**6:06}") == 400
    assert await confirm(client, phone_id, code) == 200
    assert await status_of(client, phone_id) == "verified"
    assert (await client.post(f"{P}/phones/{phone_id}/verify")).status_code == 409


async def test_the_plan_is_for_the_shared_number_and_only_speaks(client, monkeypatch, tmp_path):
    handset = Handset(monkeypatch, tmp_path)
    with fake_telephony(worker=handset) as fake:
        await asked(client, fake, handset, await add(client))
    (plan,) = handset.plans
    assert (plan.mode, plan.caller_id_e164, plan.principal, plan.brief_id) == ("scripted_tts", SHARED_DID, "unknown", None)
    assert plan.tools == [] and plan.agent_config["tools"] == [] and plan.max_duration_s == 90


@pytest.mark.parametrize("language,locale", [("hi-IN", "hi-IN"), ("ta-IN", "ta-IN"), ("as-IN", "hi-IN"), ("fr-FR", "en-IN")])
async def test_it_is_spoken_in_the_users_language(client, monkeypatch, tmp_path, language, locale):
    handset = Handset(monkeypatch, tmp_path)
    assert (await client.put(f"{P}/profile", json={"language": language})).status_code == 200
    with fake_telephony(worker=handset) as fake:
        phone_id = await add(client)
        await asked(client, fake, handset, phone_id)
    assert handset.mouth.languages == {locale}
    assert await confirm(client, phone_id, handset.mouth.codes[0]) == 200


def test_every_voice_has_a_script():
    from core.providers.tts.sarvam import _TTS_CODES

    for language in _TTS_CODES:
        made = script.write("0123456789", language)
        assert made.language == language
        names = made.lines[2].split(":")[1].split(",")
        assert len({n.strip(" .।") for n in names}) == 10, language
        # The key they are told to press is the nine of the same language.
        assert names[9].strip(" .।")[:3] in made.lines[1], language
        assert not re.search(r"\d", "".join(made.lines))


def test_only_the_service_token_opens_a_script():
    sealed = seal(script.write("123456", "en-IN"), "right")
    assert "one" not in sealed and unseal(sealed, "right").lines[2] == "Your code is: one, two, three, four, five, six."
    for ciphertext, token in ((sealed, "wrong"), (sealed, None), (None, "right"), ("junk", "right")):
        with pytest.raises(CannotOpen) as refused:
            unseal(ciphertext, token)
        assert refused.value.__cause__ is None


async def test_the_worker_starts_no_engine_for_it(monkeypatch, tmp_path):
    """Through the real entrypoint, with the voice chain of the plan's agent."""
    from tests import fakes
    from tests.test_worker_entrypoint import Call as Job
    from worker import agent, scripted

    async def no_notice(*_): ...

    made = script.write("407182", "en-IN")
    job = Job(
        monkeypatch, "outbound", mode="scripted_tts", purpose="verification", max_duration_s=60,
        script_ciphertext=seal(made, get_settings().service_token),
    )
    monkeypatch.setattr(scripted.rtc, "AudioSource", Source)
    monkeypatch.setattr(scripted, "report_disclosure", no_notice)
    monkeypatch.setattr(scripted, "LINGER_S", 0)
    monkeypatch.setattr(scripted, "PAUSE_S", 0)
    monkeypatch.setattr(agent, "MonitorReporter", None)
    for engine in (fakes.FakeSTT, fakes.FakeLLM):
        monkeypatch.setattr(engine, "__init__", None)
    callee = job.room.join({"sip.callStatus": "ringing"}, audio=False)
    async with job.running() as task:
        job.room.set_status(callee, "active")
        await task
    assert job.sessions == [] and job.deleted == [job.room.name]
    assert all(line in fakes.FakeTTS.spoken for line in made.lines)
    assert job.result["status"] == "completed" and job.result["stop_calls"] is False
    assert "four" not in str(job.reports) and "transcript" not in job.result


# -- limits ------------------------------------------------------------------ #


async def test_two_calls_a_day_to_one_number_whoever_asks(client, world, monkeypatch, tmp_path):
    handset, phone = Handset(monkeypatch, tmp_path), number()
    phone_id = await add(client, phone)
    stranger = await make_world(trust="sandbox", did=False)
    with fake_telephony(worker=handset) as fake:
        assert (await asked(client, fake, handset, phone_id)).status_code == 202
        with signed_in(Person(stranger.user_id, stranger.workspace_id)):
            theirs = await add(client, phone)
            assert (await asked(client, fake, handset, theirs)).status_code == 202
            refused = await client.post(f"{P}/phones/{theirs}/verify")
        assert refused.status_code == 429
        with signed_in(Person(world.user_id, world.workspace_id)):
            assert (await client.post(f"{P}/phones/{phone_id}/verify")).status_code == 429
            assert fake.sip_requests == [phone] * 2
            # A refusal costs nothing: the code of the call that was made still works.
            assert await confirm(client, phone_id, handset.mouth.codes[0]) == 200


async def test_three_calls_a_day_for_one_account(client, monkeypatch, tmp_path):
    handset = Handset(monkeypatch, tmp_path)
    with fake_telephony(worker=handset) as fake:
        codes = [(await asked(client, fake, handset, await add(client))).status_code for _ in range(4)]
    assert codes == [202, 202, 202, 429]


@pytest.mark.parametrize("why,status", [("night", 409), ("paused", 503), ("opted_out", 409), ("no_number", 503), ("off", 503)])
async def test_a_refused_call_rings_nobody_and_says_why(client, monkeypatch, why, status):
    phone = number()
    phone_id = await add(client, phone)
    if why == "night":
        soon = datetime.now(UTC) + timedelta(hours=5, minutes=30) + timedelta(hours=2)
        monkeypatch.setattr(get_settings(), "calling_window", f"{soon:%H:%M}-{soon + timedelta(hours=1):%H:%M}")
    elif why == "no_number":
        monkeypatch.setattr(get_settings(), "shared_did", None)
    elif why == "off":
        monkeypatch.setattr(verification, "CALLS_READY", False)
    else:
        async with system_session() as session:
            session.add(
                SystemFlag(key="dialing_paused", value=True) if why == "paused"
                else PlatformDnc(phone=phone, source="opt_out_confirmed")
            )
    with fake_telephony() as fake:
        refused = await client.post(f"{P}/phones/{phone_id}/verify")
        await finish_dials()
        assert (refused.status_code, fake.sip_requests) == (status, []), refused.text
    assert await rows(Call, Call.phone_number == phone) == []
    (row,) = await rows(UserPhone, UserPhone.id == phone_id)
    assert row.code_hash is None


async def test_a_second_click_does_not_ring_again(client, monkeypatch):
    phone_id = await add(client)
    with fake_telephony() as fake:  # nobody hangs up
        assert (await client.post(f"{P}/phones/{phone_id}/verify")).status_code == 202
        await finish_dials()
        assert (await client.post(f"{P}/phones/{phone_id}/verify")).status_code == 409
        assert len(fake.sip_requests) == 1


# -- whoever answers --------------------------------------------------------- #


async def test_nine_stops_all_calls_and_ends_the_code(client, monkeypatch, tmp_path):
    handset, phone = Handset(monkeypatch, tmp_path, key="9"), number()
    phone_id = await add(client, phone)
    with fake_telephony(worker=handset) as fake:
        answer = await asked(client, fake, handset, phone_id)
        assert "will not call this number again" in handset.mouth.said[-1]
        assert await confirm(client, phone_id, handset.mouth.codes[0]) == 400
        assert (await client.post(f"{P}/phones/{phone_id}/verify")).status_code == 409
        assert fake.sip_requests == [phone]
    (blocked,) = await rows(PlatformDnc, PlatformDnc.phone == phone)
    assert (blocked.source, blocked.call_id, blocked.cleared_at) == ("opt_out_confirmed", answer.json()["call_id"], None)
    (proof,) = await rows(ConsentRecord, ConsentRecord.phone == phone, ConsentRecord.kind == "marketing")
    assert (proof.status, proof.method, proof.evidence["reply"]) == ("withdrawn", "keypad", "9")


async def test_another_key_or_hanging_up_changes_nothing(client, monkeypatch, tmp_path):
    for habit in ({"key": "5"}, {"leaves": True}):
        handset, phone = Handset(monkeypatch, tmp_path, **habit), number()
        phone_id = await add(client, phone)
        with fake_telephony(worker=handset) as fake:
            assert (await asked(client, fake, handset, phone_id)).status_code == 202
        assert await rows(PlatformDnc, PlatformDnc.phone == phone) == []
        assert await confirm(client, phone_id, handset.mouth.codes[0]) == 200


async def test_only_a_verification_call_can_be_stopped_by_a_key(client, world):
    from tests.connector_kit import new_call

    phone = number()
    call_id, headers = await new_call(Person(world.user_id, world.workspace_id), direction="inbound", phone_number=phone)
    now = datetime.now(UTC).timestamp()
    body = {"status": "completed", "stop_calls": True, "answered_at": now - 5, "ended_at": now}
    assert (await client.post(f"{INTERNAL}/calls/{call_id}/ended", headers=headers, json=body)).status_code == 200
    assert await rows(PlatformDnc, PlatformDnc.phone == phone) == []


async def test_what_a_worker_says_about_the_call_is_not_kept(client, world, monkeypatch):
    phone_id = await add(client)
    plans = []

    async def worker(room):
        plans.append(room.plan)

    with fake_telephony(worker=worker):
        call_id = (await client.post(f"{P}/phones/{phone_id}/verify")).json()["call_id"]
        await finish_dials()
    said = "Your code is four eight one."
    body = {
        "status": "completed", "transcript": [{"speaker": "agent", "text": said}], "events": [{"text": said}],
        "summary": said, "extracted": {"code": said}, "answered_at": datetime.now(UTC).timestamp(),
    }
    headers = {**SERVICE, "X-Call-Token": plans[0].call_token}
    assert (await client.post(f"{INTERNAL}/calls/{call_id}/ended", headers=headers, json=body)).status_code == 200
    assert said not in await everything_stored()


async def test_a_voice_that_fails_bothers_nobody_and_leaks_nothing(client, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    handset = Handset(monkeypatch, tmp_path, mouth=Mouth(broken=True))
    with fake_telephony(worker=handset) as fake:
        answer = await asked(client, fake, handset, await add(client))
    (call,) = await rows(Call, Call.id == answer.json()["call_id"])
    assert (call.status, call.error) == ("failed", "the script could not be spoken")
    assert handset.hung_up and "Your code is" not in caplog.text + await everything_stored()


async def test_no_answer_is_reported_and_a_wrong_code_is_not_repeated(client, monkeypatch, tmp_path):
    handset = Handset(monkeypatch, tmp_path)
    phone_id = await add(client)
    with fake_telephony(worker=handset, default=Dial(Outcome.BUSY, ring_s=0)) as fake:
        answer = await client.post(f"{P}/phones/{phone_id}/verify")
        await finish_dials()
        for room in fake.rooms.values():
            if room.worker:
                room.worker.cancel()
    (call,) = await rows(Call, Call.id == answer.json()["call_id"])
    assert (call.status, call.transcript) == ("busy", [])
    wrong = await client.post(f"{P}/phones/{phone_id}/confirm", json={"code": "12345678901234567890"})
    assert wrong.status_code == 422 and "1234567890" not in wrong.text


# -- crashes ----------------------------------------------------------------- #


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_a_crash_at_any_step_never_rings_twice(client, world, monkeypatch, point):
    clock, phone = FakeClock(NOW), number()
    phone_id = await add(client, phone)
    sent = point in ("before:record_sip_outcome", "after:record_sip_outcome")
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)) as fake:
        claims = []
        with monkeypatch.context() as patched:
            patched.setattr(dialer, "DatabaseJournal", lambda **kw: CrashingJournal(DatabaseJournal(**kw), point))
            patched.setattr(dialer, "_start", lambda claim, *_, **__: claims.append(claim))
            with world.scope():
                await fire_verification(phone_id, user_id=world.user_id, clock=clock)
                with pytest.raises(SimulatedCrash):
                    await dialer._dial(claims[0], owner=dialer.OWNER, clock=clock)
        await Dialer(owner="second", clock=clock).drain()
        assert fake.sip_requests == [phone] * sent
        for wait_s in (120, 700, 3_600):
            clock.advance(wait_s)
            await Dialer(owner="second", clock=clock).drain()
            await reconcile_once(rooms=NoRooms(), clock=clock)
            with world.scope():  # the dead dialer's claim, replayed
                await dialer._dial(claims[0], owner=dialer.OWNER, clock=clock)
        assert fake.sip_requests == [phone] * sent
    (call,) = await rows(Call, Call.phone_number == phone)
    assert call.ended_at is not None and call.call_metadata["plan"]["script_ciphertext"] is None
    (attempt,) = await rows(BriefAttempt, BriefAttempt.call_id == call.id)
    assert attempt.state in ("abandoned", "unknown", "ended")


async def test_a_crash_before_the_dial_leaves_the_user_free_to_ask_again(client, world, monkeypatch):
    clock = FakeClock(NOW)
    phone_id = await add(client)
    with fake_telephony(clock=clock) as fake, world.scope():
        with monkeypatch.context() as patched:
            patched.setattr(dialer, "_start", lambda *_, **__: None)
            assert (await fire_verification(phone_id, user_id=world.user_id, clock=clock)).status == "dialing"
            again = await fire_verification(phone_id, user_id=world.user_id, clock=clock)
        assert "FREQ_CAP_IN_FLIGHT" in again.reasons
        clock.advance(120)
        await reconcile_once(rooms=NoRooms(), clock=clock)
        assert (await fire_verification(phone_id, user_id=world.user_id, clock=clock)).status == "dialing"
        await finish_dials()
        assert len(fake.sip_requests) == 1


# -- the whole path ---------------------------------------------------------- #


async def test_from_a_new_phone_to_a_reminder_and_a_call_back(client, world, monkeypatch, tmp_path):
    """Verify the phone, set a PIN, be reminded by a call, and ring the assistant."""
    from tests.test_inbound_routing import did, enter, ring

    handset, phone = Handset(monkeypatch, tmp_path), number()
    phone_id = await add(client, phone)
    remind = {"text": "Take the medicine", "run_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    assert (await client.post(f"{P}/reminders", json=remind)).status_code >= 400, "not to an unverified phone"
    with fake_telephony(worker=handset) as fake:
        assert (await asked(client, fake, handset, phone_id)).status_code == 202
    assert await confirm(client, phone_id, handset.mouth.codes[0]) == 200
    assert (await client.put(f"{P}/pin", json={"pin": "482915"})).status_code == 204

    made = await client.post(f"{P}/reminders", json=remind)
    assert made.status_code == 201, made.text
    with fake_telephony() as fake:
        await Dialer(clock=FakeClock(datetime.now(UTC) + timedelta(minutes=30))).drain()
        assert fake.sip_requests == []
        await Dialer(clock=FakeClock(datetime.now(UTC) + timedelta(hours=1, seconds=5))).drain()
        assert fake.sip_requests == [phone]
    (call,) = await rows(Call, Call.brief_id == made.json()["id"])
    plan = call.call_metadata["plan"]
    assert (plan["purpose"], plan["mode"]) == ("personal_self", "conversational")
    assert "Take the medicine" in str(plan)
    async with system_session() as session:
        await session.execute(update(Call).where(Call.id == call.id).values(status="completed", ended_at=datetime.now(UTC)))
        await session.execute(update(BriefAttempt).where(BriefAttempt.call_id == call.id).values(state="ended"))

    ringing = await ring(client, await did(), f"0{phone[3:]}")
    assert ringing["plan"]["guards"] == {"pin_required": True}
    assert "Take the medicine" not in str(ringing)
    opened = await enter(client, ringing, "482915")
    assert opened["ok"] is True and opened["plan"]["user_id"] == world.user_id
    assert "reminder" in str(opened["plan"]["agent_config"]["tools"])
