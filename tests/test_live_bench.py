"""The benchmark that can spend money: when it refuses, what it measures, what it never shows."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bench import fake_providers, live_latency, worker_load
from bench.live_latency import Budget, OverBudget, Refused, bench_config, check_plan, exchange_usd
from core.providers.registry import DictCredentialResolver
from tests.test_engine import _clean_state  # noqa: F401 - autouse fixture

KEYS = {"SARVAM_API_KEY": "sk-sarvam-secret", "GROQ_API_KEY": "sk-groq-secret"}


@pytest.fixture
def no_network(monkeypatch):
    """Any connection fails the test: a refusal must come first."""

    async def refuse(self):
        raise AssertionError("contacted a provider")

    monkeypatch.setattr("core.providers.http.HTTPClient.session", refuse)
    for name in ("SARVAM_API_KEY", "GROQ_API_KEY", "DEEPGRAM_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "argv, why",
    [
        ([], "pass --real-providers"),
        (["--max-usd", "1"], "pass --real-providers"),
        (["--real-providers"], "needs --max-usd"),
        (["--real-providers", "--max-usd", "0"], "needs --max-usd"),
        (["--real-providers", "--max-usd", "nan"], "needs --max-usd"),
        (["--real-providers", "--max-usd", "1000"], "at most 10"),
        (["--real-providers", "--max-usd", "0.0001"], "does not cover one exchange"),
        (["--fake", "--turns", "0"], "--turns"),
    ],
)
def test_it_does_not_start_without_a_flag_and_a_cap(argv, why, no_network, monkeypatch, capsys):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    assert live_latency.main(argv) == 2
    printed = capsys.readouterr()
    assert why in printed.err
    assert not any(secret in printed.out + printed.err for secret in KEYS.values())


def test_it_does_not_start_without_keys(no_network, capsys):
    assert live_latency.main(["--real-providers", "--max-usd", "1"]) == 2
    assert "no stt key found for: deepgram, sarvam" in capsys.readouterr().err


def test_a_provider_without_a_price_is_refused(monkeypatch):
    from core.providers.llm.groq import GroqLLM

    monkeypatch.setitem(GroqLLM.info.pricing, "default", type(GroqLLM.info.pricing["default"])())
    with pytest.raises(Refused, match="no price is known for groq"):
        check_plan(bench_config(), DictCredentialResolver(fake_providers.KEYS), [1], 1, 1.0)


def test_money_is_set_aside_before_it_is_spent():
    budget = Budget(1.0)
    with budget.reserve(0.6):
        with pytest.raises(OverBudget), budget.reserve(0.6):
            pass
        budget.spent_usd += 0.1
    with budget.reserve(0.6):
        pass


async def measured(levels, turns, cap=1.0):
    server, base = await fake_providers.serve()
    try:
        with fake_providers.redirected(base):
            keys = DictCredentialResolver(fake_providers.KEYS)
            return await live_latency.measure(bench_config(), keys, levels, turns, Budget(cap))
    finally:
        await server.cleanup()


async def test_every_stage_is_measured_for_calls_at_once():
    result = await measured([1, 3], 1)
    one, three = result["levels"]
    assert [one["calls"], three["calls"]] == [1, 3]
    for level in (one, three):
        stages = level["stages"]
        assert level["failed"] == 0 and not level["stopped_by_cap"]
        assert {s["n"] for s in stages.values()} == {level["calls"]}
        # The fake's own delays are the floor of each.
        assert stages["stt_final"]["p50"] >= 750
        assert stages["llm_first_token"]["p50"] >= 140
        assert stages["first_audio"]["p50"] >= 290
        assert stages["turn_total"]["p50"] > stages["stt_final"]["p50"]
    assert 0.75 <= result["stt_lag_s"]["measured_max"] < 1.5
    assert 0 < result["spent_usd"] < 1


async def test_it_stops_at_the_cap():
    config = bench_config()
    cap = live_latency.preparation_usd(config) + 1.2 * exchange_usd(config)
    result = await measured([2], 3, cap=cap)
    assert result["levels"][0]["stopped_by_cap"]
    assert 0 < result["spent_usd"] <= cap


def test_the_release_gate_compares_first_audio():
    def result(*p95s):
        return {"levels": [{"calls": n, "stages": {"first_audio": {"p95": v}}} for n, v in enumerate(p95s, 1)]}

    assert live_latency.slower_than(result(1000), result(1000, 1099)) == []
    assert len(live_latency.slower_than(result(1000), result(1000, 1101))) == 1
    assert len(live_latency.slower_than(result(1000), result(None))) == 1


def test_keys_are_removed_from_logs():
    redact = live_latency._Redact(["sk-secret"])
    record = logging.LogRecord("x", logging.ERROR, "f", 1, "rejected key %s", ("sk-secret",), None)
    redact.filter(record)
    assert record.getMessage() == "rejected key ***"


def test_it_has_no_way_to_place_a_call():
    code = (
        "import sys, bench.live_latency; "
        "print([m for m in sys.modules if m.split('.')[0] in ('livekit', 'control_plane', 'worker')])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        cwd=Path(__file__).parents[1], env={**os.environ},
    )
    assert out.stdout.strip() == "[]"


def test_the_load_test_stays_on_this_machine(capsys):
    with pytest.raises(SystemExit):
        worker_load.main(["--livekit", "wss://example.livekit.cloud"])
    assert "on this machine" in capsys.readouterr().err


def test_the_load_test_reports_cpu_and_memory():
    out = subprocess.run(
        [sys.executable, "-m", "bench.worker_load", "--calls", "2", "--seconds", "6"],
        capture_output=True, text=True, check=True, cwd=Path(__file__).parents[1], timeout=90,
    )
    result = json.loads(out.stdout)
    (level,) = result["levels"]
    assert level["cpu_percent_per_call"] > 0
    assert level["memory_mb_per_call"] > 50 and result["idle_process_mb"] > 50
