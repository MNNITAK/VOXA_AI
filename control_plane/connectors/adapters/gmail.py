"""Gmail: sending, and drafts and summaries where allowed (ARCHITECTURE §7.4, W2-9). F4d's file.

``gmail.send`` is a sensitive scope. Drafts need ``gmail.compose`` and reading needs
``gmail.readonly``, both restricted: Google asks for a yearly security assessment
before an app may offer them to everybody. So both wait behind ``GMAIL_READ``, and are
not built yet.
https://developers.google.com/workspace/gmail/api/auth/scopes
"""

from __future__ import annotations

import base64
import re
from datetime import datetime
from email.message import EmailMessage
from email.policy import SMTP
from typing import Any

from control_plane.connectors.adapters.google import GoogleConnector, auth, check
from control_plane.connectors.base import ConnectorContext, ConnectorTool, OAuthContext, RiskTier, ToolResult
from core.config.settings import get_settings

SEND = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
#: One plain address. The schema's pattern would let a list or a comment through.
_ADDRESS = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
NOT_BUILT = ToolResult(ok=False, error="not_built", content="That is not possible yet.")
_SCOPE = "https://www.googleapis.com/auth/gmail."
_MESSAGE = {
    "type": "object",
    "properties": {
        "to": {"type": "string", "pattern": r"[^@\s]+@[^@\s]+\.[^@\s]+", "maxLength": 254,
               "description": "One address. Get it from contact.resolve or the caller, never guess."},
        "subject": {"type": "string", "minLength": 1, "maxLength": 200},
        # About a minute and a half of speech: the caller hears all of it.
        "body": {"type": "string", "minLength": 1, "maxLength": 1200,
                 "description": "The whole message. Keep it short: it is read aloud before it is sent."},
    },
    "required": ["to", "subject", "body"],
}


class SendEmail(ConnectorTool):
    name = "email.send"
    description = "Send an email from the account owner's Gmail address."
    tier = RiskTier.EXTERNAL_SEND
    deferrable = True
    returns_content = False
    parameters = _MESSAGE

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        return None if _ADDRESS.fullmatch(args["to"]) else "'to' must be one email address."

    def readback(self, args: dict[str, Any]) -> str:
        """Recipient, subject and the whole body."""
        return f"I will send an email to {args['to']}. Subject: {args['subject']}. Message: {args['body']}"

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        # Gmail fills in the sender. It has no way to refuse a repeat, so this
        # relies on a confirmation working once and on nothing being retried.
        message = EmailMessage(policy=SMTP)
        message["To"] = args["to"]
        message["Subject"] = " ".join(args["subject"].split())  # a header is one line
        message.set_content(args["body"])
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        response = await ctx.http.post(SEND, json={"raw": raw}, headers=auth(ctx))
        if response.status_code == 400:
            return ToolResult(ok=False, error="refused", content="Gmail refused this message, so it was not sent.")
        check(response)
        return ToolResult(ok=True, content="The email was sent.")


class DraftEmail(ConnectorTool):
    name = "email.draft"
    description = "Save an email as a draft in the account owner's Gmail, without sending it."
    tier = RiskTier.DRAFT
    deferrable = True
    parameters = _MESSAGE

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        return NOT_BUILT


class EmailSummaries(ConnectorTool):
    name = "email.summaries"
    description = "Say who wrote to the account owner lately and what about."
    tier = RiskTier.READ
    deferrable = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "maxLength": 200, "description": "A Gmail search. Unread mail if left out."},
        },
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        return NOT_BUILT


class Gmail(GoogleConnector):
    id = "gmail"
    name = "Gmail"
    description = "Email in your name. Every message is read back to you before it is sent."

    @property
    def scopes(self) -> tuple[str, ...]:  # type: ignore[override]
        restricted = (_SCOPE + "compose", _SCOPE + "readonly") if get_settings().gmail_read else ()
        return (_SCOPE + "send", *restricted)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [SendEmail(), *([DraftEmail(), EmailSummaries()] if get_settings().gmail_read else [])]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        # With permission to send only, Gmail has nothing harmless to ask. A new
        # token shows that the connection still stands.
        await self.refresh(OAuthContext(http=ctx.http, clock=ctx.clock), ctx.credentials)
        return ToolResult(ok=True, content="Gmail is connected.")
