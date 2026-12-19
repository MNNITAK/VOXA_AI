"""One STT provider: what a caller hears when it fails, and what an admin is told."""

from __future__ import annotations

import asyncio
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
from core.sim import Do, HangUp, Say, ScriptedAgent, ScriptedCaller, Silence, SimCall, run_virtual, sim_agent_config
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
    assert "Yes, I can." in result.lines("agent")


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


def test_the_warning_names_what_to_do():
    assert stt_backup_warning(agent(SARVAM), {"sarvam", "deepgram"}) is None
    assert "Add a working Deepgram key" in stt_backup_warning(agent(SARVAM, DEEPGRAM), {"sarvam"})
    assert "does not cover Gujarati" in stt_backup_warning(agent(SARVAM, language="gu-IN"), {"sarvam", "deepgram"})
    assert "Calls cannot run" in stt_backup_warning(agent(SARVAM), set())
    off = agent(SARVAM, DEEPGRAM)
    off.stt.links[1].enabled = False
    assert "switched off" in stt_backup_warning(off, {"sarvam", "deepgram"})
