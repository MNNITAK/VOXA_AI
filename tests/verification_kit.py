"""A phone that answers the verification call, with the real worker at the other end."""

from __future__ import annotations

import asyncio
import itertools
import re
from types import SimpleNamespace

from httpx import ASGITransport

from control_plane.main import app
from control_plane.verification import script
from core.providers.base import AudioChunk, AudioFormat, Pricing, ProviderError
from tests.connector_kit import SERVICE
from tests.fakes import tone
from tests.test_worker_entrypoint import STATUS, FakeAudioSource, FakeRoom
from worker import scripted
from worker.bridge import ControlPlaneClient
from worker.connector_tools import config_of
from worker.delivery import Delivery

TOKEN = SERVICE["X-Service-Token"]
DIGITS = {word: str(n) for words in script._WORDS.values() for n, word in enumerate(words.digits.split())}


class Mouth:
    """A voice provider that keeps what it was asked to say."""

    id = "mouth"
    model = None
    info = SimpleNamespace(pricing_for=lambda _model: Pricing(per_1k_characters=0.01))

    def __init__(self, *, broken: bool = False) -> None:
        self.said: list[str] = []
        self.languages: set[str | None] = set()
        self.broken = broken

    async def synthesize(self, text, *, voice=None, language=None) -> AudioChunk:
        if self.broken:
            raise ProviderError(f"cannot say: {text}")
        self.said.append(text)
        self.languages.add(language)
        return AudioChunk(data=tone(40, sample_rate=24_000), fmt=AudioFormat(sample_rate=24_000))

    async def aclose(self) -> None: ...

    @property
    def codes(self) -> list[str]:
        """The digits heard, line by line."""
        heard = []
        for line in self.said:
            if line.count(",") >= 5:
                words = re.sub(r"[.।]", "", line.split(":")[1]).split(",")
                heard.append("".join(DIGITS[word.strip()] for word in words))
        return heard


class Source(FakeAudioSource):
    async def capture_frame(self, frame) -> None:  # noqa: ARG002
        await asyncio.sleep(0)

    async def wait_for_playout(self) -> None: ...


class Handset:
    """The ``worker`` of a ``FakeTelephony``: one answered phone per call."""

    def __init__(self, monkeypatch, spool, *, mouth: Mouth | None = None, key: str | None = None, leaves=False) -> None:
        self.mouth = mouth or Mouth()
        #: Pressed once the first line was played.
        self.key = key
        self.leaves = leaves
        self.spool = spool
        self.plans = []
        self._rooms = itertools.count()
        self.hung_up: list[str] = []
        monkeypatch.setattr(scripted, "PAUSE_S", 0)
        monkeypatch.setattr(scripted, "LINGER_S", 0.05)
        monkeypatch.setattr(scripted.registry, "build", lambda *_: self.mouth)
        monkeypatch.setattr(scripted.rtc, "AudioSource", Source)
        monkeypatch.setattr(
            scripted.rtc, "LocalAudioTrack", SimpleNamespace(create_audio_track=lambda *_: None)
        )

    async def __call__(self, dialled) -> None:
        call_id, token = dialled.plan.call_id, dialled.plan.call_token
        transport = ASGITransport(app=app)
        client = ControlPlaneClient("http://cp", TOKEN, transport=transport)
        plan = await client.fetch_plan(call_id, token)
        self.plans.append(plan)
        room = FakeRoom()
        callee = room.join({STATUS: "ringing"}, audio=False)

        async def pick_up() -> None:
            await dialled.answered.wait()
            room.set_status(callee, "active")
            while len(self.mouth.said) < 4:
                await asyncio.sleep(0.01)
            if self.key:
                room.emit("sip_dtmf_received", SimpleNamespace(digit=self.key, participant=callee))
            if self.leaves:
                room.leave()

        async def hang_up() -> None:
            self.hung_up.append(call_id)
            if room.remote_participants:
                room.leave()

        answering = asyncio.create_task(pick_up())
        await scripted.run(
            room, plan, token, config_of(plan), SimpleNamespace(get=lambda *_: "k"),
            client=client, delivery=Delivery("http://cp", TOKEN, self.spool, transport=transport),
            service_token=TOKEN, hang_up=hang_up,
        )
        answering.cancel()

    @staticmethod
    async def finished(fake) -> None:
        """Until every call of ``fake`` is over and reported."""
        for room in list(fake.rooms.values()):
            if room.worker is not None:
                await asyncio.wait_for(room.worker, 20)
            await fake.hangup(room.name)


__all__ = ["Handset", "Mouth", "Source"]
