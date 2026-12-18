"""Offline engine latency benchmark (ARCHITECTURE §13). No network, about 10 s.

Two kinds of number:

* **modelled** - call latencies in virtual time, with fixed provider delays.
  Identical on every machine, so any change is a change in the engine: a new
  wait, a longer silence window, a lost overlap. Gated against
  ``bench/baseline.json`` at +20 ms, one audio frame.
* **cpu** - processor time spent in engine code per audio frame and per turn.
  Depends on the machine and its load, so it is printed for information, and
  gated (+25%) only against a file recorded by the same job on the same runner.

Usage::

    python -m bench.engine_latency                         # print
    python -m bench.engine_latency --check                 # gate modelled
    python -m bench.engine_latency --check --cpu-baseline base.json   # and cpu
    python -m bench.engine_latency --out bench/baseline.json

The CI commands are in ``docs/SIM_HARNESS.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from core.engine.events import Event, EventType
from core.engine.session import VoiceSession
from core.sim import (
    HangUp,
    Interrupt,
    Latency,
    Say,
    ScriptedAgent,
    ScriptedCaller,
    SimCall,
    SimResult,
    run_virtual,
    sim_agent_config,
)
from core.sim.line import SimLine, registered
from core.sim.providers import SIM_CREDENTIALS, with_sim_providers

BASELINE = Path(__file__).parent / "baseline.json"
#: One 20 ms frame: the resolution of everything measured in virtual time.
MODELLED_LIMIT_MS = 20.0
CPU_LIMIT = 0.25
#: CPU time of this thread: other processes on the machine do not count, and
#: virtual time does not patch it.
_clock = time.thread_time

CALLER_LINES = [
    "Hello there.",
    "What are your opening hours on weekdays?",
    "मुझे फीस की जानकारी चाहिए।",
    "Can I come on Thursday at four?",
    "My number ends in 415",
    "Okay, thank you.",
]
REPLIES = [
    "Hi! How can I help?",
    "We are open from nine in the morning. We close at six in the evening.",
    "फीस पाँच हज़ार रुपये है। क्या आप दाखिला लेना चाहते हैं?",
    "Thursday at four is free. Shall I book it for you?",
    "Got it. I have noted that number.",
    "You are welcome. Goodbye!",
]


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct))]


def spread(values: list[float]) -> dict[str, float]:
    return {"p50": round(percentile(values, 0.50), 3), "p95": round(percentile(values, 0.95), 3)}


def _conversation(latency: Latency, on_session: Callable[..., None] | None = None) -> SimResult:
    return run_virtual(
        lambda: SimCall(
            sim_agent_config(),
            ScriptedAgent(list(REPLIES)),
            ScriptedCaller([*(Say(text) for text in CALLER_LINES), HangUp()]),
            call_id="bench",
            latency=latency,
            on_session=on_session,
        ).run()
    )


def modelled() -> dict[str, dict[str, float]]:
    result = _conversation(Latency())
    turns = result.metrics["turn_detail"]
    first_audio = next(e for e in result.of_type(EventType.LATENCY_SAMPLE) if e.data["stage"] == "response")

    interrupted = run_virtual(
        lambda: SimCall(
            sim_agent_config(),
            ScriptedAgent([" ".join(REPLIES[1:2] * 3)]),
            ScriptedCaller(["Tell me everything.", Interrupt("Stop, stop, that is enough.", after_s=1.0), HangUp()]),
            call_id="bench",
            latency=Latency(tts_speed=1.0),
        ).run()
    )
    (cut,) = interrupted.of_type(EventType.USER_INTERRUPTED_AGENT)
    return {
        # What the caller experiences: last syllable to first agent audio.
        "voice_to_voice_ms": spread(result.response_gaps_ms),
        "commit_to_audio_ms": spread([t["response_ms"] for t in turns[1:]]),
        "greeting_ms": spread([(first_audio.timestamp - result.events[0].timestamp) * 1000]),
        # How much of the reply still played before the interruption took hold.
        "barge_in_played_ms": spread([cut.data["played_ms"]]),
    }


async def _frame_costs(speaking: bool, frames: int) -> list[float]:
    """CPU time of ``push_audio`` per 20 ms frame, with the whole session alive."""
    with registered(SimLine("bench-frames", ScriptedAgent())) as line:
        config = sim_agent_config(first_message="", wait_for_greeting=True)
        session = VoiceSession("bench-frames", with_sim_providers(config, line.key), SIM_CREDENTIALS)
        await session.start()
        line.speaking = speaking
        costs = []
        for index in range(frames):
            frame = line.next_frame()
            began = _clock()
            await session.push_audio(frame)
            costs.append((_clock() - began) * 1e6)
            if index % 50 == 0:
                await asyncio.sleep(0)
        await session.aclose()
        return costs


def _turn_costs() -> list[float]:
    """CPU time from turn commit to first audio when providers answer instantly."""
    marks: dict[str, float] = {}
    costs: list[float] = []

    def watch(session: VoiceSession, _: SimLine) -> None:
        def committed(_: Event) -> None:
            marks["turn"] = _clock()

        def sample(event: Event) -> None:
            if event.data["stage"] == "response" and "turn" in marks:
                costs.append((_clock() - marks.pop("turn")) * 1e6)

        session.events.subscribe(EventType.TURN_COMPLETED, committed)
        session.events.subscribe(EventType.LATENCY_SAMPLE, sample)

    for _ in range(12):
        _conversation(Latency(llm_ttft_s=0, tts_ttfb_s=0, tts_speed=1_000), watch)
    return costs


def cpu(rounds: int = 5) -> dict[str, dict[str, float]]:
    """Best of ``rounds`` per statistic: noise only ever adds time."""
    samples: dict[str, list[dict[str, float]]] = {"frame_quiet_us": [], "frame_speech_us": [], "turn_us": []}
    asyncio.run(_frame_costs(True, 500))  # warm up the VAD
    for _ in range(rounds):
        samples["frame_quiet_us"].append(spread(asyncio.run(_frame_costs(False, 1_500))))
        samples["frame_speech_us"].append(spread(asyncio.run(_frame_costs(True, 1_500))))
        samples["turn_us"].append(spread(_turn_costs()))
    return {name: {stat: min(r[stat] for r in runs) for stat in ("p50", "p95")} for name, runs in samples.items()}


def host() -> str:
    return f"{platform.system()}-{platform.machine()}-py{sys.version_info.major}.{sys.version_info.minor}".lower()


def measure() -> dict[str, Any]:
    return {"host": host(), "modelled": modelled(), "cpu": cpu()}


def _rows(now: dict[str, Any], base: dict[str, Any], kind: str) -> Iterator[tuple[str, float, float]]:
    for name, stats in now[kind].items():
        for stat, value in stats.items():
            before = base[kind].get(name, {}).get(stat)
            if before is None:
                print(f"{kind:9} {name} {stat} {value:.1f} (new)")
                continue
            print(f"{kind:9} {name:20} {stat} {value:10.1f}  baseline {before:10.1f}  {value - before:+9.1f}")
            yield f"{name} {stat}", value, before


def check_modelled(now: dict[str, Any], base: dict[str, Any]) -> list[str]:
    return [
        f"{label}: {before} -> {value} ms"
        for label, value, before in _rows(now, base, "modelled")
        if value - before > MODELLED_LIMIT_MS + 1e-6
    ]


def check_cpu(now: dict[str, Any], base: dict[str, Any]) -> list[str]:
    if now["host"] != base["host"]:
        return [f"cpu baseline is from {base['host']}, this is {now['host']}: record it in this job"]
    return [
        f"{label}: {before} -> {value} us ({value / before - 1:+.0%})"
        for label, value, before in _rows(now, base, "cpu")
        if value > before * (1 + CPU_LIMIT)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="exit 1 on a regression")
    parser.add_argument("--baseline", type=Path, default=BASELINE, help="for the modelled numbers")
    parser.add_argument(
        "--cpu-baseline", type=Path, help="gate cpu against this; record it in the same job, on the same runner"
    )
    parser.add_argument("--out", type=Path, help="write the results as JSON")
    args = parser.parse_args()

    now = measure()
    if args.out:
        args.out.write_text(json.dumps(now, indent=2) + "\n")
    if not args.baseline.exists():
        print(json.dumps(now, indent=2))
        return 1 if args.check else 0
    base = json.loads(args.baseline.read_text())
    regressions = check_modelled(now, base)
    if args.cpu_baseline:
        regressions += check_cpu(now, json.loads(args.cpu_baseline.read_text()))
    else:
        print("cpu, for information only:")
        list(_rows(now, base, "cpu"))
    if args.check and regressions:
        print("\nLatency regressions:\n  " + "\n  ".join(regressions))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
