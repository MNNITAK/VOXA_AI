"""The F9 harness itself: virtual time, scripted callers, scenarios.

A harness that lies is worse than none, so these check that it runs the real
engine, that simulated numbers are exact, and that it cannot reach the network.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.engine.events import EventType
from core.sim import (
    Do,
    HangUp,
    Interrupt,
    Latency,
    LoopClock,
    PersonaCaller,
    Press,
    Reply,
    Rule,
    Say,
    Scenario,
    ScriptedAgent,
    ScriptedCaller,
    Silence,
    SimCall,
    in_virtual_time,
    load_all,
    parse_steps,
    run_virtual,
    sim_agent_config,
)
from core.sim import vtime
from core.sim.vtime import NetworkBlocked, VirtualTimeStalled, real_io

ROOT = Path(__file__).resolve().parents[1]


def call(caller, *, brain=None, **kwargs) -> SimCall:
    return SimCall(
        kwargs.pop("config", None) or sim_agent_config(),
        brain or ScriptedAgent(),
        ScriptedCaller(caller) if isinstance(caller, list) else caller,
        **kwargs,
    )


# --------------------------------------------------------------------------- #
#  Virtual time
# --------------------------------------------------------------------------- #


def test_an_hour_passes_without_waiting():
    async def main():
        loop_start, wall_start, perf_start = time.monotonic(), time.time(), time.perf_counter()
        await asyncio.sleep(3_600)
        return (
            time.monotonic() - loop_start,
            time.time() - wall_start,
            time.perf_counter() - perf_start,
            LoopClock().now(),
        )

    began = time.perf_counter()
    mono, wall, perf, now = run_virtual(main, start=datetime(2026, 3, 1, 1, 0, tzinfo=timezone.utc))
    assert time.perf_counter() - began < 2
    assert (mono, perf) == (3_600, 3_600) and wall == pytest.approx(3_600)
    assert now == datetime(2026, 3, 1, 2, 0, tzinfo=timezone.utc)


def test_the_time_module_is_restored_and_other_threads_keep_real_time():
    before = (time.monotonic, time.perf_counter, time.time)
    seen: list[float] = []

    async def main():
        thread = threading.Thread(target=lambda: seen.append(time.time()))
        thread.start()
        thread.join()
        assert time.time() == pytest.approx(datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp())
        assert time.monotonic is not before[0]

    run_virtual(main, start=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert seen[0] > datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    assert (time.monotonic, time.perf_counter, time.time) == before

    async def fails():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        run_virtual(fails)
    assert (time.monotonic, time.perf_counter, time.time) == before


def test_threads_are_awaited_with_the_clock_frozen():
    async def main():
        timer = asyncio.create_task(asyncio.sleep(0.001))
        await asyncio.sleep(0)
        started = time.monotonic()
        await asyncio.to_thread(threading.Event().wait, 0.05)
        return time.monotonic() - started, await timer

    assert run_virtual(main)[0] == 0


def test_network_is_blocked_outside_real_io():
    async def connect(allowed: bool):
        loop = asyncio.get_running_loop()
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            if not allowed:
                return await loop.create_connection(asyncio.Protocol, "127.0.0.1", port)
            with real_io():
                transport, _ = await loop.create_connection(asyncio.Protocol, "127.0.0.1", port)
                transport.close()
        finally:
            server.close()

    run_virtual(lambda: connect(True))
    with pytest.raises(NetworkBlocked):
        run_virtual(lambda: connect(False))


def _dial_out(port: int) -> None:
    import socket

    socket.create_connection(("127.0.0.1", port), timeout=1).close()


async def _sync_connect(port):
    _dial_out(port)


async def _connect_in_a_thread(port):
    await asyncio.to_thread(_dial_out, port)


async def _connect_in_a_plain_executor_call(port):
    await asyncio.get_running_loop().run_in_executor(None, _dial_out, port)


async def _connect_while_another_task_may(port):
    done = asyncio.Event()

    async def other():
        with real_io():
            await done.wait()

    task = asyncio.create_task(other())
    await asyncio.sleep(0)
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
    finally:
        done.set()
        await task


async def _connect_after_the_block_that_allowed_it(port):
    leave = asyncio.Event()

    async def child():
        await leave.wait()
        _dial_out(port)

    with real_io():
        task = asyncio.create_task(child())
        await asyncio.sleep(0)
    leave.set()
    await task


async def _resolve_a_name(port):
    import socket

    socket.getaddrinfo("localhost", port)


async def _resolve_a_name_the_old_way(port):
    import socket

    socket.gethostbyname("localhost")


async def _resolve_a_name_the_other_old_way(port):
    import socket

    socket.gethostbyname_ex("localhost")


async def _send_a_datagram(port):
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", ("127.0.0.1", port))


LEAKS = [
    _sync_connect,
    _connect_in_a_thread,
    _connect_in_a_plain_executor_call,
    _connect_while_another_task_may,
    _connect_after_the_block_that_allowed_it,
    _resolve_a_name,
    _resolve_a_name_the_old_way,
    _resolve_a_name_the_other_old_way,
    _send_a_datagram,
]


@pytest.mark.parametrize("leak", LEAKS, ids=lambda f: f.__name__.strip("_"))
def test_other_ways_out_are_blocked_too(leak):
    import socket

    with socket.create_server(("127.0.0.1", 0)) as server:
        with pytest.raises(NetworkBlocked):
            run_virtual(lambda: leak(server.getsockname()[1]))


def test_real_io_covers_the_task_and_its_threads_and_the_guard_goes_away():
    import socket

    before = (socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex)
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]

        async def main():
            with real_io():
                _dial_out(port)
                await asyncio.to_thread(_dial_out, port)

        run_virtual(main)
        _dial_out(port)
    assert (socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex) == before
    assert "connect" not in vars(socket.socket)


def test_deadlocks_and_endless_calls_fail_instead_of_hanging(monkeypatch):
    monkeypatch.setattr(vtime, "STALL_GUARD_S", 0.05)

    async def forever():
        while True:
            await asyncio.sleep(1)

    with pytest.raises(TimeoutError):
        run_virtual(forever, limit_s=100)
    with pytest.raises(VirtualTimeStalled):
        loop = vtime.VirtualTimeLoop()
        try:
            loop.run_until_complete(loop.create_future())
        finally:
            loop.close()


# --------------------------------------------------------------------------- #
#  Scenarios
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scenario", load_all(), ids=lambda s: s.name)
def test_scenario(scenario: Scenario):
    assert scenario.check(scenario.run()) == []


def test_a_failing_scenario_says_what_went_wrong():
    scenario = Scenario.model_validate(
        {
            "name": "wrong",
            "caller": [{"say": "Hello there."}, "hangup"],
            "expect": {"ended_by": "agent", "agent_says": ["fees"], "agent_never_says": ["okay"],
                       "max_response_ms": 1},
        }
    )
    problems = "\n".join(scenario.check(scenario.run()))
    for part in ("never said /fees/", "forbidden /okay/", "ended_by", "slowest response"):
        assert part in problems


def test_bad_steps_are_rejected():
    for steps in (["shout"], [{"say": "a", "dtmf": "1"}]):
        with pytest.raises(ValueError, match="unknown caller step"):
            parse_steps(steps)


# --------------------------------------------------------------------------- #
#  Calls
# --------------------------------------------------------------------------- #


def test_a_call_is_exactly_repeatable():
    def once():
        result = run_virtual(
            lambda: call(
                ["When do you open?", Interrupt("Wait, sorry, what?", after_s=0.6), HangUp()],
                brain=ScriptedAgent(["We open at nine in the morning on weekdays and at ten on Saturdays."]),
                latency=Latency(tts_speed=1.2),
                call_id="repeat",
            ).run()
        )
        return result.payload, result.response_gaps_ms, [(e.type, e.timestamp) for e in result.events]

    assert once() == once()


def test_latency_is_the_sum_of_its_parts():
    """Doubling a modelled delay shows up in full: no hidden waits, none lost."""

    def gap(**latency) -> float:
        result = run_virtual(lambda: call(["Hello there."], latency=Latency(**latency)).run(), limit_s=600)
        return result.response_gaps_ms[0]

    base = gap()
    assert gap(llm_ttft_s=0.75) - base == pytest.approx(500, abs=20)
    assert gap(tts_ttfb_s=0.65) - base == pytest.approx(500, abs=20)


async def test_inside_an_async_test():
    result = await in_virtual_time(call([Say("Namaste.", "hi-IN"), HangUp()]).run)
    assert result.ended_by == "caller" and result.lines("user") == ["Namaste."]


def test_simultaneous_calls_do_not_share_anything():
    async def main():
        calls = [
            call(
                [f"My name is caller {word}.", "Goodbye.", HangUp()],
                brain=ScriptedAgent([f"Noted, {word}."]),
            )
            for word in ("alpha", "bravo", "charlie")
        ]
        calls[0].line.down.add("sim_llm")
        return await asyncio.gather(*(c.run() for c in calls))

    results = run_virtual(main)
    for word, result in zip(("alpha", "bravo", "charlie"), results, strict=True):
        assert result.agent_said(f"Noted, {word}")
        assert word in result.lines("user")[0] and len(result.lines("user")) == 2
    assert [bool(r.metrics["failovers"]) for r in results] == [True, False, False]


def test_dtmf_is_delivered_as_room_events_only():
    seen: list[tuple[str, int]] = []
    result = run_virtual(
        lambda: call(
            [Press("12*#"), HangUp()],
            on_session=lambda session, line: line.on(
                "sip_dtmf_received", lambda e: seen.append((e.digit, e.code))
            ),
        ).run()
    )
    assert seen == [("1", 1), ("2", 2), ("*", 10), ("#", 11)] and result.dtmf == "12*#"
    assert result.lines("user") == []


def test_dtmf_event_matches_livekit():
    import dataclasses

    from livekit import rtc

    from core.sim import SipDTMF

    assert [f.name for f in dataclasses.fields(SipDTMF)] == [f.name for f in dataclasses.fields(rtc.SipDTMF)]


def test_tools_run_through_the_real_registry():
    from core.config.schemas import ToolConfig

    ran: list[dict] = []

    async def lookup(arguments, context):
        ran.append(arguments)
        return "five hundred rupees"

    result = run_virtual(
        lambda: call(
            ["What is the fee?", HangUp()],
            config=sim_agent_config(tools=[ToolConfig(name="fee_lookup", description="Fee")]),
            brain=ScriptedAgent(rules=[Rule("fee", tools=[("fee_lookup", {"grade": 5})], then="It is {result}.")]),
            tools={"fee_lookup": lookup},
        ).run()
    )
    assert ran == [{"grade": 5}] and result.tools == ["fee_lookup"]
    assert result.agent_said("It is five hundred rupees")


def test_hooks_and_abrupt_hangup():
    states: list[str] = []
    brain = ScriptedAgent(["This is a fairly long answer that the caller is not going to sit through today."])
    result = run_virtual(
        lambda: call(
            ["Go on.", Silence(3), Do(lambda s, line: states.append(s.state.value)), HangUp(abrupt=True)],
            brain=brain,
            latency=Latency(tts_speed=1),
        ).run()
    )
    assert states == ["speaking"] and result.ended_by == "caller"
    assert len(brain.requests) == 1


def test_a_broken_script_fails_the_call():
    def explode(session, line):
        raise LookupError("bad step")

    with pytest.raises(LookupError, match="bad step"):
        run_virtual(lambda: call([Do(explode)]).run())


def test_persona_caller_sees_the_transcript_and_can_hang_up():
    seen: list[list[tuple[str, str]]] = []

    class Mind:
        async def next_line(self, transcript):
            seen.append(list(transcript))
            return "Tell me more." if len(seen) == 1 else None

    result = run_virtual(lambda: call(PersonaCaller(Mind()), brain=ScriptedAgent(["There is more."])).run())
    assert seen[0] == [("agent", "Hello, this is the Voxa assistant.")]
    assert [who for who, _ in seen[1]] == ["agent", "user", "agent"]
    assert result.ended_by == "caller"


def test_custom_brain_receives_tools_and_history():
    class Brain:
        async def reply(self, messages, tools):
            assert messages[0].role == "system" and messages[-1].content == "Hi there."
            assert tools is not None
            return Reply("Custom answer.")

        async def analyse(self, messages):
            return "not json"

    result = run_virtual(lambda: call(["Hi there.", HangUp()], brain=Brain()).run())
    assert result.agent_said("Custom answer") and result.payload["summary"] == ""


async def test_payload_matches_the_worker_report():
    from worker.agent import _finalise

    captured = {}

    async def main():
        sim = call(["Hello there.", HangUp()], brain=ScriptedAgent(analysis={"summary": "Said hello."}))
        original = sim._payload

        async def both(session, status):
            captured["worker"] = _finalise(session, status=status, error=None)
            return await original(session, status)

        sim._payload = both
        return await sim.run()

    result = await in_virtual_time(main)
    # A simulated call brings its analysis; a real one gets it from the control plane.
    analysis = ("summary", "outcome", "sentiment", "extracted")
    assert {k: v for k, v in result.payload.items() if k not in analysis} == captured["worker"]
    assert result.payload["summary"] == "Said hello."


def test_an_outage_does_not_outlive_its_call():
    """Same call id twice: the second must not start with an open breaker."""
    from core.providers.chain import BREAKERS

    def once(down: set[str]):
        sim = call(["One.", "Two.", "Three.", "Four.", HangUp()], call_id="breakers")
        sim.line.down |= down
        return run_virtual(sim.run)

    once({"sim_llm"})
    assert BREAKERS.all()["llm:sim_llm:sim:breakers"].consecutive_failures > 0
    again = once(set())
    assert again.metrics["failovers"] == {}
    assert again.metrics["providers"]["llm"] == "sim_llm"


def test_costs_are_counted():
    result = run_virtual(lambda: call(["Hello there.", HangUp()]).run())
    cost = result.metrics["cost"]
    assert cost["llm"] > 0 and cost["tts"] > 0 and cost["telephony"] > 0
    assert result.cost_usd == pytest.approx(sum(cost[k] for k in ("stt", "tts", "llm", "telephony")), abs=1e-5)


# --------------------------------------------------------------------------- #
#  Isolation from production
# --------------------------------------------------------------------------- #


def test_production_entry_points_never_load_the_simulator():
    code = (
        "import sys, control_plane.main, worker.agent\n"
        "bad = [m for m in sys.modules if m.startswith(('core.sim', 'control_plane.sim'))]\n"
        "from core.providers import registry\n"
        "bad += [i.id for i in registry.catalogue() if i.id.startswith('sim_')]\n"
        "assert not bad, bad"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT, env=env, timeout=60)


def test_production_code_never_names_the_simulator():
    """Also catches lazy imports and module names passed as strings."""
    import ast

    simulators = ("core.sim", "control_plane.sim")
    # A quality check of a draft agent is a simulated call by design, and runs only in its job.
    quality_check = {"control_plane/builder/budget.py", "control_plane/builder/simulate.py"}

    def is_sim(name: str) -> bool:
        return any(name == s or name.startswith(f"{s}.") for s in simulators)

    def names(path: Path) -> list[str]:
        package = path.relative_to(ROOT).parent.parts
        found = []
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = package[: len(package) - node.level + 1] if node.level else ()
                module = ".".join([*base, *([node.module] if node.module else [])])
                found += [module, *(f"{module}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.append(node.value)
        return found

    offenders = [
        str(path.relative_to(ROOT))
        for package in ("core", "control_plane", "worker", "scripts", "migrations")
        for path in (ROOT / package).rglob("*.py")
        if not is_sim(".".join(path.relative_to(ROOT).with_suffix("").parts)) and any(map(is_sim, names(path)))
    ]
    assert set(offenders) == quality_check


# --------------------------------------------------------------------------- #
#  Regressions: engine bugs this harness found.
# --------------------------------------------------------------------------- #


def test_silence_hangup_closes_the_session():
    result = run_virtual(lambda: call([Silence(600)]).run())
    assert result.of_type(EventType.SILENCE_TIMEOUT)
    assert result.of_type(EventType.SESSION_ENDED)


def test_barge_in_while_the_buffer_drains():
    long_answer = "Our premium plan includes unlimited calls, a dedicated manager and weekly analytics for everyone."
    result = run_virtual(
        lambda: call(
            ["Tell me about the plan.", Interrupt("Stop, just tell me the price.", after_s=1.5), HangUp()],
            brain=ScriptedAgent([long_answer]),
            latency=Latency(tts_speed=10),
        ).run()
    )
    assert result.of_type(EventType.USER_INTERRUPTED_AGENT)


def test_backchannel_does_not_cut_the_agent():
    result = run_virtual(
        lambda: call(
            ["When are you open?", Interrupt("haan", after_s=1.0), Silence(4), HangUp()],
            brain=ScriptedAgent(["We are open from nine in the morning until six in the evening on every weekday."]),
        ).run()
    )
    assert result.agent_said("on every weekday")


def test_endpoint_metric_is_this_turns():
    lines = ["Hello there.", "What are your opening hours on weekdays?", "Can I come on Thursday at four?"]
    result = run_virtual(call([*lines, HangUp()]).run)
    assert all(turn["endpoint_ms"] < 2_000 for turn in result.metrics["turn_detail"])


def test_an_agent_ended_call_whose_session_never_closes_fails():
    from core.engine.session import VoiceSession

    def never_closes(session: VoiceSession, _line) -> None:
        emit = session.events.emit
        session.events.emit = lambda kind, *a, **kw: (
            None if kind is EventType.SESSION_ENDED else emit(kind, *a, **kw)
        )

    with pytest.raises(AssertionError, match="never finished closing"):
        run_virtual(lambda: call([Silence(600)], on_session=never_closes).run())
