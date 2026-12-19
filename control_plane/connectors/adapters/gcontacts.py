"""Google Contacts: from a name to a number or an address (ARCHITECTURE §7.4, W2-10). F4c's file.

https://developers.google.com/people/api/rest/v1/people/searchContacts
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.adapters.google import GoogleConnector
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult

#: More than this and the assistant asks for a surname instead of listing them.
MAX_CANDIDATES = 3


class ResolveContact(ConnectorTool):
    """``data["candidates"]``: ``[{"name", "phones": [], "emails": []}]``, best first."""

    name = "contact.resolve"
    description = (
        "Look up a person in the account owner's contacts by name. With several matches, ask which one is meant."
    )
    tier = RiskTier.READ
    parameters = {
        "type": "object",
        "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 100}},
        "required": ["name"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class GoogleContacts(GoogleConnector):
    id = "gcontacts"
    name = "Google Contacts"
    description = "Lets you say a name instead of a number or an address."
    scopes = ("https://www.googleapis.com/auth/contacts.readonly",)
    built = False

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [ResolveContact()]
