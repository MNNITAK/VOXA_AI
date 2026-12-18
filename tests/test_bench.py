"""The benchmark gate: modelled latencies against the baseline, and that it can fail."""

from __future__ import annotations

import copy
import json

from bench.engine_latency import BASELINE, compare, modelled


def test_modelled_latency_is_within_the_baseline():
    base = json.loads(BASELINE.read_text())
    now = {"host": "any", "modelled": modelled(), "cpu": {}}
    assert compare(now, base, tolerance=0.10, cpu_tolerance=0.10) == []


def test_gate_flags_regressions_and_skips_cpu_on_other_hardware():
    base = json.loads(BASELINE.read_text())
    slow = copy.deepcopy(base)
    slow["modelled"]["voice_to_voice_ms"]["p95"] *= 1.2
    slow["cpu"]["turn_us"]["p50"] *= 1.2

    def names(now):
        found = compare(now, base, tolerance=0.10, cpu_tolerance=0.10)
        return [line.split(":")[0] for line in found]

    assert names(slow) == ["voice_to_voice_ms p95", "turn_us p50"]
    assert names({**slow, "host": "other"}) == ["voice_to_voice_ms p95"]
