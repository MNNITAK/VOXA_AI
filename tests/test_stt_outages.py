"""Every mix of outage and noise: a call whose STT comes back goes on, and only a
call whose STT does not ends, with the apology, in bounded time."""

from __future__ import annotations

import asyncio

import pytest

from core.engine.apology import cannot_hear
from core.engine.events import EventType
from core.providers.base import ProviderError
from core.sim import Do, HangUp, Say, ScriptedAgent, ScriptedCaller, Silence, SimCall, run_virtual, sim_agent_config
from tests.test_engine import _clean_state  # noqa: F401 - autouse fixture

PROVIDERS = {"sim_stt", "sim_stt_backup"}
#: The agent gives up after this much lost audio; from the break to the apology.
LIMIT_S, BOUND_S = 8.0, 14.0
TALKERS = ["agent", "caller", "tv", "nobody"]
#: How a provider that is down behaves.
MODES = ["refuses", "hangs", "stalls"]
#: Reconnecting takes up to 2 s, and a stream counts as healthy after 10 s.
HEALTHY_GAP_S = 13
LONG_TURN = " ".join(["word"] * 140) + "."  # 45 s


def break_stt(session, line, mode: str) -> None:
    if mode == "refuses":
        line.down.update(PROVIDERS)
    elif mode == "hangs":
        line.latency.stt_connect_s = 1000
    else:
        send = session.__dict__.setdefault("real_send", session._send_to_stt)

        async def stall(stream, data):
            if session._stt_stream is None:
                await asyncio.sleep(1000)
            await send(stream, data)

        session._send_to_stt = stall
    line.stt.drop()


def mend_stt(session, line, connect_s: float) -> None:
    line.down.clear()
    line.latency.stt_connect_s = connect_s
    session.__dict__.pop("_send_to_stt", None)


def call(trouble, talker: str = "nobody", *, after=(Silence(25),), agent: str = LONG_TURN):
    """``trouble(session, line)`` runs while ``talker`` talks; then the caller speaks."""

    async def scene(session, line):
        async def talk():
            while True:
                await line.say("Yes, go on please.")
                await asyncio.sleep(0.5)

        while talker == "agent" and session.state.value != "speaking":
            await asyncio.sleep(0.1)
        await asyncio.sleep(1)
        line.background = talker == "tv"
        talking = asyncio.create_task(talk()) if talker == "caller" else None
        try:
            await trouble(session, line)
            await asyncio.sleep(12)  # still talking
        finally:
            line.background = False
            if talking:
                talking.cancel()
                line.speaking = False

    config = sim_agent_config(max_call_duration_s=600)
    config.turn_detection.silence_timeout_ms = 60_000
    brain = ScriptedAgent([agent if talker == "agent" else "Hi."] + ["I see."] * 60)
    steps = [Say("Hello there.", wait=talker != "agent"), Do(scene), *after, Say("Are you there?"), Silence(5), HangUp()]
    return run_virtual(SimCall(config, brain, ScriptedCaller(steps)).run, limit_s=900)


def survived(result) -> bool:
    return result.ended_by == "caller" and "Are you there?" in result.lines("user")[-1]


def apologised_after(result) -> float:
    """From the last break of a stream that had worked to the apology."""
    (ended,) = result.of_type(EventType.CALL_ENDED_BY_AGENT)
    assert ended.data["reason"] == "stt_unavailable" and result.payload["status"] == "failed"
    said = [e for e in result.of_type(EventType.AGENT_TRANSCRIPT) if e.data["text"][:12] in cannot_hear("en-IN")]
    return said[0].timestamp - result.broke_at


def outages(length_s: float, drops: int, gap_s: float, mode: str, connect_s: float = 0.2):
    async def trouble(session, line):
        for n in range(drops):
            if n:
                await asyncio.sleep(gap_s)
            break_stt(session, line, mode)
            await asyncio.sleep(length_s)
            mend_stt(session, line, connect_s)

    return trouble


# --------------------------------------------------------------------------- #
#  The reviewer's two calls
# --------------------------------------------------------------------------- #


def test_an_outage_that_ends_during_a_long_agent_turn_costs_nothing():
    assert survived(call(outages(9, 1, 0, "refuses"), "agent"))


@pytest.mark.parametrize("gap_s", [12, 30, 55])
def test_brief_drops_with_the_tv_on_do_not_add_up(gap_s):
    assert survived(call(outages(0.2, 2, gap_s, "refuses"), "tv"))


# --------------------------------------------------------------------------- #
#  The sweep
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("talker", TALKERS)
def test_a_call_whose_stt_comes_back_in_time_survives(talker, mode):
    lost = []
    for length_s in [1, 3, 5, 7, 7.8, 9, 16, 30]:
        # While the agent talks nobody is cut off, so any of these is in time.
        if length_s >= LIMIT_S and talker != "agent":
            continue
        for drops in (1, 2, 3):
            if talker == "agent" and length_s * drops + HEALTHY_GAP_S * (drops - 1) > 38:
                continue
            if not survived(call(outages(length_s, drops, HEALTHY_GAP_S, mode), talker)):
                lost.append((length_s, drops))
    assert not lost


@pytest.mark.parametrize("talker", TALKERS)
def test_drops_in_quick_succession_survive(talker):
    grid = [("refuses", length_s, 3, gap_s) for length_s in (0.1, 1) for gap_s in (1, 2)]
    grid += [("refuses", 7, 2, 6), ("stalls", 5, 3, 8), ("hangs", 7, 3, 10)]
    lost = [
        (mode, length_s, drops, gap_s)
        for mode, length_s, drops, gap_s in grid
        if not survived(call(outages(length_s, drops, gap_s, mode), talker))
    ]
    assert not lost


@pytest.mark.parametrize("back", sorted(PROVIDERS))
@pytest.mark.parametrize("other", ["refuses", "hangs"])
@pytest.mark.parametrize("length_s", [3, 5, 7, 7.8])
def test_either_provider_coming_back_is_enough(back, other, length_s):
    """Whatever the other does, and however their breakers stand."""

    async def trouble(session, line):
        execute = session.stt_chain.execute
        mended = False

        async def patched(operation, **kwargs):
            async def connect(provider, link):
                if not (mended and provider.id == back):
                    if other == "hangs":
                        await asyncio.sleep(1000)
                    raise ProviderError("down", provider=provider.id)
                return await operation(provider, link)

            return await execute(connect, **kwargs)

        session.stt_chain.execute = patched
        line.stt.drop()
        await asyncio.sleep(length_s)
        mended = True

    assert survived(call(trouble))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("talker", TALKERS)
def test_a_dead_stt_ends_with_the_apology_in_time(talker, mode):
    for before in (0, 1, 2):  # drops it recovered from

        async def trouble(session, line):
            if before:
                await outages(1, before, HEALTHY_GAP_S, "refuses")(session, line)
                await asyncio.sleep(HEALTHY_GAP_S)
            break_stt(session, line, mode)
            await asyncio.sleep(60)

        result = call(trouble, talker, after=(Silence(60),), agent="Hi there.")
        streams = result.of_type(EventType.PROVIDER_STREAM_BROKEN)
        result.broke_at = streams[before].timestamp
        assert LIMIT_S - 0.1 <= apologised_after(result) <= BOUND_S, (before, apologised_after(result))


def test_a_stream_that_stops_taking_audio_is_replaced():
    async def trouble(session, line):
        async def stall(_data):
            await asyncio.sleep(1000)

        line.stt.push_audio = stall

    assert survived(call(trouble))


def test_a_dead_stt_lets_the_agent_finish_and_then_ends():
    async def trouble(session, line):
        break_stt(session, line, "refuses")
        await asyncio.sleep(90)

    result = call(trouble, "agent")
    result.broke_at = result.of_type(EventType.PROVIDER_STREAM_BROKEN)[0].timestamp
    assert 35 <= apologised_after(result) <= 50


@pytest.mark.parametrize("talker", ["tv", "nobody"])
@pytest.mark.parametrize("life_s", [0.0, 1, 2, 3, 4.5, 6, 7, 8, 9])
def test_a_stream_that_flaps_forever_ends_the_call(talker, life_s):
    async def trouble(session, line):
        async def drops():
            while True:
                await asyncio.sleep(0.02)
                if line.stt and not line.stt.closed:
                    await asyncio.sleep(life_s)
                    line.stt.drop()

        session.dropping = asyncio.create_task(drops())
        await asyncio.sleep(150)

    result = call(trouble, talker, after=(Silence(200),))
    assert result.ended_by == "agent"
    if talker == "tv":
        result.broke_at = result.of_type(EventType.PROVIDER_STREAM_BROKEN)[0].timestamp
        assert apologised_after(result) <= 30
