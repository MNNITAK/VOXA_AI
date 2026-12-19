"""Google Calendar: what is on, and adding to it (ARCHITECTURE §7.4, W2-8). F4c's file.

https://developers.google.com/workspace/calendar/api/v3/reference/events
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.adapters.google import GoogleConnector
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult

_TIME = {
    "type": "string",
    "pattern": r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)",
    "description": "ISO 8601 with the UTC offset, e.g. 2026-06-05T17:00:00+05:30.",
}


class ListEvents(ConnectorTool):
    name = "calendar.list_events"
    description = "List events in the account owner's Google Calendar between two times."
    tier = RiskTier.READ
    parameters = {
        "type": "object",
        "properties": {"start": _TIME, "end": _TIME},
        "required": ["start", "end"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class FreeBusy(ConnectorTool):
    """For booking with somebody else on the line: says when, never what."""

    name = "calendar.free_busy"
    description = "Find out whether the account owner is free between two times."
    tier = RiskTier.READ
    personal = False
    third_party_opt_in = True
    returns_content = False
    parameters = ListEvents.parameters

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError


class CreateEvent(ConnectorTool):
    name = "calendar.create_event"
    description = "Add an event to the account owner's Google Calendar."
    tier = RiskTier.WRITE
    personal = False
    third_party_opt_in = True
    parameters = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "start": _TIME,
            "end": _TIME,
            "notes": {"type": "string", "maxLength": 1000},
        },
        "required": ["title", "start", "end"],
    }

    def readback(self, args: dict[str, Any]) -> str:
        raise NotImplementedError

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        """``ctx.action_id`` makes the event's id, so that a second try adds no second event."""
        raise NotImplementedError


class GoogleCalendar(GoogleConnector):
    id = "gcal"
    name = "Google Calendar"
    description = "Your calendar: what is on, when you are free, and new appointments."
    scopes = ("https://www.googleapis.com/auth/calendar.events",)
    built = False

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [ListEvents(), FreeBusy(), CreateEvent()]
