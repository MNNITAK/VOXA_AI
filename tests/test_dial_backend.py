"""The LiveKit dial: one SIP request, and the right reading of how it ended (§5.2).

``FakeClient`` stands in for LiveKit's API; nothing here opens a socket.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from livekit import api  # noqa: E402

from control_plane.compliance.permit import issue_permit  # noqa: E402
from control_plane.services import telephony as module  # noqa: E402
from control_plane.services.telephony import (  # noqa: E402
    DialAborted,
    DialUnresolved,
    LiveKitDialBackend,
    TelephonyClient,
    TelephonyError,
    build_room_name,
)
from control_plane.sim import CRASH_POINTS, CrashingJournal, MemoryJournal, SimulatedCrash  # noqa: E402
from core.briefs.plan import CallPlan  # noqa: E402
from core.sim import in_virtual_time  # noqa: E402

PHONE = "+919800000001"
CALLER_ID = "+918000000002"
ROOM = build_room_name("c1")


def sip_error(code: int | None = None, *, twirp: str = "unavailable", status: int = 503) -> Exception:
    metadata = {} if code is None else {"sip_status_code": str(code)}
    return api.SipCallError(twirp, "failed", status=status, metadata=metadata)


class FakeClient:
    def __init__(self, result=None, *, ring_s: float = 0.0, dispatch_error: Exception | None = None,
                 cancelled: Exception | None = None) -> None:
        #: What the SIP request ends with once the room is gone.
        self.cancelled = cancelled or sip_error(twirp="canceled", status=408)
        self.result = result
        self.ring_s = ring_s
        self.dispatch_error = dispatch_error
        self.calls: list[str] = []
        self.sip_requests: list = []
        self.deleted: list[str] = []
        self.room_gone = asyncio.Event()
        self.closed = False
        self.agent_dispatch = SimpleNamespace(create_dispatch=self._dispatch)
        self.sip = SimpleNamespace(create_sip_participant=self._dial)
        self.room = SimpleNamespace(delete_room=self._delete)

    async def _dispatch(self, request):
        self.calls.append("dispatch")
        if self.dispatch_error:
            raise self.dispatch_error
        return SimpleNamespace(id="AD_1")

    async def _dial(self, request, *, timeout):
        self.calls.append("dial")
        self.sip_requests.append((request, timeout))
        try:
            await asyncio.wait_for(self.room_gone.wait(), self.ring_s)
            raise self.cancelled
        except asyncio.TimeoutError:
            pass
        if isinstance(self.result, Exception):
            raise self.result
        return SimpleNamespace(sip_call_id="SC_1")

    async def _delete(self, request):
        self.deleted.append(request.room)
        self.room_gone.set()

    async def aclose(self):
        self.closed = True


@pytest.fixture
def dial(monkeypatch):
    """``await dial(client, journal=…)`` -> ``(result or exception, journal)``."""
    monkeypatch.setattr(
        module.telephony, "settings",
        SimpleNamespace(fake_telephony=False, sip_trunk_id="ST_1", livekit_configured=True),
    )

    async def run(client: FakeClient, *, wrap=lambda journal: journal, **plan):
        monkeypatch.setattr(module.telephony, "dial_client", lambda: client)
        monkeypatch.setattr(module.telephony, "_client", lambda: client)
        permit = issue_permit(attempt_id="a1", call_id="c1", phone=PHONE, caller_id=CALLER_ID)
        journal = MemoryJournal.for_permit(permit)
        call = CallPlan(**{
            "call_id": "c1", "workspace_id": "ws", "phone": PHONE, "direction": "outbound",
            "purpose": "service", "timezone": "Asia/Kolkata", "agent_config": {},
            "max_duration_s": 600, "call_token": "secret", "caller_id_e164": CALLER_ID, **plan,
        })
        try:
            result = await LiveKitDialBackend().place_call(permit, call, wrap(journal))
        except (TelephonyError, SimulatedCrash) as exc:
            result = exc
        return result, journal

    return run


async def test_an_answered_call(dial):
    client = FakeClient()
    result, journal = await dial(client)
    assert client.calls == ["dispatch", "dial"], "the worker comes first"
    assert (result.sip_call_id, journal.state, journal.sip_status_code) == ("SC_1", "answered", 200)
    assert client.deleted == [] and client.closed
    ((request, timeout),) = client.sip_requests
    assert request.wait_until_answered and request.ringing_timeout.seconds == 30 < timeout
    assert (request.sip_call_to, request.sip_trunk_id) == (PHONE, "ST_1")
    assert request.sip_number == CALLER_ID, "not whichever number of the trunk LiveKit picks"
    assert request.max_call_duration.seconds == 660


@pytest.mark.parametrize(
    "error,status,code",
    [
        (sip_error(486), "busy", 486),
        (sip_error(480), "no_answer", 480),
        (sip_error(603), "declined", 603),
        (sip_error(503), "failed", 503),
        (sip_error(twirp=api.TwirpErrorCode.DEADLINE_EXCEEDED, status=408), "no_answer", 408),
        (sip_error(twirp="not_found", status=404), "failed", None),  # LiveKit itself refused
    ],
)
async def test_a_call_that_was_not_answered(dial, error, status, code):
    client = FakeClient(error)
    _, journal = await dial(client)
    assert (journal.state, journal.call_status, journal.sip_status_code) == ("ended", status, code)
    assert client.deleted == [ROOM] and len(client.sip_requests) == 1


@pytest.mark.parametrize("error", [sip_error(), ConnectionResetError("gone"), TimeoutError()])
async def test_a_lost_answer_is_neither_guessed_nor_redialled(dial, error):
    """The phone may be ringing, or answered: the room stays for whoever picks up."""
    client = FakeClient(error)
    result, journal = await dial(client)
    assert isinstance(result, DialUnresolved)
    assert journal.state == "sip_requested" and journal.call_status is None
    assert client.deleted == [] and len(client.sip_requests) == 1


async def test_the_phone_stops_ringing_within_seconds_of_a_cancel(dial):
    async def main():
        client = FakeClient(ring_s=25)
        loop = asyncio.get_running_loop()
        began = loop.time()

        def cancel_later(journal):
            loop.call_later(6, journal.cancel)
            return journal

        _, journal = await dial(client, wrap=cancel_later)
        return client, journal, loop.time() - began

    client, journal, took = await in_virtual_time(main)
    assert took < 9 and client.deleted[0] == ROOM
    assert (journal.state, journal.call_status, journal.sip_status_code) == ("ended", "no_answer", None)


@pytest.mark.parametrize("sent,status,recorded", [(487, "no_answer", None), (603, "declined", 603)])
async def test_after_a_cancel_only_a_code_from_the_callee_counts(dial, sent, status, recorded):
    async def main():
        def cancel(journal):
            asyncio.get_running_loop().call_later(3, journal.cancel)
            return journal

        return await dial(FakeClient(ring_s=25, cancelled=sip_error(sent)), wrap=cancel)

    _, journal = await in_virtual_time(main)
    assert (journal.state, journal.call_status, journal.sip_status_code) == ("ended", status, recorded)


async def test_a_database_blip_while_ringing_does_not_drop_the_call(dial):
    class Blinks(MemoryJournal):
        async def still_wanted(self):
            if self.state == "sip_requested":
                raise ConnectionError("database restarting")
            return await super().still_wanted()

    def wrap(journal):
        journal.__class__ = Blinks
        return journal

    async def main():
        return await dial(FakeClient(ring_s=5), wrap=wrap)

    _, journal = await in_virtual_time(main)
    assert journal.state == "answered"


async def test_nothing_is_dialled_when_the_agent_cannot_be_dispatched(dial):
    client = FakeClient(dispatch_error=sip_error())
    result, journal = await dial(client)
    assert isinstance(result, TelephonyError)
    assert journal.state == "abandoned" and not client.sip_requests and client.deleted == [ROOM]


async def test_a_call_cancelled_before_it_rings_is_not_dialled(dial):
    class CancelledAtTheLastMoment(MemoryJournal):
        async def record_dispatch(self, *args):
            await super().record_dispatch(*args)
            self.cancel()

    def wrap(journal):
        journal.__class__ = CancelledAtTheLastMoment
        return journal

    client = FakeClient()
    _, journal = await dial(client, wrap=wrap)
    assert journal.state == "abandoned" and not client.sip_requests and client.deleted == [ROOM]


async def test_a_used_permit_dispatches_nobody(dial):
    def used(journal):
        journal.permit_used_at = journal.clock.now()
        return journal

    client = FakeClient()
    result, _ = await dial(client, wrap=used)
    assert isinstance(result, DialAborted) and client.calls == []


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_a_crash_never_follows_an_unjournalled_dial(dial, point):
    client = FakeClient()
    result, journal = await dial(client, wrap=lambda inner: CrashingJournal(inner, point))
    assert isinstance(result, SimulatedCrash)
    rang = point.endswith(":record_sip_outcome")
    assert len(client.sip_requests) == rang
    if rang:
        assert journal.sip_requested_at is not None


@pytest.mark.parametrize("missing", [{"call_token": None}, {"outbound_trunk_id": None}])
async def test_an_incomplete_plan_is_refused_before_anything_happens(dial, missing, monkeypatch):
    module.telephony.settings.sip_trunk_id = None
    client = FakeClient()
    result, journal = await dial(client, **missing)
    assert isinstance(result, TelephonyError) and journal.steps == [] and client.calls == []


async def test_the_sdk_does_not_repeat_a_dial():
    """It replays requests on LiveKit Cloud by default, which would ring twice."""
    client = TelephonyClient()
    client.settings = SimpleNamespace(
        livekit_configured=True, livekit_url="wss://x.livekit.cloud",
        livekit_api_key="k", livekit_api_secret="s" * 32,
    )
    dialer = client.dial_client()
    try:
        assert dialer.sip._client._failover is False
    finally:
        await dialer.aclose()
