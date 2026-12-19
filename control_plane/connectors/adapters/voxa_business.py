"""Tools of a business agent that need no outside service (ARCHITECTURE §7.4, §11.2). B1's file.

Appointments are in ``gcal``, payment links in ``razorpay``: both need an account.
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult


class SearchKnowledge(ConnectorTool):
    """Without a good passage the answer is to offer :class:`RequestCallback`, never a guess."""

    name = "knowledge.search"
    description = "Look up facts about the business: prices, dates, rules, services. Use it before answering."
    tier = RiskTier.READ
    personal = False
    parameters = {
        "type": "object",
        "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 500}},
        "required": ["question"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class RequestCallback(ConnectorTool):
    """Emits ``callback.requested`` and makes a task for the owner. Calls nobody."""

    name = "callback.request"
    description = "Note that the business must get back to this caller with an answer."
    tier = RiskTier.DRAFT
    personal = False
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 500}},
        "required": ["question"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class VoxaBusiness(Connector):
    id = "voxa_business"
    name = "Voxa business tools"
    auth_kind = "none"
    internal = True
    built = False

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [SearchKnowledge(), RequestCallback()]
