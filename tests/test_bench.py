"""The benchmark gate: modelled latencies against the baseline, and that it can fail."""

from __future__ import annotations

import copy
import json

from bench.engine_latency import BASELINE, check_cpu, check_modelled, modelled

BASE = json.loads(BASELINE.read_text())


def test_modelled_latency_is_within_the_baseline():
    assert check_modelled({"modelled": modelled()}, BASE) == []


def test_one_frame_passes_and_thirty_ms_does_not():
    for extra, failures in ((20, 0), (30, 1)):
        now = copy.deepcopy(BASE)
        now["modelled"]["voice_to_voice_ms"]["p95"] += extra
        assert len(check_modelled(now, BASE)) == failures


def test_a_real_thirty_ms_wait_is_caught(monkeypatch):
    """The same regression injected into the engine rather than into the numbers."""
    import asyncio

    from core.engine.session import VoiceSession

    respond = VoiceSession._run_response

    async def slower(self, generation, turn):
        await asyncio.sleep(0.03)
        await respond(self, generation, turn)

    monkeypatch.setattr(VoiceSession, "_run_response", slower)
    assert any("commit_to_audio_ms" in line for line in check_modelled({"modelled": modelled()}, BASE))


def test_cpu_tolerates_noise_and_refuses_a_foreign_baseline():
    now = copy.deepcopy(BASE)
    now["cpu"]["turn_us"]["p50"] *= 1.2
    assert check_cpu(now, BASE) == []
    now["cpu"]["turn_us"]["p50"] *= 1.2
    assert len(check_cpu(now, BASE)) == 1
    assert "record it in this job" in check_cpu({**now, "host": "other"}, BASE)[0]
