"""Signed hooks from providers (ARCHITECTURE §8, §9.2): the only anonymous POST routes.

The sender proves itself with a signature or secret header, checked on the raw
body before anything is parsed or looked up. Every delivery is recorded in
``webhook_receipts`` in the same transaction as its effect, so a repeat does
nothing and a failure can be retried.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors import accounts
from control_plane.connectors.adapters.telegram import hash_code
from control_plane.connectors.base import ReconnectRequired
from control_plane.db.models import Call, ConnectorAccount, UserProfile, WebhookReceipt, Workspace
from control_plane.db.session import session_scope
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.security.service import secret_matches
from control_plane.tenancy import system_scope, with_scope
from core.config.settings import get_settings
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hooks", tags=["hooks"])

MAX_BODY_BYTES = 256_000
#: The hook id of the platform's own Razorpay account. Others use their account id.
PLATFORM_HOOK = "platform"


async def _body(request: Request) -> bytes:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "Too large.")
    return body


def _object(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict):
        raise HTTPException(400, "Invalid body.")
    return parsed


def _dig(value: Any, *path: str) -> Any:
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


async def _first_time(session: AsyncSession, provider: str, event_id: str) -> bool:
    stmt = (
        insert(WebhookReceipt)
        .values(provider=provider, event_id=event_id[:128], received_at=system_clock.now())
        .on_conflict_do_nothing()
        .returning(WebhookReceipt.event_id)
    )
    with system_scope("hooks.receipt"):
        return (await session.execute(stmt)).scalar_one_or_none() is not None


# --------------------------------------------------------------------------- #
#  Razorpay
# --------------------------------------------------------------------------- #


@router.post("/razorpay/{hook_id}")
async def razorpay(hook_id: str, request: Request) -> dict[str, str]:
    """``payment_link.paid`` → ``payment.received`` in the workspace that made the link."""
    body = await _body(request)
    account, secret = await _razorpay_secret(hook_id)
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest() if secret else None
    # An unknown hook and a wrong signature look the same.
    if not secret_matches(request.headers.get("x-razorpay-signature"), expected):
        raise HTTPException(401, "Invalid signature.")
    event_id = request.headers.get("x-razorpay-event-id")
    if not event_id:
        raise HTTPException(400, "Missing event id.")
    event = _object(body)

    try:
        async with session_scope() as session:
            # Event ids are only unique per Razorpay account.
            if not await _first_time(session, "razorpay", f"{hook_id}:{event_id}"):
                return {"status": "duplicate"}
            if event.get("event") != "payment_link.paid":
                return {"status": "ignored"}
            # Razorpay can report one payment under several event ids. A link
            # is paid once: partial payments are off.
            link_id = _dig(event, "payload", "payment_link", "entity", "id")
            if isinstance(link_id, str) and not await _first_time(
                session, "razorpay", f"{hook_id}:paid:{link_id}"
            ):
                return {"status": "duplicate"}
            return {"status": await _payment(session, account, event)}
    except NotImplementedError:
        # TEMPORARY(F5): without an outbox the payment would be lost. Rolled
        # back, so Razorpay's retry is not taken for a duplicate.
        logger.error("razorpay event not recorded: the event outbox is not implemented yet")
        raise HTTPException(503, "Not available yet.") from None


async def _razorpay_secret(hook_id: str) -> tuple[ConnectorAccount | None, str | None]:
    if hook_id == PLATFORM_HOOK:
        return None, get_settings().platform_razorpay_webhook_secret
    with system_scope("hooks.razorpay"):
        async with session_scope() as session:
            account = (
                await session.execute(
                    select(ConnectorAccount).where(
                        ConnectorAccount.id == hook_id, ConnectorAccount.connector_id == "razorpay_links"
                    )
                )
            ).scalar_one_or_none()
    try:
        return account, accounts.unseal(account).get("webhook_secret") if account else None
    except ReconnectRequired:
        return account, None


async def _payment(session: AsyncSession, account: ConnectorAccount | None, event: dict[str, Any]) -> str:
    link = _dig(event, "payload", "payment_link", "entity")
    if not isinstance(link, dict) or not isinstance(link.get("id"), str):
        return "ignored"
    if account is not None:
        # Somebody's own Razorpay account speaks only for their own workspace,
        # whatever the notes in it say.
        workspace_id = account.workspace_id
    else:
        workspace_id = _dig(link, "notes", "voxa_workspace")
        with system_scope("hooks.razorpay"):
            known = isinstance(workspace_id, str) and (
                await session.execute(select(Workspace.id).where(Workspace.id == workspace_id))
            ).scalar_one_or_none()
        if not known:
            return "ignored"  # not one of our links

    with with_scope(workspace_id):
        call_id = _dig(link, "notes", "voxa_call")
        if not isinstance(call_id, str) or not (
            await session.execute(select(Call.id).where(Call.id == call_id, Call.workspace_id == workspace_id))
        ).scalar_one_or_none():
            call_id = None
        # The platform's own keys are always test keys (adapters/razorpay.py).
        test_mode = account is None or (account.settings or {}).get("mode") != "live"
        paid = link.get("amount_paid") or link.get("amount")
        await outbox.emit(
            session,
            EventType.PAYMENT_RECEIVED,
            subject_type="payment_link",
            subject_id=link["id"][:36],
            payload={
                "payment_link_id": link["id"][:64],
                "amount_paise": paid if isinstance(paid, int) else None,
                "currency": str(link.get("currency") or "INR")[:3],
                "call_id": call_id,
                #: No real money moved.
                "test_mode": test_mode,
            },
        )
        await session.flush()
    return "recorded"


# --------------------------------------------------------------------------- #
#  Telegram
# --------------------------------------------------------------------------- #


@router.post("/telegram")
async def telegram(request: Request) -> dict[str, Any]:
    """``/start <code>`` links the chat to the account that made the code; ``/stop`` unlinks it.

    The reply travels in the response, so no request to Telegram is needed.
    """
    if not secret_matches(
        request.headers.get("x-telegram-bot-api-secret-token"), get_settings().telegram_webhook_secret
    ):
        raise HTTPException(401, "Invalid secret.")
    update = _object(await _body(request))
    update_id, message = update.get("update_id"), update.get("message")
    if not isinstance(update_id, int):
        raise HTTPException(400, "Invalid body.")

    chat_id, text = _dig(message, "chat", "id"), _dig(message, "text")
    # Never a group: everybody in it would read the messages.
    if not isinstance(chat_id, int) or not isinstance(text, str) or _dig(message, "chat", "type") != "private":
        return {}
    async with session_scope() as session:
        if not await _first_time(session, "telegram", str(update_id)):
            return {}
        command, _, argument = text.strip().partition(" ")
        if command == "/start" and argument:
            reply = await _link(session, chat_id, argument.strip(), system_clock.now())
        elif command == "/stop":
            reply = await _unlink(session, chat_id)
        else:
            reply = "Open the Connectors page in your Voxa dashboard to link this chat."
    return {"method": "sendMessage", "chat_id": chat_id, "text": reply}


async def _link(session: AsyncSession, chat_id: int, code: str, now: datetime) -> str:
    invalid = "That link has expired. Make a new one on the Connectors page of your Voxa dashboard."
    with system_scope("hooks.telegram"):
        account = (
            await session.execute(
                select(ConnectorAccount)
                .where(
                    ConnectorAccount.connector_id == "telegram",
                    ConnectorAccount.status == accounts.PENDING,
                    ConnectorAccount.settings["link_code_hash"].astext == hash_code(code),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
    if account is None or datetime.fromisoformat(account.settings["link_expires_at"]) <= now:
        return invalid
    with with_scope(account.workspace_id, user_id=account.user_id):
        account.ciphertext = accounts.seal({"chat_id": chat_id})
        account.external_account_id = str(chat_id)
        account.status = accounts.CONNECTED
        account.settings = {
            k: v for k, v in account.settings.items() if k not in ("link_code_hash", "link_expires_at")
        }
        account.last_ok_at = now
        # Where notifications go (F5 reads it from the profile).
        profile = await _profile(session, account)
        if profile is not None:
            profile.telegram_chat_id = str(chat_id)
        await session.flush()
    return "This chat is now linked to your Voxa account. If you did not ask for this, send /stop."


async def _unlink(session: AsyncSession, chat_id: int) -> str:
    """The chat's own wish, so it works without signing in to the dashboard."""
    with system_scope("hooks.telegram"):
        linked = (
            await session.execute(
                select(ConnectorAccount).where(
                    ConnectorAccount.connector_id == "telegram",
                    ConnectorAccount.external_account_id == str(chat_id),
                )
            )
        ).scalars().all()
    for account in linked:
        with with_scope(account.workspace_id, user_id=account.user_id):
            await accounts.remove(session, account.id)
    return "This chat is no longer linked to Voxa."


async def _profile(session: AsyncSession, account: ConnectorAccount) -> UserProfile | None:
    return (
        await session.execute(
            select(UserProfile).where(
                UserProfile.user_id == account.user_id, UserProfile.workspace_id == account.workspace_id
            )
        )
    ).scalar_one_or_none()
