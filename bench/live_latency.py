"""Latency of a conversation with the real providers (ARCHITECTURE §13, F7).

Runs the real engine in real time: caller audio in, agent audio
out, in this process. It **costs money**, so it needs both an explicit flag and
a cap, and it never places a phone call: nothing here knows how to.

    python -m bench.live_latency --fake                       # local servers, free
    python -m bench.live_latency --real-providers --max-usd 0.50
    python -m bench.live_latency --real-providers --max-usd 2 --calls 1,3,5 --out idle.json
    python -m bench.live_latency --real-providers --max-usd 2 --calls 3 --baseline idle.json

Per stage, in ms, p50 and p95:

* ``stt_final``: the caller's last sound to the final transcript. This is what
  ``STT_LAG_S`` in ``core/engine/answers.py`` must exceed.
* ``llm_first_token`` and ``first_audio``: from the moment the engine takes the turn.
* ``turn_total``: the caller's last sound to the first agent audio they can hear.

Keys come from the environment, or with ``--keys control-plane`` from the vault
the way the worker gets them. They are never printed. See docs/LOAD.md.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bench import fake_providers
from core.config.enums import Modality
from core.config.schemas import AgentConfig, ProviderChain
from core.engine.answers import STT_LAG_S
from core.engine.audio import convert, rms
from core.engine.events import Event, EventType
from core.engine.session import SessionState, VoiceSession
from core.providers import registry
from core.providers.base import ENGINE_FORMAT, Usage, VoiceSettings
from core.providers.registry import CredentialResolver, DictCredentialResolver, EnvCredentialResolver

#: No single run may be allowed more than this, whatever the flag says.
HARD_CAP_USD = 10.0
FRAME_S = 0.02
FRAME_BYTES = 640
QUIET = b"".join(((i % 7) - 3).to_bytes(2, "little", signed=True) for i in range(320))
#: Quieter than this is not speech, when looking for where a line ends.
VOICED_RMS = 0.01

#: The longest one exchange may take, and so the most STT it can bill.
TURN_LIMIT_S = 30.0
#: First-audio p95 may grow by this much over ``--baseline`` (§13's release gate).
GROWTH_LIMIT = 0.10
STAGES = ("stt_final", "llm_first_token", "first_audio", "turn_total")

CALLER_LINES = (
    "What are your opening hours on weekdays?",
    "मुझे कल सुबह का अपॉइंटमेंट चाहिए।",
    "How much does a cleaning cost?",
    "क्या आप शनिवार को खुले हैं?",
)


class Refused(Exception):
    """The run must not start. The message says why and holds no secret."""


# --------------------------------------------------------------------------- #
#  Money
# --------------------------------------------------------------------------- #


class OverBudget(Exception):
    pass


@dataclass
class Budget:
    """Money is set aside before it can be spent, so the cap holds with calls in parallel."""

    cap_usd: float
    spent_usd: float = 0.0
    reserved_usd: float = 0.0

    @contextlib.contextmanager
    def reserve(self, usd: float):
        if self.spent_usd + self.reserved_usd + usd > self.cap_usd:
            raise OverBudget
        self.reserved_usd += usd
        try:
            yield
        finally:
            self.reserved_usd -= usd


def _dearest(chain: ProviderChain, modality: Modality, usage: Usage) -> float:
    """The most ``usage`` can cost on any link. Refuses a link with no known price."""
    costs = []
    for link in chain.enabled_links():
        info = registry.get_class(modality, link.provider).info
        cost = info.pricing_for(link.model).cost(usage)
        if cost <= 0:
            raise Refused(f"no price is known for {link.provider} ({modality}); the cap cannot be kept")
        costs.append(cost)
    return max(costs)


def exchange_usd(config: AgentConfig) -> float:
    """An upper bound for one exchange: every stage may be attempted twice."""
    prompt = 4_000  # tokens: system prompt and a short history, generously
    reply = config.effective_max_tokens
    return 2 * (
        _dearest(config.stt, Modality.STT, Usage(audio_seconds=TURN_LIMIT_S))
        + _dearest(config.llm, Modality.LLM, Usage(prompt_tokens=prompt, completion_tokens=reply))
        + _dearest(config.tts, Modality.TTS, Usage(characters=reply * 6))
    )


def preparation_usd(config: AgentConfig) -> float:
    characters = sum(len(line) for line in CALLER_LINES)
    return 2 * _dearest(config.tts, Modality.TTS, Usage(characters=characters))


# --------------------------------------------------------------------------- #
#  One call
# --------------------------------------------------------------------------- #


def bench_config() -> AgentConfig:
    """The stack every agent ships with, and a short receptionist prompt."""
    config = AgentConfig(
        name="Latency benchmark",
        system_prompt="You are the receptionist of Smile Dental Care, open Monday to Saturday, "
        "9 am to 7 pm. A cleaning costs 800 rupees.",
        wait_for_greeting=True,
        tools=[],
    )
    config.turn_detection.silence_timeout_ms = 60_000
    return config


def trimmed(pcm: bytes) -> bytes:
    """Without the silence around the words: the last frame is the last sound."""
    frames = [pcm[at : at + FRAME_BYTES] for at in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)]
    voiced = [i for i, frame in enumerate(frames) if rms(frame) > VOICED_RMS]
    if not voiced:
        raise Refused("the caller's line came back silent")
    return b"".join(frames[voiced[0] : voiced[-1] + 1])


async def caller_lines(config: AgentConfig, keys: CredentialResolver, budget: Budget) -> list[bytes]:
    """The caller's sentences, spoken by the agent's own TTS: real speech, known text."""
    chain = registry.build_tts_chain(config.tts, keys)
    voice = VoiceSettings.from_config(config.voice)
    usd = preparation_usd(config)
    try:
        with budget.reserve(usd):
            lines = []
            for text in CALLER_LINES:
                language = "en-IN" if text.isascii() else "hi-IN"
                spoken = await chain.execute(
                    lambda p, _link, t=text, lang=language: p.synthesize(t, voice=voice, language=lang)
                )
                lines.append(trimmed(convert(spoken.value.data, spoken.value.fmt, ENGINE_FORMAT)))
            return lines
    finally:
        budget.spent_usd += usd  # the bound; what was billed is not known
        await chain.aclose()


@dataclass
class Samples:
    stages: dict[str, list[float]] = field(default_factory=lambda: {name: [] for name in STAGES})
    #: Exchanges that got no answer.
    failed: int = 0
    failovers: int = 0
    #: How late the 20 ms caller frames went out: above a few ms, this machine
    #: is the bottleneck and the numbers are about it, not about the providers.
    late_ms: list[float] = field(default_factory=list)


class BenchCall:
    """A caller who says one line, waits for the answer to end, and says the next."""

    def __init__(self, name: str, config: AgentConfig, keys: CredentialResolver, samples: Samples) -> None:
        self.session = VoiceSession(name, config, keys, direction="web")
        self.samples = samples
        self._speech = b""
        self._spoke_until = 0.0
        self._heard_at = 0.0
        self._marks: dict[str, float] = {}
        self.session.events.subscribe(EventType.USER_TRANSCRIPT_FINAL, self._on_final)
        self.session.events.subscribe(EventType.LATENCY_SAMPLE, self._on_latency)

    def _on_final(self, _event: Event) -> None:
        # The last one the answer is based on: a pause mid-line ends a segment too.
        if self._spoke_until and not self._speech and "llm_first_token" not in self._marks:
            self._marks["stt_final"] = (time.perf_counter() - self._spoke_until) * 1000

    def _on_latency(self, event: Event) -> None:
        stage = {"llm_ttft": "llm_first_token", "response": "first_audio"}[event.data["stage"]]
        self._marks[stage] = event.data["ms"]

    async def line(self) -> None:
        """Both directions of the line, one frame every 20 ms."""
        due = time.perf_counter()
        out_bytes = int(self.session.output_format.bytes_per_second * FRAME_S)
        while True:
            now = time.perf_counter()
            self.samples.late_ms.append((now - due) * 1000)
            frame, self._speech = self._speech[:FRAME_BYTES], self._speech[FRAME_BYTES:]
            speaking = bool(frame)
            await self.session.push_audio(frame or QUIET)
            if speaking:
                self._spoke_until = time.perf_counter()
            elif self.session.read_audio_nowait(out_bytes) and not self._heard_at:
                self._heard_at = time.perf_counter()
            due += FRAME_S
            await asyncio.sleep(max(0.0, due - time.perf_counter()))

    async def exchange(self, speech: bytes) -> None:
        self._marks, self._heard_at, self._spoke_until = {}, 0.0, 0.0
        self._speech = speech
        deadline = time.perf_counter() + TURN_LIMIT_S
        while time.perf_counter() < deadline and self.session.state is not SessionState.ENDED:
            await asyncio.sleep(0.02)
            if self._heard_at and self._answer_over():
                break
        if not self._heard_at or self._marks.keys() < {"llm_first_token", "first_audio"}:
            self.samples.failed += 1
            return
        self._marks["turn_total"] = (self._heard_at - self._spoke_until) * 1000
        for stage, ms in self._marks.items():
            self.samples.stages[stage].append(ms)

    def _answer_over(self) -> bool:
        return self.session.state is SessionState.LISTENING and not self.session.playback.is_draining

    async def run(self, lines: list[bytes], turns: int, budget: Budget, first: int = 0) -> None:
        cost = self.session.metrics.cost
        usd = exchange_usd(self.session.config)
        line = asyncio.create_task(self.line())
        counted = 0.0
        try:
            with contextlib.suppress(OverBudget):
                await self.session.start()
                for turn in range(turns):
                    with budget.reserve(usd):
                        await self.exchange(lines[(first + turn) % len(lines)])
                        now = cost.stt + cost.llm + cost.tts
                        budget.spent_usd += now - counted
                        counted = now
                    await asyncio.sleep(0.5)
        finally:
            line.cancel()
            await asyncio.gather(line, return_exceptions=True)
            await self.session.aclose()
            budget.spent_usd += cost.stt + cost.llm + cost.tts - counted
            self.samples.failovers += sum(self.session.metrics.failovers.values())


# --------------------------------------------------------------------------- #
#  A run
# --------------------------------------------------------------------------- #


def percentile(values: list[float], p: float) -> float | None:
    """Nearest rank: always a value that was measured."""
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(p * len(values)) - 1)], 1)


def report(calls: int, samples: Samples) -> dict[str, Any]:
    stages = {
        name: {"n": len(v), "p50": percentile(v, 0.5), "p95": percentile(v, 0.95),
               "max": percentile(v, 1.0)}
        for name, v in samples.stages.items()
    }
    return {
        "calls": calls,
        "stages": stages,
        "failed": samples.failed,
        "failovers": samples.failovers,
        "frame_late_p95_ms": percentile(samples.late_ms, 0.95),
    }


async def measure(
    config: AgentConfig, keys: CredentialResolver, levels: list[int], turns: int, budget: Budget
) -> dict[str, Any]:
    """Every level in turn: ``levels=[1, 3]`` is one call, then three at once."""
    lines = await caller_lines(config, keys, budget)
    results = []
    for calls in levels:
        samples = Samples()
        running = [
            BenchCall(f"bench-{calls}-{i}", config, keys, samples).run(lines, turns, budget, first=i)
            for i in range(calls)
        ]
        await asyncio.gather(*running)
        results.append(report(calls, samples))
        expected = calls * turns
        done = len(samples.stages["turn_total"]) + samples.failed
        results[-1]["stopped_by_cap"] = done < expected
    lag = [r["stages"]["stt_final"]["max"] for r in results if r["stages"]["stt_final"]["max"]]
    return {
        "levels": results,
        "spent_usd": round(budget.spent_usd, 4),
        "cap_usd": budget.cap_usd,
        "stt_lag_s": {"configured": STT_LAG_S, "measured_max": max(lag) / 1000 if lag else None},
    }


def check_plan(config: AgentConfig, keys: CredentialResolver, levels: list[int], turns: int, cap: float) -> float:
    """Refuse before spending anything. Returns the most the run can cost."""
    for modality, chain in ((Modality.STT, config.stt), (Modality.TTS, config.tts), (Modality.LLM, config.llm)):
        usable = [link for link in chain.enabled_links() if keys.get(link.provider, str(modality))]
        if not usable:
            names = ", ".join(sorted({link.provider for link in chain.enabled_links()}))
            raise Refused(f"no {modality} key found for: {names}")
    most = preparation_usd(config) + sum(levels) * turns * exchange_usd(config)
    if preparation_usd(config) + exchange_usd(config) > cap:
        raise Refused(f"--max-usd {cap} does not cover one exchange")
    return most


def slower_than(baseline: dict[str, Any], result: dict[str, Any]) -> list[str]:
    """First-audio p95 of every level against the baseline's lightest one."""
    idle = baseline["levels"][0]["stages"]["first_audio"]["p95"]
    problems = []
    for level in result["levels"]:
        p95 = level["stages"]["first_audio"]["p95"]
        if p95 is None or not idle or p95 > idle * (1 + GROWTH_LIMIT):
            problems.append(f"{level['calls']} calls: first_audio p95 {p95} ms, idle {idle} ms")
    return problems


def show(result: dict[str, Any]) -> None:
    for level in result["levels"]:
        print(f"\n{level['calls']} call(s) at once: {level['failed']} failed, "
              f"{level['failovers']} failovers, frames late by {level['frame_late_p95_ms']} ms (p95)")
        for name, s in level["stages"].items():
            print(f"  {name:<16} n={s['n']:<4} p50 {s['p50'] or '-':>8}  p95 {s['p95'] or '-':>8}  ms")
        if level["stopped_by_cap"]:
            print("  stopped early: the spending cap was reached")
    lag = result["stt_lag_s"]
    if lag["measured_max"] is not None:
        verdict = "ok" if lag["measured_max"] < lag["configured"] else "TOO LOW"
        print(f"\nSTT_LAG_S {lag['configured']} s, longest measured {lag['measured_max']:.2f} s: {verdict}")
    print(f"spent at most ${result['spent_usd']} of ${result['cap_usd']}")


class _Redact(logging.Filter):
    """Provider errors quote what the provider said, which may be the key."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def clean(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = self.clean(record.getMessage()), None
        if record.exc_info:
            record.exc_text = self.clean(logging.Formatter().formatException(record.exc_info))
        return True


async def _control_plane_keys() -> dict[str, str]:
    from worker.bridge import ControlPlaneClient

    url, token = os.getenv("CONTROL_PLANE_URL"), os.getenv("SERVICE_TOKEN")
    if not url or not token:
        raise Refused("--keys control-plane needs CONTROL_PLANE_URL and SERVICE_TOKEN")
    return await ControlPlaneClient(url, token).fetch_credentials()


def _levels(text: str) -> list[int]:
    levels = [int(part) for part in text.split(",")]
    if not levels or min(levels) < 1 or max(levels) > 20:
        raise argparse.ArgumentTypeError("between 1 and 20 calls, like 1,3,5")
    return levels


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bench.live_latency", description=__doc__.split("\n")[0])
    which = p.add_mutually_exclusive_group()
    which.add_argument("--fake", action="store_true", help="local fake servers; free")
    which.add_argument("--real-providers", action="store_true", help="contact the real ones; costs money")
    p.add_argument("--max-usd", type=float, help="stop before spending more than this")
    p.add_argument("--calls", type=_levels, default=[1], help="calls at once, e.g. 1,3,5")
    p.add_argument("--turns", type=int, default=8, help="exchanges per call")
    p.add_argument("--keys", choices=("env", "control-plane"), default="env")
    p.add_argument("--out", type=Path, help="write the result as JSON")
    p.add_argument("--baseline", type=Path, help="fail if first audio is over 10%% slower than here")
    return p


async def run(args: argparse.Namespace) -> dict[str, Any]:
    if not (args.fake or args.real_providers):
        raise Refused("this costs money: pass --real-providers and --max-usd, or --fake")
    if args.turns < 1:
        raise Refused("--turns must be at least 1")
    config = bench_config()
    if args.fake:
        server, base = await fake_providers.serve()
        try:
            with fake_providers.redirected(base):
                keys = DictCredentialResolver(fake_providers.KEYS)
                return await measure(config, keys, args.calls, args.turns, Budget(HARD_CAP_USD))
        finally:
            await server.cleanup()

    cap = args.max_usd
    if cap is None or not 0 < cap <= HARD_CAP_USD:
        raise Refused(f"--real-providers needs --max-usd, above 0 and at most {HARD_CAP_USD:g}")
    held = await _control_plane_keys() if args.keys == "control-plane" else {}
    keys = DictCredentialResolver(held) if held else EnvCredentialResolver()
    chains = (config.stt, config.tts, config.llm)
    providers = {link.provider for chain in chains for link in chain.links}
    redact = _Redact([keys.get(p) or "" for p in providers] + list(held.values()))
    for handler in logging.getLogger().handlers:
        handler.addFilter(redact)
    most = check_plan(config, keys, args.calls, args.turns, cap)
    print(f"real providers: {', '.join(sorted(providers))}; at most ${min(most, cap):.2f} (cap ${cap:g})")
    try:
        return await measure(config, keys, args.calls, args.turns, Budget(cap))
    except Refused:
        raise
    except Exception as exc:  # noqa: BLE001
        raise Refused(redact.clean(f"{type(exc).__name__}: {exc}")) from None


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        result = asyncio.run(run(args))
    except Refused as exc:
        print(f"not run: {exc}", file=sys.stderr)
        return 2
    show(result)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    if args.baseline:
        if problems := slower_than(json.loads(args.baseline.read_text()), result):
            print("\nslower than the baseline:\n  " + "\n  ".join(problems))
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
