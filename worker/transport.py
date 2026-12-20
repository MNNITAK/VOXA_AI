"""LiveKit media transport.

Bridges LiveKit's WebRTC/SIP audio to the engine and back. This is the only
file in the project that knows LiveKit exists - the engine sees plain PCM in and
plain PCM out, so replacing the media layer means rewriting this file and
nothing else.

The subtle part is **output pacing**. It is tempting to hand LiveKit every byte
of synthesised audio as soon as TTS produces it and let its own jitter buffer
play it at real time. That works right up until someone interrupts: the engine
stops generating and clears its buffer, but several seconds of speech are
already queued *inside* LiveKit and keep playing over the caller. So the pump
below deliberately keeps LiveKit's queue shallow (:data:`TARGET_QUEUE_MS`) and
flushes it explicitly on barge-in.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from livekit import api, rtc

from core.engine.audio import FrameSlicer, convert
from core.engine.events import EventType
from core.engine.session import VoiceSession
from core.providers.base import AudioFormat

logger = logging.getLogger(__name__)

#: Engine input rate. LiveKit resamples for us on the way in.
INPUT_RATE = 16_000
#: Rate we publish at when the agent does not say otherwise. Matches the
#: default TTS output, avoiding a resample.
#:
#: The *actual* rate comes from the session, because `voice.sample_rate` is
#: configurable per agent (8-48 kHz). Publishing a fixed 24 kHz while the engine
#: rendered at some other rate does not resample anything - it just mislabels
#: the samples, so the whole call plays back at the wrong speed and tears.
OUTPUT_RATE = 24_000
#: Frame duration we hand to LiveKit.
FRAME_MS = 10.0

#: How much audio we allow to sit inside LiveKit's queue.
#:
#: This is a jitter buffer, and it was originally too shallow. At 120 ms a
#: provider that delivers audio in bursts - or a moment of GC or scheduler
#: delay - could drain it before the next chunk arrived, which the caller hears
#: as a stutter mid-sentence.
#:
#: Going deeper costs nothing on barge-in: `_flush_output` calls
#: `clear_queue()`, so whatever is buffered is discarded instantly rather than
#: played out. The only real cost is that `played_ms` counts bytes handed to
#: LiveKit rather than bytes actually heard, so the interruption point is
#: estimated slightly late - a fair trade against audible stutter.
TARGET_QUEUE_MS = 320.0


class LiveKitTransport:
    """Pumps audio between a LiveKit room and a :class:`VoiceSession`."""

    def __init__(
        self,
        room: rtc.Room,
        session: VoiceSession,
        *,
        lkapi: api.LiveKitAPI | None = None,
        participant_identity: str | None = None,
    ) -> None:
        self.room = room
        self.session = session
        self._api = lkapi
        self.participant_identity = participant_identity

        self.output_format = session.output_format or AudioFormat(
            sample_rate=OUTPUT_RATE, encoding="pcm_s16le"
        )
        self._frame_bytes = int(self.output_format.bytes_per_second * FRAME_MS / 1000)
        self._slicer = FrameSlicer(self._frame_bytes)

        self._source: rtc.AudioSource | None = None
        self._track: rtc.LocalAudioTrack | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._closed = False
        self._caller_left = asyncio.Event()
        #: Asks the control plane about a transfer. Set by ``worker.compliance``.
        self.approve_transfer: Callable[[str], Awaitable[dict[str, Any]]] | None = None
        #: Reports an approved transfer that failed: the audit id and the error.
        self.transfer_failed: Callable[[int, str], Awaitable[None]] | None = None
        #: The last ``sip.callStatus`` seen, for the log when nobody answers.
        self.sip_status: str | None = None

    # ------------------------------------------------------------------ #
    #  Setup
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Publish the agent's audio track and start pumping both directions."""
        self._source = rtc.AudioSource(self.output_format.sample_rate, 1)
        self._track = rtc.LocalAudioTrack.create_audio_track("agent-voice", self._source)

        await self.room.local_participant.publish_track(
            self._track,
            rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
        )
        logger.info("call %s: published agent audio track", self.session.call_id)

        # Flushing LiveKit's own queue is what makes barge-in feel instant.
        self.session.events.subscribe(
            EventType.USER_INTERRUPTED_AGENT, lambda _: self._flush_output()
        )
        self.session.events.subscribe(
            EventType.AGENT_SPEECH_TRUNCATED, lambda _: self._flush_output()
        )

        self.room.on("track_subscribed", self._on_track_subscribed)
        self.room.on("participant_disconnected", self._on_participant_disconnected)
        self.room.on("participant_connected", self._check_answered)
        self.room.on(
            "participant_attributes_changed",
            lambda _changed, participant: self._check_answered(participant),
        )

        self.room.on("sip_dtmf_received", self._on_dtmf)

        # A caller may already be in the room, or even have answered, before we
        # subscribed. Nothing is awaited between subscribing and this loop, so
        # no change can fall between the two.
        for participant in self.room.remote_participants.values():
            self._check_answered(participant)
            for publication in participant.track_publications.values():
                if publication.track and publication.kind == rtc.TrackKind.KIND_AUDIO:
                    self._start_input(publication.track, participant)

        self._tasks.append(asyncio.create_task(self._output_pump(), name="lk-output"))

    def _check_answered(self, participant: rtc.RemoteParticipant) -> None:
        """Start the conversation once the SIP leg is answered.

        LiveKit adds the callee to the room while the phone still rings, and
        moves ``sip.callStatus`` from ``dialing`` to ``active``. Audio is no
        sign of an answer: the ringback tone arrives as audio too. (On calls we
        did not dial, the session takes the first audio as the answer itself.)
        """
        status = participant.attributes.get("sip.callStatus")
        if status:
            self.sip_status = status
            # Known from here on, so that a callee who declines, and never sends
            # audio, is still noticed leaving.
            if self.participant_identity is None:
                self.participant_identity = participant.identity
        if status == "active":
            self.session.mark_answered()

    def _on_dtmf(self, event: rtc.SipDTMF) -> None:
        """Any key shows that the caller is there. Which one is not our business."""
        sender = event.participant.identity if event.participant else None
        if sender is None or sender == self.participant_identity:
            self.session.note_keypress()

    # ------------------------------------------------------------------ #
    #  Input: caller → engine
    # ------------------------------------------------------------------ #

    def _on_track_subscribed(
        self,
        track: rtc.Track,
        publication: rtc.RemoteTrackPublication,
        participant: rtc.RemoteParticipant,
    ) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            self._start_input(track, participant)

    def _start_input(self, track: rtc.Track, participant: rtc.RemoteParticipant) -> None:
        if self.participant_identity is None:
            self.participant_identity = participant.identity
        logger.info(
            "call %s: receiving audio from %s", self.session.call_id, participant.identity
        )
        self._tasks.append(
            asyncio.create_task(self._input_pump(track), name="lk-input")
        )

    async def _input_pump(self, track: rtc.Track) -> None:
        """Feed caller audio into the engine.

        LiveKit resamples to ``INPUT_RATE`` for us, so no conversion is needed
        on this side.
        """
        stream = rtc.AudioStream(track, sample_rate=INPUT_RATE, num_channels=1)
        try:
            async for event in stream:
                if self._closed:
                    break
                frame = event.frame
                await self.session.push_audio(
                    bytes(frame.data), sample_rate=frame.sample_rate
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("call %s: input pump failed", self.session.call_id)
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    # ------------------------------------------------------------------ #
    #  Output: engine → caller
    # ------------------------------------------------------------------ #

    async def _output_pump(self) -> None:
        """Feed synthesised audio to LiveKit, keeping its queue shallow."""
        source = self._source
        assert source is not None
        idle_sleep = FRAME_MS / 1000

        try:
            while not self._closed:
                # Back off while LiveKit still has plenty buffered - this cap is
                # what bounds barge-in latency.
                if source.queued_duration * 1000 >= TARGET_QUEUE_MS:
                    await asyncio.sleep(idle_sleep)
                    continue

                chunk = self.session.read_audio_nowait(self._frame_bytes)
                if not chunk:
                    await asyncio.sleep(idle_sleep)
                    continue

                for frame_bytes in self._slicer.push(chunk):
                    await source.capture_frame(self._to_frame(frame_bytes))

        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("call %s: output pump failed", self.session.call_id)

    def _to_frame(self, data: bytes) -> rtc.AudioFrame:
        return rtc.AudioFrame(
            data=data,
            sample_rate=self.output_format.sample_rate,
            num_channels=1,
            samples_per_channel=len(data) // 2,
        )

    def _flush_output(self) -> None:
        """Drop audio already inside LiveKit so the agent stops immediately."""
        self._slicer.reset()
        if self._source is not None:
            with contextlib.suppress(Exception):
                self._source.clear_queue()

    # ------------------------------------------------------------------ #
    #  Call control (satisfies core.engine.tools.CallControl)
    # ------------------------------------------------------------------ #

    async def transfer(self, destination: str) -> bool:
        """Hand the caller to a human, if the control plane allows it."""
        return await self.transfer_with_approval(destination)

    async def transfer_with_approval(self, label: str) -> bool:
        """The only way to a SIP REFER (§6.6). No approval, no transfer.

        The number comes back with the approval and goes to the carrier only:
        not to the model, the events or the logs.
        """
        call_id = self.session.call_id
        if self._api is None or self.approve_transfer is None or not self.participant_identity:
            logger.error("call %s: transfer requested, but this call cannot be transferred", call_id)
            return False
        try:
            approval = await self.approve_transfer(label)
        except Exception as exc:  # noqa: BLE001
            logger.error("call %s: transfer not approved: %s", call_id, exc)
            return False
        number = approval.get("destination_e164")
        audit_id = approval.get("audit_id")
        if approval.get("allowed") is not True or not number or audit_id is None:
            logger.warning("call %s: transfer refused: %s", call_id, approval.get("reasons"))
            return False

        try:
            await self._api.sip.transfer_sip_participant(
                api.TransferSIPParticipantRequest(
                    room_name=self.room.name,
                    participant_identity=self.participant_identity,
                    transfer_to=_sip_uri(number),
                    # Dialtone would play over the agent's "connecting you now".
                    play_dialtone=False,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("call %s: transfer %s failed: %s", call_id, audit_id, type(exc).__name__)
            if self.transfer_failed is not None:
                await self.transfer_failed(audit_id, type(exc).__name__)
            return False
        logger.info("call %s: transferred (audit %s)", call_id, audit_id)
        return True

    async def hangup(self) -> None:
        with contextlib.suppress(Exception):
            await self.room.disconnect()

    # ------------------------------------------------------------------ #
    #  Lifecycle
    # ------------------------------------------------------------------ #

    def _on_participant_disconnected(self, participant: rtc.RemoteParticipant) -> None:
        if participant.identity == self.participant_identity:
            logger.info("call %s: caller hung up", self.session.call_id)
            self.session.mark_caller_gone()
            self._caller_left.set()

    async def wait_for_caller_hangup(self) -> None:
        await self._caller_left.wait()

    @property
    def caller_gone(self) -> bool:
        return self._caller_left.is_set()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True

        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

        if self._source is not None:
            with contextlib.suppress(Exception):
                await self._source.aclose()
        self._source = None
        self._track = None


def _sip_uri(destination: str) -> str:
    """Normalise a transfer target into something the trunk accepts.

    Operators type bare numbers; SIP needs a URI. A number with no domain
    becomes a ``tel:`` URI, which every trunk we have tested routes correctly.
    """
    from core.config.settings import get_settings

    target = destination.strip()
    if target.startswith(("sip:", "sips:", "tel:")):
        return target
    if "@" in target:
        return f"sip:{target}"

    domain = get_settings().sip_domain
    return f"sip:{target}@{domain}" if domain else f"tel:{target}"
