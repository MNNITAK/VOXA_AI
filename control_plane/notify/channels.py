"""Sending one message to Telegram or by email, with the platform's own accounts.

Errors never repeat the request: Telegram's URL contains the bot token.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

import httpx

from core.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

TIMEOUT_S = 10.0
#: Telegram's limit is 4096.
MAX_TEXT = 3_500

#: httpx logs every request URL at INFO.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

#: Replaces the network in tests.
_transport: httpx.AsyncBaseTransport | None = None


class Undeliverable(Exception):
    """Trying again will not help: no such chat or address, or it was refused."""


class TryLater(Exception):
    """The service is down or busy."""


def telegram_ready(settings: Settings | None = None) -> bool:
    return bool((settings or get_settings()).telegram_bot_token)


def email_ready(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.smtp_host and settings.smtp_from)


async def send_telegram(chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text[:MAX_TEXT], "link_preview_options": {"is_disabled": True}}
    try:
        async with httpx.AsyncClient(
            transport=_transport, timeout=TIMEOUT_S, follow_redirects=False, trust_env=False
        ) as client:
            status = (await client.post(url, json=payload)).status_code
    except httpx.HTTPError as exc:
        raise TryLater(f"Telegram could not be reached ({type(exc).__name__})") from None
    if status in (400, 403):  # no such chat, or the user blocked the bot
        raise Undeliverable(f"Telegram refused the message ({status})")
    if not 200 <= status < 300:
        raise TryLater(f"Telegram answered {status}")


async def send_email(to: str, subject: str, text: str, *, message_id: str) -> None:
    """``message_id`` is the same on a repeat, so that mail programs show one message."""
    settings = get_settings()
    message = EmailMessage()
    message["From"], message["To"] = settings.smtp_from, _one_line(to)
    message["Subject"] = _one_line(subject)
    message["Message-ID"] = f"<{message_id}@voxa.notify>"
    message.set_content(text)
    await asyncio.to_thread(_smtp, settings, message)


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _smtp(settings: Settings, message: EmailMessage) -> None:
    context = ssl.create_default_context()
    try:
        if settings.smtp_port == 465:
            server = smtplib.SMTP_SSL(settings.smtp_host, 465, timeout=TIMEOUT_S, context=context)
        else:
            server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT_S)
        with server:
            if settings.smtp_port != 465:
                server.starttls(context=context)  # raises if the server has none
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password or "")
            server.send_message(message)
    except smtplib.SMTPRecipientsRefused as exc:
        codes = [code for code, _ in exc.recipients.values()]
        if all(code >= 500 for code in codes):
            raise Undeliverable(f"the address was refused ({codes[0]})") from None
        raise TryLater(f"the address was not accepted yet ({codes[0]})") from None
    except (smtplib.SMTPException, OSError) as exc:
        raise TryLater(f"the mail server could not be used ({type(exc).__name__})") from None
