"""Opt-out, the DND import and disclosure evidence; and the worker's side of them and of transfers (§6.3-§6.6)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import timedelta
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.briefs import lifecycle  # noqa: E402
from control_plane.compliance import disclosure, signals, suppression  # noqa: E402
from control_plane.compliance.gate import ReasonCode  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    Call, CallBrief, ComplianceAudit, ConsentRecord, DncEntry, DndRegistry, PlatformDnc,
)
from control_plane.db.models import Event as StoredEvent  # noqa: E402
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.services.plans import with_call_rules  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from control_plane.tenancy.queries import require_scoped  # noqa: E402
from core.briefs.contract import AttemptState  # noqa: E402
from core.config import languages  # noqa: E402
from core.config.prompt import build_system_prompt  # noqa: E402
from core.config.schemas import AgentConfig, ToolConfig  # noqa: E402
from core.config.settings import get_settings  # noqa: E402
from core.engine.context import TranscriptEntry  # noqa: E402
from core.engine.events import Event, EventBus, EventType  # noqa: E402
from core.engine.tools.builtins import opt_out, transfer  # noqa: E402
from core.engine.tools.context import ToolExecutionContext  # noqa: E402
from core.engine.tools.registry import ToolRegistry  # noqa: E402
from core.nlp import optout  # noqa: E402
from core.providers.base import AudioFormat, ToolCall  # noqa: E402
from tests.compliance_world import NOW, clean_slate, make_world, number, roomy  # noqa: E402
from tests.db import system_session  # noqa: E402
from worker import compliance  # noqa: E402
from worker.bridge import ControlPlaneClient  # noqa: E402
from worker.transport import LiveKitTransport  # noqa: E402

EN, HI = optout.QUESTIONS["en"], optout.QUESTIONS["hi"]


# --------------------------------------------------------------------------- #
#  What was said
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("said", [
    "Please stop calling me.", "Don't call me again!", "Mujhe call mat karo", "arre phone mat kijiye",
    "Remove my number from your list", "मुझे कॉल मत करो।", "Is number par call band karo",
])
def test_a_request_to_stop(said):
    assert optout.asks_to_stop(said)


@pytest.mark.parametrize("said", [
    "mujhe call mat kiya karo", "mujhe dobara phone mat karna", "call nahi karna dobara", "don't ever call me",
    "I don't want these calls", "stop bothering me", "मुझे कॉल मत किया करो", "मला कॉल करू नका", "mala call karu naka",
    "আমাকে আর ফোন করবেন না", "amake phone korben na", "મને ફોન ન કરો", "mane call na karsho", "ਮੈਨੂੰ ਫੋਨ ਨਾ ਕਰੋ",
    "mainu phone na kareo", "ମୋତେ କଲ କରନ୍ତୁ ନାହିଁ", "mote call karantu nahi", "இனி எனக்கு கால் பண்ணாதீங்க",
    "ennai call pannatheenga", "నాకు కాల్ చేయకండి", "naaku call cheyakandi", "ನನಗೆ ಕಾಲ್ ಮಾಡಬೇಡಿ",
    "nanage call madbedi", "എന്നെ ഇനി വിളിക്കരുത്", "enne vilikkaruthu",
])
def test_a_request_to_stop_in_every_language(said):
    assert optout.asks_to_stop(said)


@pytest.mark.parametrize("said", ["Hello?", "Call me tomorrow.", "Haan bolo", "Stop talking so fast", "मैं सुन रहा हूँ",
    "call cut mat karo", "call band mat karo", "I did not get your call", "call karo na", "bolo na, call karo",
    "stop, call me later", "why not call my brother", "kal call karna, mat bhoolna", "phone mat rakhna",
])
def test_not_a_request_to_stop(said):
    assert not optout.asks_to_stop(said)


@pytest.mark.parametrize("said", [
    "Yes.", "Haan ji", "Haan, band kar do", "yes please stop", "Stop.", "Haan mat karo", "हाँ, बंद कर दो", "हाँ",
    "Don't call me again", "yes don't ever call me again", "ஆமாம், நிறுத்துங்க", "হ্যাঁ, বন্ধ করে দিন",
])
def test_agreeing_that_calls_stop(said):
    assert optout.agrees(said)


@pytest.mark.parametrize("said", [
    "No.", "Nahi", "Nahi, kal call karna", "Don't stop", "Band mat karo", "What?", "Should we stop?", "", "Maybe",
    "Who is this", "yes but only in the morning please because I work at night", "नहीं", "no, don't call",
])
def test_not_agreeing(said):
    assert not optout.agrees(said)


@pytest.mark.parametrize("said", [
    "remove me from your list", "Take my number off your list", "please delete my number from your database",
    "take me off your calling list", "mera number list se hata do", "apni list se mera number hata dijiye",
    "मेरा नंबर लिस्ट से हटा दो", "माझा नंबर यादीतून काढून टाका", "maza number list madhun kadhun taka",
    "আমার নম্বর লিস্ট থেকে মুছে দিন", "amar number list theke bad din", "મારો નંબર લિસ્ટમાંથી કાઢી નાખો",
    "maro number list mathi kadhi nakho", "ਮੇਰਾ ਨੰਬਰ ਲਿਸਟ ਵਿੱਚੋਂ ਹਟਾ ਦਿਓ", "mera number list vicho kadh deo",
    "ମୋ ନମ୍ବର ଲିଷ୍ଟରୁ ହଟାଇ ଦିଅନ୍ତୁ", "mo number list ru hatai diantu", "என் நம்பரை லிஸ்ட்ல இருந்து எடுத்துடுங்க",
    "en number list irundhu remove pannunga", "నా నంబర్ లిస్ట్ నుంచి తీసేయండి", "naa number list nunchi teeseyandi",
    "ನನ್ನ ನಂಬರ್ ಲಿಸ್ಟ್ ನಿಂದ ತೆಗೆದುಹಾಕಿ", "nanna number list ninda tegedu haki", "എന്റെ നമ്പർ ലിസ്റ്റിൽ നിന്ന് ഒഴിവാക്കൂ",
    "ente number list ninnu ozhivakku",
    "I do not wish to be called again", "Stop spamming me", "Block my number", "Don't message or call me",
    "phone karna band kar dijiye", "dobara phone kiya to police mein complaint kar dunga", "aaj ke baad call mat karna",
    "don't call me from now on", "Stop calling me, I'm at work now", "stop calling me every morning",
])
def test_a_clear_request(said):
    assert optout.asks_clearly(said)


@pytest.mark.parametrize("said", [
    "Don't call me before 5", "abhi call mat karo", "don't call me in the evening", "raat ko phone mat karna",
    "இப்போ கால் பண்ணாதீங்க", "ఇప్పుడు కాల్ చేయకండి", "ಈಗ ಕಾಲ್ ಮಾಡಬೇಡಿ", "ഇപ്പോൾ വിളിക്കരുത്", "এখন ফোন করবেন না",
    "હમણાં ફોન ન કરો", "ਹੁਣੇ ਫੋਨ ਨਾ ਕਰੋ", "ଏବେ କଲ କରନ୍ତୁ ନାହିଁ", "आत्ता फोन करू नका",
    "Don't call my office, call my mobile", "aapka phone nahi chahiye",
])
def test_a_request_that_may_mean_less_is_asked_about(said):
    assert optout.asks_to_stop(said) and not optout.asks_clearly(said)


@pytest.mark.parametrize("said", [
    "phone nahi chahiye, laptop chahiye", "mujhe naya phone nahi chahiye", "phone vendam, laptop venum", "phone beda",
    "फोन बंद करो", "phone band kar do beta", "ಫೋನ್ ಬೇಡ", "Don't call now, I'm in a meeting, call after 6",
    "abhi call mat karo, shaam ko karna", "कल कॉल मत करना, परसों करना", "You never call me back", "take me off hold",
    "take me off speaker", "unsubscribe from what?", "remove that item from my list", "mera order list se hata do",
    "take my number and call me", "I want to delete the number of my brother",
])
def test_nobody_asked_for_anything(said):
    assert not optout.asks_to_stop(said)


@pytest.mark.parametrize("yes", ["हो", "होय", "aama", "avunu", "howdu", "ஆமாம்", "అవును", "ಹೌದು"])
def test_a_yes_in_the_callers_language(yes):
    assert optout.agrees(yes)


@pytest.mark.parametrize("turns,verdict", [
    ([("agent", "Hi."), ("user", "Yes, Tuesday.")], "nothing"),
    ([("user", "Stop calling me.")], "unconfirmed"),
    ([("user", "Stop calling me."), ("agent", EN), ("user", "Yes.")], "confirmed"),
    ([("user", "call mat karo"), ("agent", f"Ji. {HI}"), ("user", "Haan")], "confirmed"),
    ([("user", "Stop calling me."), ("agent", EN), ("user", "Um"), ("user", "Yes")], "confirmed"),
    ([("user", "Don't call now, I'm busy."), ("agent", EN), ("user", "No.")], "refused"),
    ([("user", "Don't call now, I'm busy.")], "unconfirmed"),
    ([("user", "Don't call me before 5"), ("agent", EN), ("user", "no, just call after 5")], "refused"),
    ([("user", "Don't call me before 5"), ("agent", EN), ("user", "call me after 5")], "refused"),
    ([("user", "Don't call me before 5"), ("agent", EN), ("user", "Yes.")], "confirmed"),
    ([("user", "abhi call mat karo"), ("agent", HI), ("user", "nahi nahi, baad mein karna")], "refused"),
    # Not now is not never: at most this workspace stops.
    ([("user", "abhi call mat karo"), ("agent", HI), ("user", "abhi call mat karo")], "unconfirmed"),
    ([("agent", EN), ("user", "yes, don't call me now")], "unconfirmed"),
    # A clear request stays, whatever comes before or after it.
    ([("user", "Stop calling me."), ("agent", EN), ("user", "ok, call me after 5")], "unconfirmed"),
    ([("user", "Don't call before 5"), ("agent", EN), ("user", "No."), ("user", "Stop calling me!")], "unconfirmed"),
    ([("user", "mera number list se hata do"), ("agent", HI), ("user", "Nahi")], "unconfirmed"),
    ([("agent", EN), ("user", "No.")], "refused"),
    *(([("user", "call mat karo"), ("agent", EN), ("user", no)], "unconfirmed") for no in (
        "No, I don't want any more calls", "nahi chahiye", "nahi, nahi chahiye call", "no never call",
    )),
    ([("user", "call mat karo"), ("agent", EN), ("user", "yes don't ever call me again")], "confirmed"),
    ([("agent", EN), ("user", "nahi chahiye")], "unconfirmed"),
    ([("user", "Stop calling me."), ("agent", EN), ("user", "Who are you?")], "unconfirmed"),
    ([("user", "Stop calling me."), ("agent", EN)], "unconfirmed"),
    # A yes to anything else is not a yes to this.
    ([("user", "Stop calling me."), ("agent", "Shall I tell you our offer?"), ("user", "Yes.")], "unconfirmed"),
    ([("user", "Stop calling me."), ("agent", "Should we stop"), ("user", "Yes.")], "unconfirmed"),
    ([("user", "Stop calling me."), ("agent", EN), ("agent", "And is this Asha?"), ("user", "Yes.")], "unconfirmed"),
    ([("agent", EN), ("user", "No."), ("agent", "Fine."), ("user", "Stop calling me!")], "unconfirmed"),
    ([("user", "Stop calling."), ("agent", EN), ("user", "Yes."), ("agent", "Done."), ("user", "Bye.")], "confirmed"),
])
def test_reading_a_conversation(turns, verdict):
    assert optout.read(turns).verdict == verdict


def test_the_question_in_the_language_of_the_call():
    spoken = {code for code in languages.INDIAN_LANGUAGE_CODES if not languages.get(code).speaks_as}
    assert spoken == {f"{code}-IN" for code in optout.QUESTIONS}
    for code, question in optout.QUESTIONS.items():
        assert optout.question_for(f"{code}-IN") == question and optout.is_question(question)
    assert optout.question_for("ur-IN") == HI and optout.question_for(None) == optout.question_for("fr-FR") == EN


# --------------------------------------------------------------------------- #
#  What is stored
# --------------------------------------------------------------------------- #


@pytest.fixture
async def worlds(monkeypatch):
    await clean_slate()
    roomy(monkeypatch)
    yield [await make_world() for _ in range(2)]
    await clean_slate()


async def rows(model, phone: str):
    async with system_session() as session:
        return list((await session.execute(select(model).where(model.phone == phone))).scalars())


async def one(model, id_: str):
    async with system_session() as session:
        return await session.get(model, id_)


async def planned(world, phone: str, status: str = "scheduled") -> str:
    async with system_session() as session:
        brief = CallBrief(
            workspace_id=world.workspace_id, user_id=world.user_id, created_by="dashboard",
            kind="scheduled_intent", status=status, target_phone=phone, tz="Asia/Kolkata", spec={},
        )
        session.add(brief)
    return brief.id


async def say(world, call_id: str, *, confirmed: bool, question: str = EN, reply: str = "Yes.") -> bool:
    with with_scope(world.workspace_id):
        return await suppression.opt_out(call_id, confirmed=confirmed, question=question, reply=reply, now=NOW)


async def test_a_confirmed_opt_out_stops_everybody(worlds):
    here, there = worlds
    phone = number()
    assert (await here.ask(phone, state=AttemptState.ANSWERED)).allowed
    call_id = here.asked[0]
    own = (await one(Call, call_id)).brief_id
    theirs, done, queued = await planned(there, phone), await planned(there, phone, "done"), await planned(here, phone)
    elsewhere = await planned(there, number())
    async with system_session() as session:
        waiting = Call(
            workspace_id=here.workspace_id, brief_id=queued, direction="outbound", phone_number=phone, status="queued"
        )
        session.add(waiting)

    assert await say(here, call_id, confirmed=True)
    ((listed,), (consent,)) = await rows(PlatformDnc, phone), await rows(ConsentRecord, phone)
    assert (listed.source, listed.cleared_at, listed.call_id) == ("opt_out_confirmed", None, call_id)
    assert (consent.kind, consent.status, consent.evidence["reply"]) == ("marketing", "withdrawn", "Yes.")
    statuses = {b: (await one(CallBrief, b)).status for b in (theirs, done, queued, elsewhere, own)}
    assert statuses == {theirs: "cancelled", done: "done", queued: "cancelled", elsewhere: "scheduled", own: "dialing"}
    ended = await one(Call, waiting.id)
    assert (ended.status, ended.ended_reason) == ("canceled", "opted_out")
    audits = {a.brief_id: a.actor for a in await rows(ComplianceAudit, phone) if a.kind == "opt_out"}
    assert audits == {theirs: "system:opt_out", queued: "system:opt_out", None: "system:opt_out"}
    async with system_session() as session:
        found = await session.execute(
            select(StoredEvent.type, StoredEvent.subject_id, StoredEvent.workspace_id).where(
                StoredEvent.workspace_id.in_([here.workspace_id, there.workspace_id]),
                StoredEvent.type.in_(["brief.cancelled", "opt_out.recorded"]),
            )
        )
        events = sorted(map(tuple, found))
    assert events == sorted([
        ("brief.cancelled", theirs, there.workspace_id), ("brief.cancelled", queued, here.workspace_id),
        ("opt_out.recorded", call_id, here.workspace_id),
    ])

    for world in worlds:
        decision = await world.ask(phone)
        assert ReasonCode.ON_DNC in decision.reasons and decision.verdict == "block"
    # The same again, from the tool and then from the transcript: one record.
    assert await say(here, call_id, confirmed=True)
    assert len(await rows(ConsentRecord, phone)) == 1


async def test_a_spent_cap_is_announced_once_a_day(worlds, monkeypatch):
    events = []

    async def emit(session, type, **_):
        events.append(str(type))

    monkeypatch.setattr(signals, "emit", emit)
    monkeypatch.setattr(get_settings(), "approved_daily_calls", 0)
    for _ in range(3):
        assert ReasonCode.USER_CAP_CALLS in (await worlds[0].ask()).reasons
    assert events == ["usage.cap_reached"]
    assert not (await worlds[0].ask(disclose_ai=False)).allowed
    assert events == ["usage.cap_reached", "compliance.blocked"]


@pytest.mark.parametrize("claim", [
    {"confirmed": False}, {"reply": "No."}, {"reply": ""}, {"question": ""},
    {"question": "Would you like a discount?"},
])
async def test_an_unconfirmed_request_stops_only_this_workspace(worlds, claim):
    """Whatever the model claims, the words decide."""
    here, there = worlds
    phone = number()
    await here.ask(phone, state=AttemptState.ENDED)
    assert not await say(here, here.asked[0], **({"confirmed": True} | claim))
    (entry,) = await rows(DncEntry, phone)
    assert (entry.workspace_id, entry.source) == (here.workspace_id, "opt_out_unconfirmed")
    assert await rows(PlatformDnc, phone) == []
    assert ReasonCode.ON_DNC in (await here.ask(phone)).reasons
    assert (await there.ask(phone)).allowed


@pytest.mark.parametrize("ending,listed", [
    ([("agent", EN), ("user", "Yes.")], PlatformDnc),
    ([], DncEntry),
    ([("agent", EN), ("user", "No.")], DncEntry),
])
async def test_the_transcript_counts_when_the_tool_was_never_called(worlds, ending, listed):
    here, phone = worlds[0], number()
    await here.ask(phone, state=AttemptState.ENDED)
    call_id = here.asked[0]
    async with system_session() as session:
        (await session.get(Call, call_id)).transcript = [
            {"speaker": who, "text": text} for who, text in [("user", "Stop calling me."), *ending]
        ]
    with with_scope(here.workspace_id):
        for _ in range(2):
            await suppression.settle_transcript(call_id, now=NOW)
    found = {model: len(await rows(model, phone)) for model in (PlatformDnc, DncEntry)}
    assert found == {model: int(model is listed) for model in found}


async def test_a_browser_call_opts_nobody_out(worlds):
    async with system_session() as session:
        call = Call(workspace_id=worlds[0].workspace_id, direction="web", status="in_progress")
        session.add(call)
    with pytest.raises(suppression.NoNumber):
        await say(worlds[0], call.id, confirmed=True)


async def test_an_opt_out_and_a_dial_at_the_same_moment(worlds):
    """Either the call was already going out, or it is refused; never allowed afterwards."""
    here, there = worlds
    phone = number()
    await here.ask(phone, state=AttemptState.ENDED)
    decision, _ = await asyncio.gather(there.ask(phone), say(here, here.asked[0], confirmed=True))
    if decision.allowed:
        brief = (await one(Call, there.asked[0])).brief_id
        assert (await one(CallBrief, brief)).status == "cancelled", "so the dialer stops before it rings"
    else:
        assert ReasonCode.ON_DNC in decision.reasons


async def test_calls_are_allowed_again_only_by_the_number_itself(worlds):
    here, phone = worlds[0], number()
    await here.ask(phone, state=AttemptState.ENDED)
    await say(here, here.asked[0], confirmed=True)
    async with system_session() as session:
        inbound = Call(
            workspace_id=here.workspace_id, direction="inbound", phone_number=phone, status="in_progress"
        )
        session.add(inbound)
    ask = {"question": "May Voxa call this number again?", "now": NOW + timedelta(days=1)}
    with with_scope(here.workspace_id):
        assert not await suppression.consent_again(inbound.id, reply="Who is this?", **ask)
        with pytest.raises(suppression.NoNumber):  # we called them
            await suppression.consent_again(here.asked[0], reply="Yes.", **ask)
        assert ReasonCode.ON_DNC in (await here.ask(phone)).reasons
        assert await suppression.consent_again(inbound.id, reply="Yes.", **ask)
    (listed,) = await rows(PlatformDnc, phone)
    assert listed.cleared_at is not None
    assert ReasonCode.ON_DNC not in (await here.ask(phone)).reasons
    # Asking for a stop once more blocks it again.
    async with system_session() as session:
        await suppression.block_platform(session, phone, source="admin", now=NOW)
    assert (await rows(PlatformDnc, phone))[0].cleared_at is None


# -- DND register ------------------------------------------------------------ #


async def feed(text: str):
    for line in text.splitlines():
        yield line


async def load(text: str, *, day: int, replace: bool = True):
    async with system_session() as session:
        return await suppression.import_dnd(
            session, feed(text), source=f"ncpr_file:2026-03-{day:02d}", replace=replace, now=NOW + timedelta(days=day)
        )


async def test_the_dnd_register_is_replaced_by_the_next_file(monkeypatch):
    await clean_slate()
    monkeypatch.setattr(suppression, "IMPORT_BATCH", 2)
    a, b, c, d = (number() for _ in range(4))
    first = await load(f"phone,preference\n{a[3:]}\n{b[1:]},partial:1\n{c}\nnonsense\n\n", day=1)
    assert (first.imported, first.invalid, first.removed) == (3, 1, 0)
    assert (await rows(DndRegistry, b))[0].preference == "partial:1"
    empty = await load("phone\nnonsense\n", day=2)
    assert (empty.imported, empty.removed) == (0, 0) and await rows(DndRegistry, a), "an empty file opens nothing"
    second = await load(f"{c}\n{d}\n", day=3)
    assert (second.imported, second.removed) == (2, 2)
    assert [bool(await rows(DndRegistry, p)) for p in (a, b, c, d)] == [False, False, True, True]
    await load(f"{a}\n", day=4, replace=False)
    assert await rows(DndRegistry, d)


# -- disclosure --------------------------------------------------------------- #


@pytest.mark.parametrize("heard", [True, False])
async def test_the_disclosure_is_on_record_only_if_it_was_heard(worlds, heard):
    here, phone = worlds[0], number()
    await here.ask(phone, state=AttemptState.ANSWERED)
    call_id = here.asked[0]
    async with system_session() as session:
        call = await session.get(Call, call_id)
        call.answered_at, call.call_metadata = NOW, {"plan": {"agent_config": {"record_call": True}}}
    with with_scope(here.workspace_id):
        if heard:
            async with session_scope() as session:
                call = await require_scoped(session, Call, call_id, for_update=True)
                assert await disclosure.completed(session, call, at=NOW)
                assert not await disclosure.completed(session, call, at=NOW)
        for _ in range(2):
            async with session_scope() as session:
                await lifecycle.finalise(session, call_id, status="completed", now=NOW)
    found = {(r.kind, r.status) for r in await rows(ConsentRecord, phone)}
    status = "notified" if heard else "not_delivered"
    assert found == {("ai_disclosure", status), ("recording", status)}
    assert len(await rows(ConsentRecord, phone)) == 2


async def test_an_unanswered_call_and_ones_own_leave_no_disclosure_record(worlds):
    here, phone = worlds[0], number()
    await here.ask(phone, state=AttemptState.SIP_REQUESTED)
    await here.ask(here.own_phone, state=AttemptState.ANSWERED)
    async with system_session() as session:
        (await session.get(Call, here.asked[1])).answered_at = NOW
    with with_scope(here.workspace_id):
        for call_id, status in zip(here.asked, ("no_answer", "completed"), strict=True):
            async with session_scope() as session:
                await lifecycle.finalise(session, call_id, status=status, now=NOW)
    assert await rows(ConsentRecord, phone) == await rows(ConsentRecord, here.own_phone) == []


# --------------------------------------------------------------------------- #
#  The worker
# --------------------------------------------------------------------------- #


class Session:
    """The parts of a ``VoiceSession`` the desk uses."""

    def __init__(self, language: str = "en-IN") -> None:
        self.call_id, self.output_format = "c1", AudioFormat(24_000)
        self.events = EventBus("c1")
        self.notes: list[str] = []
        self.context = SimpleNamespace(transcript=[], active_language=language)
        self.tools = ToolRegistry([opt_out.CONFIG, transfer.CONFIG], ToolExecutionContext(call_id="c1"))

    def add_system_note(self, text: str) -> None:
        self.notes.append(text)

    def hear(self, speaker: str, text: str) -> None:
        self.context.transcript.append(TranscriptEntry(speaker=speaker, text=text))
        if speaker == "user":
            self.events.emit(EventType.TURN_COMPLETED, text=text)

    async def use(self, tool: str, **arguments):
        return await self.tools.execute(ToolCall(id="t", name=tool, arguments=arguments))


class ControlPlane:
    def __init__(self, answer=None, status=200) -> None:
        self.answer, self.status = answer or {}, status
        self.requests: list[tuple[str, dict, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            (request.url.path, json.loads(request.content), request.headers.get("X-Call-Token", ""))
        )
        status = self.status.pop(0) if isinstance(self.status, list) else self.status
        return httpx.Response(status, json=self.answer)


class Sip:
    def __init__(self, error: Exception | None = None) -> None:
        self.transfers, self.error = [], error
        self.sip = SimpleNamespace(transfer_sip_participant=self._transfer)

    async def _transfer(self, request):
        self.transfers.append(request.transfer_to)
        if self.error:
            raise self.error


def wire(plane: ControlPlane, *, phone: str = "+919800000001", sip: Sip | None = None, **kwargs):
    session = Session(**kwargs)
    transport = LiveKitTransport(
        SimpleNamespace(name="room", on=lambda *_: None), session, lkapi=sip, participant_identity="caller"
    )
    session.tools.context.call_control = transport
    client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(plane))
    compliance.install(session, transport, client, SimpleNamespace(call_id="c1", phone=phone), "tok")
    return session


async def test_the_agent_asks_first_and_records_a_clear_yes():
    plane = ControlPlane({"scope": "platform"})
    session = wire(plane)
    session.hear("user", "Please stop calling me.")
    assert EN in session.notes[0]
    asked = await session.use("opt_out")
    assert EN in asked.content and plane.requests == []
    session.hear("agent", EN)
    session.hear("user", "Yes.")
    done = await session.use("opt_out", confirmed=False)  # what the model claims does not matter
    assert done.ok and "will not call this number again" in done.content
    await session.use("opt_out")
    (request,) = plane.requests
    assert request == (
        "/internal/v1/optout", {"call_id": "c1", "confirmed": True, "question": EN, "reply": "Yes."}, "tok",
    )


async def test_the_model_cannot_claim_a_yes():
    plane = ControlPlane({"scope": "workspace"})
    session = wire(plane, language="hi-IN")
    session.hear("user", "call mat karo")
    session.hear("agent", "Would you like our offer?")
    session.hear("user", "Haan")
    assert HI in (await session.use("opt_out", confirmed=True)).content
    session.hear("agent", HI)
    session.hear("user", "Nahi")
    assert "from this account" in (await session.use("opt_out", confirmed=True)).content
    assert [body["confirmed"] for _, body, __ in plane.requests] == [False]


async def test_a_no_that_nobody_asked_for_changes_nothing():
    plane = ControlPlane()
    session = wire(plane)
    session.hear("agent", EN)
    session.hear("user", "No.")
    assert "nothing was changed" in (await session.use("opt_out")).content and plane.requests == []


async def test_an_opt_out_survives_a_control_plane_that_is_down():
    session = wire(ControlPlane(status=503))
    for who, text in (("user", "Stop calling me."), ("agent", EN), ("user", "Yes.")):
        session.hear(who, text)
    assert "when this call ends" in (await session.use("opt_out")).content


APPROVED = {"allowed": True, "audit_id": 7, "destination_e164": "+919812345678", "reasons": []}


async def test_a_transfer_goes_where_the_control_plane_says():
    plane, sip = ControlPlane(APPROVED), Sip()
    session = wire(plane, sip=sip)
    result = await session.use("transfer_call", destination="+14155550123")  # not a label: the default
    assert result.ok and not result.content.startswith("Error:")
    assert "98123" not in result.content, "the model never learns the number"
    assert plane.requests == [("/internal/v1/calls/c1/transfer", {"destination": "owner"}, "tok")]
    assert len(sip.transfers) == 1 and "+919812345678" in sip.transfers[0]


@pytest.mark.parametrize("answer,status", [
    (APPROVED | {"allowed": False}, 200), (APPROVED | {"destination_e164": None}, 200),
    (APPROVED | {"audit_id": None}, 200), (APPROVED | {"allowed": "yes"}, 200), ({}, 200), ({}, 500), ({}, 401),
])
async def test_no_transfer_without_an_approval(answer, status):
    plane, sip = ControlPlane(answer, status), Sip()
    session = wire(plane, sip=sip)
    assert (await session.use("transfer_call", destination="front_desk")).content.startswith("Error:")
    assert sip.transfers == [] and len(plane.requests) == 1


async def test_a_transfer_the_carrier_refused_is_not_reported_as_done():
    plane = ControlPlane(APPROVED)
    session = wire(plane, sip=Sip(RuntimeError("603")))
    assert (await session.use("transfer_call")).content.startswith("Error:")
    assert plane.requests[-1] == (
        "/internal/v1/calls/c1/transfer-failed", {"audit_id": 7, "error": "RuntimeError"}, "tok",
    )


async def test_a_browser_call_cannot_be_transferred():
    plane, sip = ControlPlane(APPROVED), Sip()
    session = wire(plane, phone="", sip=sip)
    assert (await session.use("transfer_call")).content.startswith("Error:")
    assert sip.transfers == plane.requests == []


def test_the_question_is_asked_once_and_again_only_for_a_clear_request():
    session = wire(ControlPlane())
    for text in ("abhi call mat karo", "abhi call mat karo"):
        session.hear("user", text)
    assert len(session.notes) == 1
    for text in ("stop calling me", "stop calling me", "abhi call mat karo"):
        session.hear("user", text)
    assert len(session.notes) == 2


@pytest.mark.parametrize("statuses,requests", [([200], 1), ([503, 200], 2), ([401], 1), ([500] * 3, 3)])
async def test_a_finished_disclosure_is_reported(monkeypatch, statuses, requests):
    monkeypatch.setattr(compliance, "RETRY_DELAYS_S", (0, 0))
    plane = ControlPlane({"status": "recorded"}, status=list(statuses))
    session = wire(plane)
    session.events.emit(EventType.AGENT_TRANSCRIPT, text="not this one")
    for handler in session.events._handlers[None]:
        await handler(Event(type=EventType.DISCLOSURE_COMPLETED, data={}, session_id="c1"))
    paths = [path for path, _, __ in plane.requests]
    assert paths == ["/internal/v1/calls/c1/disclosure-completed"] * requests


def test_every_phone_call_can_be_opted_out_of(monkeypatch):
    old = ToolConfig(
        name="transfer_call", description="Mine.",
        parameters=[{"name": "destination", "type": "string", "description": "Phone number", "required": True}],
    )
    mine = ToolConfig(name="opt_out", kind="webhook", url="https://example.com", description="Mine.")
    config = with_call_rules(AgentConfig(name="A", goal="Talk.", tools=[old, mine]))
    assert config.tools == [opt_out.CONFIG], "no promise of a transfer while they are off"
    prompt = build_system_prompt(config)
    assert "cannot transfer" in prompt and "take a message" in prompt and "callback" in prompt
    assert with_call_rules(config) == config, "said once"
    monkeypatch.setattr(get_settings(), "transfers_enabled", True)
    config = with_call_rules(AgentConfig(name="A", goal="Talk.", tools=[old, mine]))
    moved, stop = config.tools
    assert "cannot transfer" not in build_system_prompt(config)
    assert moved.description == "Mine." and moved.parameters == transfer.CONFIG.parameters
    assert stop == opt_out.CONFIG
    assert with_call_rules(config) == config
