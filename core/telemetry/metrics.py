"""Per-call latency and cost accounting.

The number that matters on a voice call is **response latency**: the gap between
the caller finishing their sentence and hearing the first syllable back. Under
roughly 800 ms feels conversational; past about 1.5 s people start saying
"hello?". This module decomposes that figure into its three contributors so a
regression can be attributed rather than guessed at:

    caller stops speaking
      │  ── endpoint delay ──▶  turn detector commits
      │  ── LLM TTFT ────────▶  first token arrives
      │  ── TTS TTFB ────────▶  first audio byte arrives
      ▼
    caller hears the agent
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Any

from core.providers.base import Pricing, Usage


@dataclass
class TurnMetrics:
    """Latency breakdown for one agent response."""

    turn_index: int
    #: Monotonic timestamp when the turn detector closed the caller's turn.
    committed_at: float = field(default_factory=lambda: time.perf_counter())

    #: Caller stopped speaking → turn committed (our endpointing cost).
    endpoint_ms: float = 0.0
    #: Turn committed → first LLM token.
    llm_ttft_ms: float = 0.0
    #: First sentence sent → first audio byte back.
    tts_ttfb_ms: float = 0.0
    #: Turn committed → first audio byte. The caller-perceived number.
    response_ms: float = 0.0
    #: Total LLM generation time.
    llm_total_ms: float = 0.0
    #: Time spent in tool calls this turn.
    tool_ms: float = 0.0

    stt_provider: str = ""
    llm_provider: str = ""
    tts_provider: str = ""
    llm_model: str = ""

    usage: Usage = field(default_factory=Usage)
    interrupted: bool = False
    failed_over: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn_index,
            "endpoint_ms": round(self.endpoint_ms, 1),
            "llm_ttft_ms": round(self.llm_ttft_ms, 1),
            "tts_ttfb_ms": round(self.tts_ttfb_ms, 1),
            "response_ms": round(self.response_ms, 1),
            "llm_total_ms": round(self.llm_total_ms, 1),
            "tool_ms": round(self.tool_ms, 1),
            "stt_provider": self.stt_provider,
            "llm_provider": self.llm_provider,
            "tts_provider": self.tts_provider,
            "llm_model": self.llm_model,
            "prompt_tokens": self.usage.prompt_tokens,
            "completion_tokens": self.usage.completion_tokens,
            "interrupted": self.interrupted,
            "failed_over": self.failed_over,
        }


@dataclass
class CostBreakdown:
    """Per-modality spend for a call, in USD."""

    stt: float = 0.0
    tts: float = 0.0
    llm: float = 0.0
    telephony: float = 0.0

    @property
    def total(self) -> float:
        return self.stt + self.tts + self.llm + self.telephony

    def to_dict(self) -> dict[str, float]:
        return {
            "stt": round(self.stt, 6),
            "tts": round(self.tts, 6),
            "llm": round(self.llm, 6),
            "telephony": round(self.telephony, 6),
            "total": round(self.total, 6),
        }


class CallMetrics:
    """Aggregates every measurement taken during one call."""

    #: Typical PSTN termination cost, USD/minute. Overridden per deployment.
    DEFAULT_TELEPHONY_RATE = 0.014

    def __init__(self, call_id: str, *, telephony_rate_per_minute: float | None = None) -> None:
        self.call_id = call_id
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.turns: list[TurnMetrics] = []
        self.cost = CostBreakdown()
        #: Audio streamed to STT, which is what providers bill.
        self.stt_audio_s = 0.0
        self.telephony_rate = (
            telephony_rate_per_minute
            if telephony_rate_per_minute is not None
            else self.DEFAULT_TELEPHONY_RATE
        )
        #: Count of provider failovers, by modality.
        self.failovers: dict[str, int] = {}
        #: "Haan" turns closed although noise kept the voice detector on.
        self.lone_backchannels = 0
        self._current: TurnMetrics | None = None

    # -- turn lifecycle ----------------------------------------------------

    def begin_turn(self, endpoint_ms: float = 0.0) -> TurnMetrics:
        turn = TurnMetrics(turn_index=len(self.turns), endpoint_ms=endpoint_ms)
        self._current = turn
        self.turns.append(turn)
        return turn

    @property
    def current_turn(self) -> TurnMetrics | None:
        return self._current

    def end_turn(self) -> None:
        self._current = None

    def record_failover(self, modality: str) -> None:
        self.failovers[modality] = self.failovers.get(modality, 0) + 1
        if self._current:
            self._current.failed_over = True

    # -- cost --------------------------------------------------------------

    def add_llm_cost(self, usage: Usage, pricing: Pricing) -> None:
        self.cost.llm += pricing.cost(usage)
        if self._current:
            self._current.usage = self._current.usage + usage

    def add_tts_cost(self, characters: int, pricing: Pricing) -> None:
        self.cost.tts += pricing.cost(Usage(characters=characters))

    def add_stt_cost(self, audio_seconds: float, pricing: Pricing) -> None:
        self.stt_audio_s += audio_seconds
        self.cost.stt += pricing.cost(Usage(audio_seconds=audio_seconds))

    def finalise(self) -> None:
        """Close the call and bill telephony for its duration."""
        if self.ended_at is not None:
            return
        self.ended_at = time.time()
        self.cost.telephony = (self.duration_s / 60) * self.telephony_rate

    # -- summary -----------------------------------------------------------

    @property
    def duration_s(self) -> float:
        return (self.ended_at or time.time()) - self.started_at

    def _percentile(self, values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        index = min(len(ordered) - 1, int(len(ordered) * pct))
        return ordered[index]

    def summary(self) -> dict[str, Any]:
        responses = [t.response_ms for t in self.turns if t.response_ms > 0]
        ttfts = [t.llm_ttft_ms for t in self.turns if t.llm_ttft_ms > 0]
        ttfbs = [t.tts_ttfb_ms for t in self.turns if t.tts_ttfb_ms > 0]

        return {
            "call_id": self.call_id,
            "duration_s": round(self.duration_s, 2),
            "turns": len(self.turns),
            "interruptions": sum(1 for t in self.turns if t.interrupted),
            "failovers": dict(self.failovers),
            "lone_backchannels": self.lone_backchannels,
            "latency": {
                "avg_response_ms": round(statistics.fmean(responses), 1) if responses else 0.0,
                "p50_response_ms": round(self._percentile(responses, 0.50), 1),
                "p95_response_ms": round(self._percentile(responses, 0.95), 1),
                "max_response_ms": round(max(responses), 1) if responses else 0.0,
                "avg_llm_ttft_ms": round(statistics.fmean(ttfts), 1) if ttfts else 0.0,
                "avg_tts_ttfb_ms": round(statistics.fmean(ttfbs), 1) if ttfbs else 0.0,
            },
            "tokens": {
                "prompt": sum(t.usage.prompt_tokens for t in self.turns),
                "completion": sum(t.usage.completion_tokens for t in self.turns),
            },
            "stt_audio_s": round(self.stt_audio_s, 2),
            "cost": self.cost.to_dict(),
            "turn_detail": [t.to_dict() for t in self.turns],
        }
