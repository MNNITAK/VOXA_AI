"""Telling the owner: Telegram, email and the open dashboard (§8). Nothing here leaves the machine."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import smtplib
from datetime import datetime, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import delete, update  # noqa: E402

from control_plane.db.models import Event, Job, RateLimit  # noqa: E402
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.events.dispatcher import dispatch_once  # noqa: E402
from control_plane.events.outbox import emit  # noqa: E402
from control_plane.events.types import EventType  # noqa: E402
from control_plane.jobs import queue  # noqa: E402
from control_plane.notify import channels, jobs_for  # noqa: E402
from control_plane.notify import jobs as jobs_module  # noqa: E402
from control_plane.scheduler.loop import notify_runner  # noqa: E402
from control_plane.security import pin as pin_module  # noqa: E402
from control_plane.security.pin import check_pin  # noqa: E402
from control_plane.services import live_events  # noqa: E402
from control_plane.services.monitor import MonitorHub  # noqa: E402
from core.config.settings import Settings  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.events import make_tenant, quiet  # noqa: E402, F401

pytestmark = pytest.mark.usefixtures("quiet")
BOT_TOKEN = "123456:not-a-real-token"
LOCK = {"retry_at": "2026-06-01T06:01:00+00:00", "all_callers": False}


class Outside:
    """Telegram and a mail server."""

    def __init__(self) -> None:
        self.status = 200
        self.telegram: list[dict] = []
        self.mails: list = []
        self.mail_error: Exception | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/bot{BOT_TOKEN}/sendMessage"
        self.telegram.append(json.loads(request.content))
        return httpx.Response(self.status, text=f"echo {request.url}")


@pytest.fixture
def outside(monkeypatch) -> Outside:
    made = Outside()
    settings = Settings(
        telegram_bot_token=BOT_TOKEN, smtp_host="mail.invalid", smtp_from="voxa@example.com",
        smtp_username="u", smtp_password="mail-password", admin_telegram_chat_id="999",
    )

    class Server:
        def __init__(self, host, port, timeout):
            self.secure = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def starttls(self, context):
            self.secure = True

        def login(self, *_credentials):
            assert self.secure

        def send_message(self, message):
            assert self.secure
            if made.mail_error:
                raise made.mail_error
            made.mails.append(message)

    monkeypatch.setattr("control_plane.notify.channels.get_settings", lambda: settings)
    monkeypatch.setattr("control_plane.notify.jobs.get_settings", lambda: settings)
    monkeypatch.setattr(channels, "_transport", httpx.MockTransport(made))
    monkeypatch.setattr(channels.smtplib, "SMTP", Server)
    return made


async def tell() -> None:
    """What the background loops do."""
    while await dispatch_once([jobs_for]):
        pass
    await notify_runner().drain()


async def test_wrong_pins_on_a_call_reach_the_owner_and_nobody_else(outside, monkeypatch, caplog):
    """From the lock itself (F4) to the owner's phone and mailbox."""
    monkeypatch.setattr(pin_module, "_matches", lambda _hash, _digits: False)
    a = await make_tenant(telegram_chat_id="1001", pin_hash="x", timezone="Asia/Kolkata")
    await make_tenant(telegram_chat_id="2002", pin_hash="x")
    now = datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            with a.scope():
                async with session_scope() as session:
                    await check_pin(
                        session, user_id=a.user_id, digits="739164", caller="+919800000009", call_id=None, now=now
                    )
        await tell()
        await tell()
    (message,) = outside.telegram
    assert message["chat_id"] == "1001" and "PIN is locked" in message["text"]
    assert "until 1 Jun, 11:31 IST" in message["text"]
    (mail,) = outside.mails
    assert mail["To"] == a.email and mail["Subject"] == "Your phone PIN is locked"
    (event,) = await a.rows(Event)
    said = str(message) + mail.as_string() + str(event.payload)
    assert "739164" not in said and "9800000009" not in said
    assert BOT_TOKEN not in caplog.text and "mail-password" not in caplog.text


@pytest.mark.parametrize(
    "prefs,payment,lock",
    [
        (None, 2, 2), ({"telegram": False}, 1, 2), ({"telegram": False, "email": False}, 0, 2),
        ({"muted": ["payment.received", "pin.locked"]}, 0, 2), ({"telegram": "broken"}, 2, 2),
    ],
)
async def test_preferences_silence_everything_but_security(outside, prefs, payment, lock):
    a = await make_tenant(telegram_chat_id="1", notify_prefs=prefs or {})
    await a.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 150050, "currency": "INR", "test_mode": True})
    await tell()
    assert len(outside.telegram) + len(outside.mails) == payment
    if outside.telegram:
        assert "INR 1,500.50" in outside.telegram[0]["text"] and "test payment" in outside.telegram[0]["text"]
    await a.emit(EventType.PIN_LOCKED, payload=LOCK)
    await tell()
    assert len(outside.telegram) + len(outside.mails) == payment + lock


async def test_one_channels_outage_repeats_only_that_channel_and_says_so(outside, caplog):
    a = await make_tenant(telegram_chat_id="1")
    outside.status = 502
    await a.emit(EventType.PIN_LOCKED, payload=LOCK)
    await tell()
    assert len(outside.telegram) == len(outside.mails) == 1
    (job,) = [j for j in await a.rows(Job) if j.payload.get("channel") == "telegram"]
    assert job.status == "queued" and job.attempts == 1 and BOT_TOKEN not in (job.last_error or "")

    outside.status = 200
    async with system_session() as session:
        (await session.get(Job, job.id)).run_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await tell()
    assert len(outside.telegram) == 2 and len(outside.mails) == 1
    assert "Sent again" not in outside.telegram[0]["text"] and "Sent again" in outside.telegram[1]["text"]
    assert BOT_TOKEN not in caplog.text


@pytest.mark.parametrize("channel", ["telegram", "email"])
async def test_a_refused_recipient_is_not_tried_again(outside, channel):
    a = await make_tenant(telegram_chat_id="1", notify_email="nobody@example.com")
    outside.status = 403
    outside.mail_error = smtplib.SMTPRecipientsRefused({"nobody@example.com": (550, b"no such user")})
    await a.emit(EventType.PIN_LOCKED, payload=LOCK)
    await tell()
    (job,) = [j for j in await a.rows(Job) if j.payload.get("channel") == channel]
    assert job.status == "done"


async def test_mail_headers_cannot_be_injected(outside):
    a = await make_tenant()
    payload = {"title": "Hello\r\nBcc: victim@example.com", "body": "text", "channels": ["email"]}
    await a.emit(EventType.NOTIFICATION_CREATED, payload=payload)
    await tell()
    (mail,) = outside.mails
    assert mail["Bcc"] is None and mail["Subject"] == "Hello Bcc: victim@example.com"
    assert outside.telegram == []


async def test_a_mail_server_without_encryption_gets_nothing(outside, monkeypatch):
    class Plain(channels.smtplib.SMTP):
        def starttls(self, context):
            raise smtplib.SMTPNotSupportedError

    monkeypatch.setattr(channels.smtplib, "SMTP", Plain)
    with pytest.raises(channels.TryLater):
        await channels.send_email("a@example.com", "s", "t", message_id="m")
    assert outside.mails == []


async def test_a_dead_job_reaches_the_operators_but_never_about_itself(outside):
    async with system_session() as session:
        for kind in ("call.analyze", "notify.send"):
            await emit(session, EventType.SYSTEM_JOB_DEAD, payload={"kind": kind, "job_id": 1})
    await tell()
    (message,) = outside.telegram
    assert message["chat_id"] == "999" and "call.analyze" in message["text"] and outside.mails == []


# -- the open dashboard -----------------------------------------------------------


async def test_an_event_appears_only_on_its_own_workspaces_dashboards():
    """The real path: emit, commit, Postgres NOTIFY, the socket's queue."""
    a, b = await make_tenant(), await make_tenant()
    hub, stop = MonitorHub(), asyncio.Event()
    queues = {t.workspace_id: await hub.subscribe(t.workspace_id) for t in (a, b)}
    for seen in queues.values():
        while not seen.empty():
            seen.get_nowait()
    listener = asyncio.create_task(live_events.listen(stop, to=hub))
    try:
        for _ in range(50):  # until it listens
            first = await a.emit(EventType.TASK_CREATED, payload={"for": "a"})
            try:
                got = await asyncio.wait_for(queues[a.workspace_id].get(), 0.2)
                break
            except asyncio.TimeoutError:
                continue
        assert got["type"] == "workspace_event" and "notice" not in got
        assert got["event"]["id"] <= first.id and got["event"]["payload"] == {"for": "a"}

        with pytest.raises(RuntimeError), a.scope():
            async with session_scope() as session:
                await emit(session, EventType.TASK_CREATED, payload={"rolled": "back"})
                raise RuntimeError
        await a.emit(EventType.PIN_LOCKED, payload=LOCK)
        seen = []
        while not seen or seen[-1]["event"]["type"] != "pin.locked":
            seen.append(await asyncio.wait_for(queues[a.workspace_id].get(), 5))
        assert seen[-1]["notice"]["title"] == "Your phone PIN is locked"
        assert "rolled" not in str(seen)

        await b.emit(EventType.TASK_CREATED, payload={"for": "b"})
        theirs = await asyncio.wait_for(queues[b.workspace_id].get(), 5)
        assert theirs["event"]["payload"] == {"for": "b"}
        assert queues[a.workspace_id].empty() and queues[b.workspace_id].empty()
    finally:
        stop.set()
        await asyncio.wait_for(listener, 5)


async def test_a_platform_event_is_on_nobodys_dashboard():
    class Nobody:
        async def publish(self, *_args):
            raise AssertionError

    async with system_session() as session:
        event = await emit(session, EventType.SYSTEM_WORKER_LOST)
    await live_events.push(event.id, to=Nobody())


@pytest.mark.parametrize(
    "type,payload",
    [
        (EventType.PAYMENT_RECEIVED, {"amount_paise": 10**400}), (EventType.PAYMENT_RECEIVED, {"amount_paise": True}),
        (EventType.PIN_LOCKED, {"retry_at": "9999-12-31T23:59:59+00:00"}), (EventType.PIN_LOCKED, {"retry_at": 5}),
        (EventType.BRIEF_FAILED, {"kind": "wakeup", "run_at": "0001-01-01T00:00:00+14:00"}),
        (EventType.BRIEF_FAILED, {"kind": ["x"]}), (EventType.NOTIFICATION_CREATED, {"channels": 5}),
    ],
)
def test_no_payload_breaks_a_notice(type, payload):
    list(jobs_for(Event(workspace_id="w", type=type.value, payload=payload)))


# -- floods -------------------------------------------------------------------------


async def test_a_pin_lock_passes_another_workspaces_flood(outside):
    mallory, victim = await make_tenant(telegram_chat_id="1"), await make_tenant(telegram_chat_id="2")
    for _ in range(20):
        await mallory.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 100})
    while await dispatch_once([jobs_for]):
        pass
    await victim.emit(EventType.PIN_LOCKED, payload=LOCK)
    await dispatch_once([jobs_for])
    first = await queue.claim("x", kinds=["notify.send"], limit=2, now=datetime.now(timezone.utc))
    assert [j.workspace_id for j in first] == [victim.workspace_id] * 2


async def test_a_flood_becomes_one_message_that_says_so(outside, monkeypatch):
    monkeypatch.setattr(jobs_module, "PER_HOUR", 3)
    a = await make_tenant(telegram_chat_id="1")
    other = await make_tenant(telegram_chat_id="2")
    for _ in range(8):
        await a.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 100})
    await other.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 100})
    await tell()
    mine = [m["text"] for m in outside.telegram if m["chat_id"] == "1"]
    assert len(mine) == 4 and sum("held back" in text for text in mine) == 1
    assert len([m for m in outside.mails if m["To"] == a.email]) == 4
    assert len([m for m in outside.telegram if m["chat_id"] == "2"]) == 1

    await a.emit(EventType.PIN_LOCKED, payload=LOCK)  # never held back
    await tell()
    assert "PIN is locked" in outside.telegram[-1]["text"]


async def test_failed_tries_do_not_use_up_the_hour(outside, monkeypatch):
    monkeypatch.setattr(jobs_module, "PER_HOUR", 1)
    a = await make_tenant(telegram_chat_id="1", notify_prefs={"email": False})

    async def again():
        async with system_session() as session:
            await session.execute(
                update(Job).where(Job.workspace_id == a.workspace_id).values(run_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
            )
        await tell()

    outside.status = 502
    await a.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 100})
    await tell()
    await again()
    outside.status = 200
    await again()
    assert "Payment received" in outside.telegram[-1]["text"]

    outside.status = 502  # and neither does the message about the rest
    await a.emit(EventType.PAYMENT_RECEIVED, payload={"amount_paise": 100})
    await tell()
    outside.status = 200
    await again()
    assert "held back" in outside.telegram[-1]["text"]


async def test_a_flood_of_alarms_does_not_bury_the_operators(outside, monkeypatch):
    monkeypatch.setattr(jobs_module, "ADMIN_PER_HOUR", 2)
    async with system_session() as session:
        await session.execute(delete(RateLimit).where(RateLimit.key.like("notify%")))
        for n in range(6):
            await emit(session, EventType.SYSTEM_JOB_DEAD, payload={"kind": "call.analyze", "job_id": n})
    await tell()
    assert len(outside.telegram) == 3 and "held back" in outside.telegram[-1]["text"]
