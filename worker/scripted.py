"""A call that only speaks a script: the verification call (ARCHITECTURE §11.1).

No engine: nothing listens, nothing thinks and nothing is sent to the live
monitor, so the code goes to the voice provider and the phone and nowhere else.
Neither a log line nor a report may quote a line of the script or an error of
the voice provider, which can repeat what it was asked to say.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from livekit import rtc

from core.briefs.plan import CallPlan
from core.briefs.script import STOP_KEY, CannotOpen, Script, unseal
from core.config.enums import CallStatus, Modality
from core.config.schemas import AgentConfig
from core.engine.audio import FrameSlicer, convert
from core.providers import registry
from core.providers.base import AudioFormat, VoiceSettings
from worker.bridge import ControlPlaneClient
from worker.compliance import report_disclosure
from worker.delivery import Delivery
from worker.line import Line

logger = logging.getLogger(__name__)

FRAME_MS = 10
#: Between two lines, and before the first: people say "hello" first.
PAUSE_S = 0.7
#: For a key pressed after the last line.
LINGER_S = 3.0
#: For one line from one provider.
RENDER_S = 15.0


class CannotSpeak(Exception):
    """No voice provider rendered the script. Says nothing else on purpose."""


class _Voice:
    """Text to sound, from the first provider that manages it."""

    def __init__(self, config: AgentConfig, credentials: Any, language: str) -> None:
        self.settings = VoiceSettings.from_config(config.voice)
        self.format = AudioFormat(sample_rate=self.settings.sample_rate, encoding="pcm_s16le")
        self.language = language
        self.cost = 0.0
        self.served_by: str | None = None
        links = registry.build_tts_chain(config.tts, credentials).chain.enabled_links()
        # Not the chain itself: it logs and keeps what a provider says went wrong.
        self._providers = [registry.build(Modality.TTS, link, credentials) for link in links]

    async def render(self, text: str) -> bytes:
        for provider in self._providers:
            try:
                sound = await asyncio.wait_for(
                    provider.synthesize(text, voice=self.settings, language=self.language), RENDER_S
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("voice provider %s failed: %s", provider.id, type(exc).__name__)
                continue
            if sound.data:
                self.served_by = provider.id
                self.cost += (provider.info.pricing_for(provider.model).per_1k_characters or 0) * len(text) / 1000
                return convert(sound.data, sound.fmt, self.format)
        raise CannotSpeak("the script could not be spoken")

    async def aclose(self) -> None:
        await asyncio.gather(*(p.aclose() for p in self._providers), return_exceptions=True)


class _Speaker:
    """Plays sound into the room."""

    def __init__(self, rate: int) -> None:
        self._rate = rate
        self._source = rtc.AudioSource(rate, 1)

    async def publish(self, room: rtc.Room) -> None:
        track = rtc.LocalAudioTrack.create_audio_track("agent-voice", self._source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )

    async def play(self, sound: bytes) -> None:
        """Returns once it was played."""
        size = self._rate * FRAME_MS // 1000 * 2
        for data in FrameSlicer(size).push(sound + bytes(-len(sound) % size)):
            await self._source.capture_frame(
                rtc.AudioFrame(data=data, sample_rate=self._rate, num_channels=1, samples_per_channel=len(data) // 2)
            )
        await self._source.wait_for_playout()

    def silence(self) -> None:
        self._source.clear_queue()

    async def aclose(self) -> None:
        with contextlib.suppress(Exception):
            await self._source.aclose()


async def run(
    room: rtc.Room,
    plan: CallPlan,
    call_token: str,
    config: AgentConfig,
    credentials: Any,
    *,
    client: ControlPlaneClient,
    delivery: Delivery,
    service_token: str | None,
    hang_up: Callable[[], Awaitable[None]],
) -> None:
    """One call, from the ringing phone to the report."""
    call_id = plan.call_id
    line = Line(room, delivery, call_id, call_token, dialled=True)
    line.start()
    stopped, gone = asyncio.Event(), asyncio.Event()

    def on_key(event: rtc.SipDTMF) -> None:
        if event.digit == STOP_KEY and line.answered_at is not None:
            stopped.set()

    room.on("sip_dtmf_received", on_key)
    room.on("participant_disconnected", lambda _: gone.set())
    room.on("disconnected", lambda *_: gone.set())

    status, error = CallStatus.COMPLETED, None
    voice: _Voice | None = None
    speaker: _Speaker | None = None
    told: list[asyncio.Task[None]] = []

    def report() -> dict[str, Any]:
        ended_at = time.time()
        cost = voice.cost if voice else 0.0
        return {
            "status": status, "error": error, "answered_at": line.answered_at, "ended_at": ended_at,
            "stop_calls": stopped.is_set(),
            "metrics": {
                "duration_s": ended_at - (line.answered_at or ended_at), "cost": {"total": cost, "tts": cost},
                "providers": {"tts": voice.served_by if voice else None},
            },
        }

    async def speak(script: Script, sounds: list[bytes]) -> None:
        for number, sound in enumerate(sounds):
            await asyncio.sleep(PAUSE_S)
            await speaker.play(sound)
            if number == 0:
                told.append(asyncio.create_task(report_disclosure(client, call_id, call_token)))
        await asyncio.sleep(LINGER_S)

    try:
        script = unseal(plan.script_ciphertext, service_token)
        voice = _Voice(config, credentials, script.language)
        # While it rings, so that nobody picks up to silence; and if this fails, nobody has to.
        sounds = await asyncio.gather(*(voice.render(text) for text in script.lines))
        speaker = _Speaker(voice.settings.sample_rate)
        await speaker.publish(room)
        if await _first(line.wait_answered(), line.wait_unanswered()) == 0:
            logger.info("call %s: answered, speaking the script", call_id)
            await _first(speak(script, sounds), stopped.wait(), gone.wait(), timeout=plan.max_duration_s)
            if stopped.is_set():
                # On disk before anything else: they were promised that this works.
                delivery.hold(call_id, call_token, "ended", report())
                speaker.silence()
                logger.info("call %s: they want no more calls", call_id)
                if not gone.is_set():
                    with contextlib.suppress(CannotSpeak):
                        await _first(speaker.play(await voice.render(script.stopped)), gone.wait(), timeout=RENDER_S)
    except (CannotOpen, CannotSpeak, LookupError) as exc:
        status, error = CallStatus.FAILED, str(exc)
        logger.error("call %s: %s", call_id, exc)
    except Exception as exc:  # noqa: BLE001 - what it says may quote the script
        status, error = CallStatus.FAILED, f"the script stopped: {type(exc).__name__}"
        logger.error("call %s: %s", call_id, error)

    not_answered = line.failure is not None
    final = report()
    if not_answered:
        line.hold_not_answered()
    else:
        delivery.hold(call_id, call_token, "ended", final)
    await hang_up()
    if told:
        await asyncio.wait(told, timeout=5)
    if not_answered:
        await line.report_not_answered()
    else:
        await delivery.send(call_id, call_token, "ended", final)
    for task in told:
        task.cancel()
    for closing in (speaker, voice, line):
        if closing is not None:
            await closing.aclose()


async def _first(*waits: Awaitable[Any], timeout: float | None = None) -> int | None:
    """Wait until one is done and stop the others. Its place, or None after ``timeout``."""
    tasks = [asyncio.ensure_future(wait) for wait in waits]
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for place, task in enumerate(tasks):
        if task in done:
            task.result()
            return place
    return None


__all__ = ["run"]
