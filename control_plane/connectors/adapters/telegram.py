"""Telegram messages to the user's own chat, from the platform's bot.

A user links their chat by opening ``t.me/<bot>?start=<code>`` and pressing
Start; Telegram then posts the code to ``/api/v1/hooks/telegram``
(:mod:`control_plane.connectors.hooks`). The tool takes no recipient, so it can
only ever write to the chat its owner linked. https://core.telegram.org/bots/api
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.base import (
    Connection,
    Connector,
    ConnectorContext,
    ConnectorTool,
    OAuthContext,
    ReconnectRequired,
    RiskTier,
    ToolResult,
)
from control_plane.connectors.http import ProviderError, check
from control_plane.db.models import ConnectorAccount, UserProfile
from core.config.settings import get_settings

LINK_TTL = timedelta(minutes=15)


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


async def call(http: httpx.AsyncClient, method: str, payload: dict[str, Any]) -> httpx.Response:
    """One Bot API request. The URL holds the bot token: never log it."""
    response = await http.post(
        f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/{method}", json=payload
    )
    if response.status_code == 403:
        raise ReconnectRequired("the user blocked the bot")
    if response.status_code == 401:
        raise ProviderError(401)  # our token, nothing the user could fix
    return response


class SendMessage(ConnectorTool):
    name = "telegram.send_message"
    description = "Send a text message to the account owner's own Telegram chat."
    tier = RiskTier.EXTERNAL_SEND
    deferrable = True
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            # Short enough to be read back in full.
            "text": {"type": "string", "minLength": 1, "maxLength": 500, "description": "The message."}
        },
        "required": ["text"],
    }

    def readback(self, args: dict[str, Any]) -> str:
        return f"I will send this to your Telegram: {args['text']}."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        response = await call(
            ctx.http,
            "sendMessage",
            {
                "chat_id": ctx.credentials["chat_id"],
                "text": args["text"],
                "link_preview_options": {"is_disabled": True},
            },
        )
        if response.status_code == 429:
            return ToolResult(ok=False, content="Telegram is busy. Try again in a minute.", error="rate_limited")
        check(response)
        return ToolResult(ok=True, content="The Telegram message was sent.")


class Telegram(Connector):
    id = "telegram"
    name = "Telegram"
    auth_kind = "link_code"
    description = "Messages from your assistant to your own Telegram chat."
    hidden_settings = ("link_code_hash",)

    def configured(self, account=None) -> bool:  # noqa: ANN001
        settings = get_settings()
        return bool(
            settings.telegram_bot_token and settings.telegram_bot_username and settings.telegram_webhook_secret
        )

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [SendMessage()]

    async def connect(self, ctx: OAuthContext, fields: dict[str, Any]) -> Connection:
        if not self.configured():
            raise ValueError("Telegram is not set up on this platform yet.")
        code = secrets.token_urlsafe(32)
        username = get_settings().telegram_bot_username.lstrip("@")
        return Connection(
            settings={
                "link_code_hash": hash_code(code),
                "link_expires_at": (ctx.clock.now() + LINK_TTL).isoformat(),
            },
            status="pending",
            show_once={"link": f"https://t.me/{username}?start={code}"},
        )

    async def on_removed(self, session: AsyncSession, account: ConnectorAccount) -> None:
        await session.execute(
            update(UserProfile)
            .where(
                UserProfile.user_id == account.user_id,
                UserProfile.workspace_id == account.workspace_id,
                UserProfile.telegram_chat_id == account.external_account_id,
            )
            .values(telegram_chat_id=None)
        )

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        check(await call(ctx.http, "getChat", {"chat_id": ctx.credentials["chat_id"]}))
        return ToolResult(ok=True, content="Telegram is connected.")
