"""Gmail: sending, and drafts and summaries where allowed (ARCHITECTURE §7.4, W2-9). F4d's file.

``gmail.send`` is a sensitive scope. Drafts need ``gmail.compose`` and reading needs
``gmail.readonly``, both restricted: Google asks for a yearly security assessment
before an app may offer them to everybody. So both wait behind ``GMAIL_READ``.
https://developers.google.com/workspace/gmail/api/auth/scopes
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.adapters.google import GoogleConnector
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult
from core.config.settings import get_settings

_SCOPE = "https://www.googleapis.com/auth/gmail."
_MESSAGE = {
    "type": "object",
    "properties": {
        "to": {"type": "string", "pattern": r"[^@\s]+@[^@\s]+\.[^@\s]+", "maxLength": 254,
               "description": "One address. Get it from contact.resolve or the caller, never guess."},
        "subject": {"type": "string", "minLength": 1, "maxLength": 200},
        "body": {"type": "string", "minLength": 1, "maxLength": 5000},
    },
    "required": ["to", "subject", "body"],
}


class SendEmail(ConnectorTool):
    name = "email.send"
    description = "Send an email from the account owner's Gmail address."
    tier = RiskTier.EXTERNAL_SEND
    parameters = _MESSAGE

    def readback(self, args: dict[str, Any]) -> str:
        """Recipient, subject and the whole body."""
        raise NotImplementedError

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class DraftEmail(ConnectorTool):
    name = "email.draft"
    description = "Save an email as a draft in the account owner's Gmail, without sending it."
    tier = RiskTier.DRAFT
    parameters = _MESSAGE

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class EmailSummaries(ConnectorTool):
    name = "email.summaries"
    description = "Say who wrote to the account owner lately and what about."
    tier = RiskTier.READ
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "maxLength": 200, "description": "A Gmail search. Unread mail if left out."},
        },
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class Gmail(GoogleConnector):
    id = "gmail"
    name = "Gmail"
    description = "Email in your name. Every message is read back to you before it is sent."
    built = False

    @property
    def scopes(self) -> tuple[str, ...]:  # type: ignore[override]
        restricted = (_SCOPE + "compose", _SCOPE + "readonly") if get_settings().gmail_read else ()
        return (_SCOPE + "send", *restricted)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [SendEmail(), *([DraftEmail(), EmailSummaries()] if get_settings().gmail_read else [])]
