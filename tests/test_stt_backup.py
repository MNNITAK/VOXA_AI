"""One STT provider: what a caller hears when it fails, and what an admin is told."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.services.credentials import stt_backup_warning
from core.config import languages
from core.config.enums import STTProviderId
from core.config.schemas import AgentConfig, ProviderChain, ProviderLink, with_stt_backup
from core.engine.apology import CANNOT_HEAR, cannot_hear
from core.engine.events import EventType
from core.providers import registry
from core.providers.base import ProviderBadRequest, ProviderError
from core.providers.chain import ProviderChainRuntime
from core.providers.registry import DictCredentialResolver, build_stt_chain
from core.providers.stt import deepgram
from core.sim import Do, HangUp, Latency, Say, ScriptedAgent, ScriptedCaller, Silence, SimCall, run_virtual, sim_agent_config
from tests.test_engine import _clean_state  # noqa: F401 - autouse fixture

SARVAM, DEEPGRAM = STTProviderId.SARVAM, STTProviderId.DEEPGRAM


def chain_of(*providers: str, **kwargs) -> ProviderChain:
    return ProviderChain(links=[ProviderLink(provider=p, **kwargs) for p in providers])


# --------------------------------------------------------------------------- #
#  During a call
# --------------------------------------------------------------------------- #


def outage(language: str = "en-IN", *, back_after_s: float | None = None, listen_s: float = 40):
    """Every STT provider there is fails after the first exchange."""
    providers = {"sim_stt", "sim_stt_backup"}

    async def fail(session, line):
        line.down.update(providers)
        line.stt.drop()
        if back_after_s is not None:
            await asyncio.sleep(back_after_s)
            line.down.difference_update(providers)

    config = sim_agent_config()
    config.language.output_language = config.language.input_language = language
    steps = [Say("Hello there."), Do(fail), Say("Can you hear me?", wait=False), Silence(listen_s), HangUp()]
    return run_virtual(SimCall(config, ScriptedAgent(["Hi.", "Yes, I can."]), ScriptedCaller(steps)).run)


@pytest.mark.parametrize("language", ["en-IN", "hi-IN", "ta-IN"])
def test_a_lost_stt_ends_the_call_with_an_apology_in_its_language(language):
    result = outage(language)
    assert (result.ended_by, result.payload["status"]) == ("agent", "failed")
    said = " ".join(result.lines("agent"))
    assert cannot_hear(language) in said and said.endswith(cannot_hear(language)[-10:])
    (ended,) = result.of_type(EventType.CALL_ENDED_BY_AGENT)
    assert ended.data["reason"] == "stt_unavailable"
    assert not result.of_type(EventType.SILENCE_TIMEOUT)
    down = result.of_type(EventType.PROVIDER_STREAM_BROKEN)[0].timestamp
    assert ended.timestamp - down < 25


def test_a_short_outage_does_not_end_the_call_or_lose_words():
    result = outage(back_after_s=4, listen_s=12)
    assert result.ended_by == "caller"
    assert "Can you hear me?" in result.lines("user")
    assert result.agent_said("Yes, I can")


PROVIDERS = {"sim_stt", "sim_stt_backup"}


def during(trouble, *, after=(), limit_s: float = 600):
    """A call in which ``trouble(session, line)`` happens after the first exchange."""
    config = sim_agent_config(max_call_duration_s=400)
    config.turn_detection.silence_timeout_ms = 60_000
    steps = [Say("Hello there."), Do(trouble), *after, HangUp()]
    brain = ScriptedAgent(["Hi."] + ["I see."] * 40)
    return run_virtual(SimCall(config, brain, ScriptedCaller(steps)).run, limit_s=limit_s)


def gave_up_after(result) -> float:
    """From the moment transcription broke to the end of the call."""
    (ended,) = result.of_type(EventType.CALL_ENDED_BY_AGENT)
    assert ended.data["reason"] == "stt_unavailable" and result.payload["status"] == "failed"
    assert cannot_hear("en-IN")[-20:] in " ".join(result.lines("agent"))
    return ended.timestamp - result.of_type(EventType.PROVIDER_STREAM_BROKEN)[0].timestamp


@pytest.mark.parametrize("outage_s", [2, 4, 6, 7])
@pytest.mark.parametrize("connect_s", [1.0, 2.0])
def test_a_reconnection_on_its_way_is_waited_for(outage_s, connect_s):
    async def trouble(session, line):
        line.latency.stt_connect_s = connect_s
        line.down.update(PROVIDERS)
        line.stt.drop()
        await asyncio.sleep(outage_s)
        line.down.clear()

    result = during(trouble, after=[Silence(6), Say("Are you there?"), Silence(5)])
    assert result.ended_by == "caller"
    assert "Are you there?" in result.lines("user")


@pytest.mark.parametrize("every_s", [2.0, 3.0, 4.5])
def test_a_stream_that_drops_but_transcribes_keeps_the_call(every_s):
    async def trouble(session, line):
        line.latency.stt_connect_s = 0.3

        async def drops():
            while True:
                await asyncio.sleep(every_s)
                if line.stt and not line.stt.closed:
                    line.stt.drop()

        dropping = asyncio.create_task(drops())
        for _ in range(12):
            await line.say("Yes, go on please.")
            await asyncio.sleep(3)
        dropping.cancel()

    result = during(trouble, after=[Silence(3)])
    assert result.ended_by == "caller" and len(result.lines("user")) >= 8


def test_without_audio_it_keeps_reconnecting_and_does_not_hang_up():
    """On hold, or muted, just after a stream dropped young."""
    tried = []

    async def trouble(session, line):
        push, opening = session.push_audio, session._open_stt

        async def muted(*_args, **_kwargs):
            pass

        async def open_stt(*args, **kwargs):
            tried.append(asyncio.get_running_loop().time())
            return await opening(*args, **kwargs)

        session._open_stt = open_stt
        line.stt.drop()
        await asyncio.sleep(1)
        line.down.update(PROVIDERS)
        if line.stt and not line.stt.closed:
            line.stt.drop()
        session.push_audio = muted
        await asyncio.sleep(20)
        assert len(tried) >= 6 and max(b - a for a, b in zip(tried, tried[1:])) < 3.5
        line.down.clear()
        await asyncio.sleep(4)
        assert session._stt_stream is not None
        session.push_audio = push

    result = during(trouble, after=[Say("I am back."), Silence(4)])
    assert result.ended_by == "caller" and "I am back." in result.lines("user")


def test_pin_entry_is_not_cut_short():
    async def trouble(session, line):
        session.set_pin_capture(True)
        line.down.update(PROVIDERS)
        line.stt.drop()
        for _ in range(15):
            await asyncio.sleep(2)
            session.note_keypress()
        assert session.state.value == "listening"
        session.set_pin_capture(False)

    assert gave_up_after(during(trouble, after=[Silence(60)])) > 30


@pytest.mark.parametrize("connect_s", [0.0, 60.0])
def test_a_dead_provider_ends_the_call_in_bounded_time(connect_s):
    """Refusing at once, or never finishing a connection."""

    async def trouble(session, line):
        line.latency.stt_connect_s = connect_s
        if not connect_s:
            line.down.update(PROVIDERS)
        line.stt.drop()

    result = during(trouble, after=[Silence(120)])
    speaking = len(cannot_hear("en-IN").split()) * 0.32
    assert 8 <= gave_up_after(result) <= 14 + speaking + 1


@pytest.mark.parametrize("life_s", [0.0, 2.0, 4.5, 7.0])
def test_flapping_without_a_word_ends_the_call(life_s):
    async def trouble(session, line):
        async def drops():
            while True:
                await asyncio.sleep(0.02)
                if line.stt and not line.stt.closed:
                    await asyncio.sleep(life_s)
                    line.stt.drop()

        async def talks():  # and no transcript ever comes of it
            while True:
                line.speaking = not line.speaking
                await asyncio.sleep(1.5)

        session.troubles = [asyncio.create_task(drops()), asyncio.create_task(talks())]

    assert gave_up_after(during(trouble, after=[Silence(200)])) < 40


def test_a_silent_caller_loses_nothing_when_streams_drop():
    async def trouble(session, line):
        for _ in range(4):
            line.stt.drop()
            await asyncio.sleep(12)

    result = during(trouble, after=[Say("Are you there?"), Silence(4)])
    assert result.ended_by == "caller" and "Are you there?" in result.lines("user")


def test_a_hanging_first_connection_ends_in_bounded_time():
    call = SimCall(
        sim_agent_config(), ScriptedAgent([]), ScriptedCaller([Silence(120)]), latency=Latency(stt_connect_s=60)
    )
    result = run_virtual(call.run)
    assert result.payload["status"] == "failed" and result.agent_said("can't hear you")
    assert result.duration_s < 22


def test_every_spoken_indian_language_has_its_own_apology():
    for code in languages.INDIAN_LANGUAGE_CODES:
        spec = languages.get(languages.spoken_language(code))
        assert cannot_hear(code) == CANNOT_HEAR[spec.base]
    assert len(set(CANNOT_HEAR.values())) == len(CANNOT_HEAR)


# --------------------------------------------------------------------------- #
#  The chain
# --------------------------------------------------------------------------- #


def test_a_backup_without_a_key_is_not_in_the_chain():
    """Pinned to it, the chain never went back to the provider that works."""
    runtime = build_stt_chain(chain_of(SARVAM, DEEPGRAM), DictCredentialResolver({"sarvam": "k"}))
    runtime.advance()
    assert runtime.active_provider == SARVAM
    both = DictCredentialResolver({"sarvam": "k", "deepgram": "k"})
    runtime = build_stt_chain(chain_of(SARVAM, DEEPGRAM), both)
    runtime.advance()
    assert runtime.active_provider == DEEPGRAM


async def test_the_only_provider_is_tried_even_with_its_breaker_open():
    async def op(_provider, _link):
        if not working:
            raise ProviderError("down")
        return "up"

    working = False
    chain = chain_of("fake_stt", max_retries=0)
    runtime = ProviderChainRuntime(chain, registry.Modality.STT, lambda link: object())
    for _ in range(4):
        with pytest.raises(ProviderError):
            await runtime.execute(op)
    working = True
    assert (await runtime.execute(op)).value == "up"


def agent(*providers: str, language: str = "en-IN") -> AgentConfig:
    config = AgentConfig(name="a", stt=chain_of(*providers))
    config.language.input_language = language
    return config


def test_a_single_provider_gets_deepgram_behind_it():
    original = agent(SARVAM)
    assert [link.provider for link in with_stt_backup(original).stt.links] == [SARVAM, DEEPGRAM]
    assert [link.provider for link in original.stt.links] == [SARVAM]
    for config in (agent(SARVAM, "assemblyai"), agent(DEEPGRAM), agent(SARVAM, language="gu-IN")):
        assert with_stt_backup(config) is config
    off = agent(SARVAM, DEEPGRAM)
    off.stt.links[1].enabled = False
    assert with_stt_backup(off) is off


# --------------------------------------------------------------------------- #
#  Deepgram as the backup of an agent that detects the language
# --------------------------------------------------------------------------- #


async def opened(monkeypatch, language: str, model: str = "nova-3"):
    urls = []

    class Socket:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def close(self):
            self.closed = True

        async def send_str(self, _):
            pass

    provider = deepgram.DeepgramSTT(credential="k", model=model)

    async def connect(url, **_):
        urls.append(url)
        return Socket()

    monkeypatch.setattr(provider._http, "ws_connect", connect)
    stream = await provider.start_stream(
        language=language, detect_language=True, candidates=list(languages.INDIAN_LANGUAGE_CODES)
    )
    await stream.stop_stream()
    return stream, parse_qs(urlsplit(urls[0]).query)


@pytest.mark.parametrize("language", ["en-IN", "hi-IN"])
async def test_deepgram_follows_hindi_and_english_on_a_stream(monkeypatch, language):
    stream, query = await opened(monkeypatch, language)
    assert query["language"] == ["multi"] and query["language_hint"] == ["en", "hi"]
    # Deepgram rejects or ignores this one on a stream.
    assert "detect_language" not in query
    stream._handle({
        "type": "Results", "is_final": True,
        "channel": {"alternatives": [{"transcript": "yes haan", "languages": ["en", "hi"]}]},
    })
    queued = [stream._queue.get_nowait() for _ in range(stream._queue.qsize())]
    assert queued[-1].language == "en-IN"


async def test_deepgram_is_given_any_other_language_it_hears(monkeypatch):
    _, query = await opened(monkeypatch, "ta-IN")
    assert query["language"] == ["ta"]
    _, query = await opened(monkeypatch, "hi-IN", model="nova-2")
    assert query["language"] == ["hi"]
    with pytest.raises(ProviderBadRequest, match="Gujarati"):
        await opened(monkeypatch, "gu-IN")


# --------------------------------------------------------------------------- #
#  What an admin sees
# --------------------------------------------------------------------------- #


def test_the_warning_says_why_there_is_no_backup():
    both = {"sarvam", "deepgram"}
    assert stt_backup_warning(agent(SARVAM), both) is None
    off = agent(SARVAM, DEEPGRAM)
    off.stt.links[1].enabled = False
    cases = {
        "stt_backup_needs_key": (agent(SARVAM, DEEPGRAM), {"sarvam"}),
        "stt_backup_not_for_language": (agent(SARVAM, language="gu-IN"), both),
        "stt_backup_off": (off, both),
        "stt_no_key": (agent(SARVAM), set()),
    }
    for code, (config, usable) in cases.items():
        assert stt_backup_warning(config, usable)["code"] == code
    for language in ("en", "hi"):
        path = Path(__file__).parents[1] / f"dashboard/messages/{language}.json"
        assert set(json.loads(path.read_text())["warnings"]) == {"title", "unknown", *cases}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_dashboard_survives_missing_and_unknown_warnings():
    script = """
      import { warningTexts } from "./dashboard/lib/warnings.ts";
      const t = (key, values) => `${key}:${values.provider}`;
      const off = { code: "stt_backup_off", provider: "Sarvam AI", language: "Hindi" };
      console.log(JSON.stringify([
        undefined, null, [], [off], [{ code: "new" }, { code: "title" }], ["an old sentence"],
      ].map((warnings) => warningTexts(t, warnings))));
    """
    run = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", script],
        cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=60,
    )
    if "bad option" in run.stderr:
        pytest.skip("node is too old to run TypeScript")
    assert json.loads(run.stdout) == [[], [], [], ["stt_backup_off:Sarvam AI"], ["unknown:"], ["unknown:"]], run.stderr
