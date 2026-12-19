"""The worker's reports arrive, and it knows whether anybody answered (§2.1 L8, §5.2)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc

from core.sim import in_virtual_time
from worker import delivery as module
from worker.delivery import Delivery
from worker.line import Line


class ControlPlane:
    """Answers with the queued statuses, then 200. An exception is a dead socket."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    @property
    def kinds(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[1] for r in self.requests]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(module, "RETRY_DELAYS_S", (0, 0, 0))


def make(tmp_path, *answers) -> tuple[Delivery, ControlPlane]:
    plane = ControlPlane(*answers)
    return Delivery("http://cp", "svc", tmp_path / "spool", transport=httpx.MockTransport(plane)), plane


def spooled(delivery: Delivery) -> list[str]:
    return sorted(p.name for p in delivery.spool_dir.glob("*")) if delivery.spool_dir.exists() else []


async def test_a_report_is_on_disk_until_it_is_acknowledged(tmp_path):
    delivery, plane = make(tmp_path)
    on_disk = []

    def answer(request):
        on_disk.extend(spooled(delivery))
        return plane(request)

    delivery._transport = httpx.MockTransport(answer)
    assert await delivery.send("c1", "tok", "ended", {"status": "completed"})
    assert on_disk == ["c1.ended.json"] and spooled(delivery) == []
    (request,) = plane.requests
    assert request.url.path == "/internal/v1/calls/c1/ended"
    assert (request.headers["X-Service-Token"], request.headers["X-Call-Token"]) == ("svc", "tok")


async def test_outages_and_errors_are_retried(tmp_path):
    delivery, plane = make(tmp_path, httpx.ConnectError("down"), 500, 503)
    assert await delivery.send("c1", "tok", "ended", {})
    assert len(plane.requests) == 4 and spooled(delivery) == []


async def test_an_undelivered_report_is_sent_by_a_later_worker(tmp_path):
    delivery, _ = make(tmp_path, *[500] * 4)
    assert not await delivery.send("c1", "tok", "ended", {"cost": float("nan"), "text": "a\x00"})
    assert spooled(delivery) == ["c1.ended.json"]
    file = delivery.spool_dir / "c1.ended.json"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and "svc" not in file.read_text()

    later, plane = make(tmp_path)
    assert await later.drain() == 0, "still the first worker's"
    assert await later.drain(min_age_s=0) == 1
    assert json.loads(plane.requests[0].content) == {"cost": None, "text": "a"}
    assert spooled(later) == [] and await later.drain(min_age_s=0) == 0


async def test_a_line_that_closes_after_the_engine_gave_up_leaves_one_report(tmp_path):
    """Else an outage could deliver "ended" first, for a phone nobody picked up."""
    delivery, plane = make(tmp_path, *[500] * 4)
    delivery.hold("c1", "tok", "ended", {"status": "completed"})
    delivery.hold("c2", "tok", "ended", {})
    assert not await delivery.send("c1", "tok", "not-answered", {"reason": "USER_UNAVAILABLE"})
    assert spooled(delivery) == ["c1.not-answered.json", "c2.ended.json"]
    await delivery.drain(min_age_s=0)
    assert plane.kinds == [*["not-answered"] * 4, "ended", "not-answered"] and spooled(delivery) == []


async def test_one_bad_file_does_not_hold_up_the_others(tmp_path):
    delivery, plane = make(tmp_path, 401)
    delivery.spool_dir.mkdir()
    for n, (name, text) in enumerate({
        "broken.ended.json": "{",
        "refused.ended.json": json.dumps({"call_id": "refused", "call_token": "t", "kind": "ended", "body": {}}),
        "good.ended.json": json.dumps({"call_id": "good", "call_token": "t", "kind": "ended", "body": {}}),
        "old.ended.json": "{}",
        "half.tmp": "{",
    }.items()):
        path = delivery.spool_dir / name
        path.write_text(text)
        written = time.time() - (5 * 86_400 if name.startswith("old") else 1_000 - n)
        os.utime(path, (written, written))
    assert await delivery.drain() == 1
    assert len(plane.requests) == 2
    assert spooled(delivery) == ["broken.ended.json", "refused.ended.json"]


async def test_a_full_disk_does_not_stop_the_report(tmp_path):
    (tmp_path / "file").write_text("")
    delivery, plane = make(tmp_path)
    delivery.spool_dir = tmp_path / "file" / "spool"
    assert await delivery.send("c1", "tok", "ended", {}) and len(plane.requests) == 1


# --------------------------------------------------------------------------- #
#  The line
# --------------------------------------------------------------------------- #


class Room:
    def __init__(self) -> None:
        self.handlers: dict = {}
        self.remote_participants: dict = {}

    def on(self, event, handler) -> None:
        self.handlers[event] = handler


def callee(status: str = "ringing", reason=None):
    return SimpleNamespace(
        attributes={"sip.callStatus": status}, disconnect_reason=reason,
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
    )


class Sent:
    """A Delivery that remembers."""

    def __init__(self) -> None:
        self.reports: list[tuple[str, dict]] = []
        self.beats = 0

    async def send(self, call_id, token, kind, body, *, durable=True) -> bool:
        self.reports.append((kind, body))
        return True

    async def beat(self, call_id, token) -> None:
        self.beats += 1


def line(*, dialled: bool = True) -> tuple[Line, Room, Sent]:
    room, sent = Room(), Sent()
    return Line(room, sent, "c1", "tok", dialled=dialled), room, sent


async def test_picking_up_is_reported_once():
    watched, room, sent = line()
    watched.start()
    room.handlers["participant_connected"](callee("ringing"))
    assert watched.answered_at is None
    for _ in range(2):
        room.handlers["participant_attributes_changed"]({}, callee("active"))
    await asyncio.sleep(0)
    room.handlers["participant_disconnected"](callee("hangup", rtc.DisconnectReason.CLIENT_INITIATED))
    assert watched.failure is None, "a hangup after the answer is an ordinary end"
    assert sent.reports == [("started", {"answered_at": watched.answered_at})]
    await watched.aclose()


async def test_an_inbound_call_is_answered_from_the_start():
    watched, _, sent = line(dialled=False)
    watched.start()
    await asyncio.sleep(0)
    assert watched.answered_at is not None and sent.beats == 1
    await watched.aclose()


@pytest.mark.parametrize("name", ["USER_REJECTED", "USER_UNAVAILABLE", "SIP_TRUNK_FAILURE"])
async def test_a_call_that_ends_while_ringing_is_not_answered(name):
    watched, room, sent = line()
    watched.start()
    room.handlers["participant_disconnected"](callee(reason=getattr(rtc.DisconnectReason, name)))
    await asyncio.wait_for(watched.wait_unanswered(), 1)
    await watched.report_not_answered()
    await watched.aclose()
    ((kind, body),) = sent.reports
    assert (kind, body["reason"]) == ("not-answered", name)


async def test_45_seconds_is_the_limit_and_the_heartbeat_goes_on():
    async def main():
        watched, _, sent = line()
        began = asyncio.get_running_loop().time()
        watched.start()
        await watched.wait_unanswered()
        took = asyncio.get_running_loop().time() - began
        await watched.aclose()
        return took, watched.failure, sent.beats

    took, failure, beats = await in_virtual_time(main)
    assert took == pytest.approx(45, abs=0.5) and (failure, beats) == ("timeout", 2)


async def test_the_limit_is_off_once_answered():
    async def main():
        watched, room, _ = line()
        watched.start()
        await asyncio.sleep(40)
        room.handlers["participant_connected"](callee("active"))
        await asyncio.sleep(60)
        await watched.aclose()
        return watched.failure

    assert await in_virtual_time(main) is None


# --------------------------------------------------------------------------- #
#  The end of a call
# --------------------------------------------------------------------------- #


def ended_session():
    metrics = SimpleNamespace(
        finalise=lambda: None, summary=lambda: {"duration_s": 42.0}, duration_s=42.0,
        cost=SimpleNamespace(total=0.1),
    )
    chain = SimpleNamespace(active_provider="p")
    trace = SimpleNamespace(
        flush=lambda: None, header=lambda: {},
        drain_chunks=lambda: [SimpleNamespace(to_wire=lambda: {})],
    )
    return SimpleNamespace(
        call_id="c1", metrics=metrics, stt_chain=chain, tts_chain=chain, llm_chain=chain, vad_trace=trace,
        context=SimpleNamespace(
            transcript=[SimpleNamespace(to_dict=lambda: {"speaker": "user", "text": "Yes."})],
            active_language="hi-IN",
        ),
        events=SimpleNamespace(history=lambda: []), aclose=_nothing, transferred=False,
    )


async def _nothing(*_args, **_kwargs) -> None: ...


@pytest.mark.parametrize("cut_off_after", [0.1, 15])
@pytest.mark.parametrize("answered", [True, False])
async def test_the_report_outlives_a_worker_cut_off_while_the_control_plane_hangs(
    tmp_path, answered, cut_off_after
):
    """livekit-agents cancels the job 15 s after the room is gone, or sooner in a shutdown."""
    from worker import agent
    from worker.reporter import MonitorReporter

    async def hang(_request):
        await asyncio.sleep(3_600)

    async def main():
        delivery = Delivery("http://cp", "svc", tmp_path / "spool", transport=httpx.MockTransport(hang))
        reporter = MonitorReporter("http://cp", call_token="tok", delivery=delivery)
        reporter._session = SimpleNamespace(closed=False, post=lambda *_a, **_k: Hanging(), close=_nothing)
        reporter._queue.put_nowait({"type": "event"})
        watched = Line(Room(), delivery, "c1", "tok", dialled=True)
        watched.room.name = "call-c1"
        if answered:
            watched.answered_at = 1_000.0
        else:
            watched.failure = "USER_REJECTED"
        lkapi = SimpleNamespace(room=SimpleNamespace(delete_room=_nothing), aclose=_nothing)
        ending = asyncio.create_task(
            agent._wind_down(
                ended_session(), SimpleNamespace(aclose=_nothing, caller_gone=False, sip_status=None), watched, reporter, delivery, lkapi,
                status="completed", error=None,
            )
        )
        done, _ = await asyncio.wait({ending}, timeout=cut_off_after)
        assert not done
        ending.cancel()
        await asyncio.gather(ending, return_exceptions=True)

    await in_virtual_time(main)
    kind = "ended" if answered else "not-answered"
    report = json.loads((tmp_path / "spool" / f"c1.{kind}.json").read_text())
    assert report["call_token"] == "tok"
    if answered:
        assert report["body"]["transcript"] == [{"speaker": "user", "text": "Yes."}]
        assert report["body"]["answered_at"] == 1_000.0
    else:
        assert report["body"]["reason"] == "USER_REJECTED"


class Hanging:
    """An aiohttp request whose answer never comes."""

    async def __aenter__(self):
        await asyncio.sleep(20)
        raise TimeoutError

    async def __aexit__(self, *_exc) -> None: ...
