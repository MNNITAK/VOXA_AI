"""CPU and memory per call, offline: how many calls fit on one worker (F7).

Each call gets a process of its own, as livekit-agents gives each job, with the
worker's imports, the real engine, Silero and the real provider adapters talking
to local fake servers (``bench/fake_providers.py``) in real time. Nothing leaves
the machine and no phone is called::

    python -m bench.worker_load --calls 1,2,5
    python -m bench.worker_load --calls 5 --livekit ws://127.0.0.1:7880   # with media

Without ``--livekit`` the LiveKit client (Opus, WebRTC, encryption) is not part of
the numbers. With it, calls run through a **local** ``livekit-server --dev``; any
address that is not this machine is refused.

CPU is in percent of one core *of this machine*. Run it on the VM to size the VM;
docs/LOAD.md has the command and the results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psutil

from bench import fake_providers
from bench.live_latency import FRAME_BYTES, FRAME_S, QUIET, _levels, bench_config, percentile
from core.engine.events import Event, EventType
from core.engine.session import VoiceSession
from core.providers.registry import DictCredentialResolver

#: One exchange: the caller speaks for 2.4 s, the agent answers for about 5 s.
CYCLE_S = 10.0
SPEAKING_S = 2.4
#: Left out of the measurement: imports, the first connections, the greeting.
WARM_UP_S = 5.0
SPEECH = fake_providers.SPEECH[: int(SPEAKING_S / FRAME_S) * FRAME_BYTES]
#: The keys ``livekit-server --dev`` is started with. Public, and good for nothing else.
DEV_KEY, DEV_SECRET = "devkey", "secret"


def _local(url: str) -> str:
    if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise argparse.ArgumentTypeError("only a LiveKit server on this machine")
    return url


def _memory_mb() -> float:
    """Proportional where the kernel can tell (Linux), so shared pages count once."""
    info = psutil.Process().memory_full_info()
    return getattr(info, "pss", info.rss) / 2**20


async def _caller_frames(push: Any, late_ms: list[float], offset_s: float) -> None:
    """One frame every 20 ms: ``SPEAKING_S`` of speech at the start of each cycle."""
    due, frame_number = time.perf_counter(), -int(offset_s / FRAME_S)
    while True:
        late_ms.append((time.perf_counter() - due) * 1000)
        at = (frame_number % int(CYCLE_S / FRAME_S)) * FRAME_BYTES
        await push((SPEECH[at : at + FRAME_BYTES] if frame_number >= 0 else b"") or QUIET)
        frame_number += 1
        due += FRAME_S
        await asyncio.sleep(max(0.0, due - time.perf_counter()))


def _token(room: str, identity: str) -> str:
    from livekit import api

    grants = api.VideoGrants(room_join=True, room=room)
    return api.AccessToken(DEV_KEY, DEV_SECRET).with_identity(identity).with_grants(grants).to_jwt()


async def _call(args: argparse.Namespace) -> dict[str, Any]:
    """In a child process: one call for ``args.seconds``."""
    import worker.agent  # noqa: F401 - what a job process has loaded

    late_ms: list[float] = []
    response_ms: list[float] = []
    config = bench_config()
    with fake_providers.redirected(args.providers):
        session = VoiceSession("load", config, DictCredentialResolver(fake_providers.KEYS), direction="web")

        def latency(event: Event) -> None:
            if event.data["stage"] == "response":
                response_ms.append(event.data["ms"])

        session.events.subscribe(EventType.LATENCY_SAMPLE, latency)
        room = transport = None
        if args.livekit:
            from livekit import rtc

            from worker.transport import LiveKitTransport

            room = rtc.Room()
            await room.connect(args.livekit, _token(args.room, "agent"))
            transport = LiveKitTransport(room, session)
            await transport.start()

            async def watch_the_loop() -> None:
                while True:
                    due = time.perf_counter() + FRAME_S
                    await asyncio.sleep(FRAME_S)
                    late_ms.append((time.perf_counter() - due) * 1000)

            line = asyncio.create_task(watch_the_loop())
        else:
            out_bytes = int(session.output_format.bytes_per_second * FRAME_S)

            async def push(frame: bytes) -> None:
                await session.push_audio(frame)
                session.read_audio_nowait(out_bytes)

            line = asyncio.create_task(_caller_frames(push, late_ms, args.offset))
        await session.start()
        await asyncio.sleep(WARM_UP_S)
        late_ms.clear()
        response_ms.clear()
        process = psutil.Process()
        cpu, began = process.cpu_times(), time.perf_counter()
        await asyncio.sleep(args.seconds)
        used, wall = process.cpu_times(), time.perf_counter() - began
        memory = _memory_mb()
        line.cancel()
        if transport is not None:
            await transport.aclose()
        await session.aclose()
        if room is not None:
            await room.disconnect()
    return {
        "cpu_percent": 100 * (used.user + used.system - cpu.user - cpu.system) / wall,
        "memory_mb": memory,
        "late_ms": late_ms,
        "response_ms": response_ms,
    }


async def _caller(args: argparse.Namespace) -> None:
    """In a child process: the phone's side of a LiveKit call. Not measured."""
    from livekit import rtc

    room = rtc.Room()
    await room.connect(args.livekit, _token(args.room, "caller"))
    source = rtc.AudioSource(16_000, 1)
    track = rtc.LocalAudioTrack.create_audio_track("caller", source)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )

    async def push(frame: bytes) -> None:
        await source.capture_frame(rtc.AudioFrame(frame, 16_000, 1, FRAME_BYTES // 2))

    frames = asyncio.create_task(_caller_frames(push, [], args.offset))
    await asyncio.to_thread(sys.stdin.read)  # until the parent is done
    frames.cancel()
    await room.disconnect()


def _idle() -> dict[str, Any]:
    """In a child process: a warm job process with no call."""
    import worker.agent  # noqa: F401

    return {"memory_mb": _memory_mb()}


def _child(*extra: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "bench.worker_load", *extra],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[1],
    )


def _result(child: subprocess.Popen[str]) -> dict[str, Any]:
    out, _ = child.communicate()
    if child.returncode:
        raise SystemExit(f"a call failed with exit code {child.returncode}")
    return json.loads(out.splitlines()[-1])


def measure(levels: list[int], seconds: float, livekit: str | None = None) -> dict[str, Any]:
    server = subprocess.Popen(
        [sys.executable, "-m", "bench.fake_providers"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[1],
    )
    helpers = [server]
    try:
        assert server.stdout is not None
        providers = server.stdout.readline().strip()
        idle = _result(_child("--child", "idle"))["memory_mb"]
        results = []
        for calls in levels:
            running, callers = [], []
            for i in range(calls):
                room = f"load-{calls}-{i}-{time.time_ns()}"
                common = ["--room", room, "--offset", str(i * CYCLE_S / calls)]
                if livekit:
                    common += ["--livekit", livekit]
                    callers.append(_child("--child", "caller", *common))
                running.append(
                    _child("--child", "call", "--providers", providers, "--seconds", str(seconds), *common)
                )
            helpers += callers
            done = [_result(child) for child in running]
            for caller in callers:
                caller.communicate()
            response = [ms for d in done for ms in d["response_ms"]]
            results.append({
                "calls": calls,
                "cpu_percent_per_call": round(sum(d["cpu_percent"] for d in done) / calls, 2),
                "memory_mb_per_call": round(sum(d["memory_mb"] for d in done) / calls, 1),
                "loop_late_p95_ms": percentile([ms for d in done for ms in d["late_ms"]], 0.95),
                "loop_late_max_ms": percentile([ms for d in done for ms in d["late_ms"]], 1.0),
                "responses": len(response),
                "response_p50_ms": percentile(response, 0.5),
                "response_p95_ms": percentile(response, 0.95),
            })
        return {"idle_process_mb": round(idle, 1), "media": bool(livekit), "levels": results}
    finally:
        for helper in helpers:
            if helper.poll() is None:
                helper.kill()
                helper.wait()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bench.worker_load", description=__doc__.split("\n")[0])
    p.add_argument("--calls", type=_levels, default=[1, 2, 5])
    p.add_argument("--seconds", type=float, default=30.0, help="measured time per level")
    p.add_argument("--livekit", type=_local, help="ws:// address of a local livekit-server --dev")
    for hidden in ("--child", "--providers", "--room"):
        p.add_argument(hidden, help=argparse.SUPPRESS)
    p.add_argument("--offset", type=float, default=0.0, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.child == "caller":
        asyncio.run(_caller(args))
    elif args.child == "call":
        print(json.dumps(asyncio.run(_call(args))))
    elif args.child == "idle":
        print(json.dumps(_idle()))
    else:
        print(json.dumps(measure(args.calls, args.seconds, args.livekit), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
