"""Flight status from AeroDataBox on RapidAPI, with the platform's key.

Shapes from https://doc.aerodatabox.com/docs/openapi-rapidapi-v1.json
"""

from __future__ import annotations

import re
from typing import Any

from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import ProviderError, check
from core.config.settings import get_settings

HOST = "aerodatabox.p.rapidapi.com"

STATUS = {
    "Unknown": "status unknown", "Expected": "expected", "EnRoute": "in the air", "CheckIn": "check-in open",
    "Boarding": "boarding", "GateClosed": "gate closed", "Departed": "departed", "Delayed": "delayed",
    "Approaching": "approaching", "Arrived": "arrived", "Canceled": "cancelled", "Diverted": "diverted",
    "CanceledUncertain": "possibly cancelled",
}


class FlightStatus(ConnectorTool):
    name = "flight.status"
    description = "Live status of a flight by its number: departure, arrival, delay, terminal and gate."
    tier = RiskTier.READ
    deferrable = True
    personal = False
    third_party_opt_in = True
    daily_quota = 20
    parameters = {
        "type": "object",
        "properties": {
            "flight_number": {
                # Goes into the URL path, so nothing but letters and digits.
                "type": "string", "pattern": r"[A-Za-z0-9]{2,3} ?[0-9]{1,4}[A-Za-z]?", "maxLength": 9,
                "description": "Airline code and number, e.g. 'AI 101' or '6E2341'.",
            },
            "date": {
                "type": "string", "pattern": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
                "description": "Local date as YYYY-MM-DD. Leave out for the current or next flight.",
            },
        },
        "required": ["flight_number"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        number = args["flight_number"].replace(" ", "").upper()
        url = f"https://{HOST}/flights/number/{number}"
        if date := args.get("date"):
            url += f"/{date}"
        response = await ctx.http.get(
            url, headers={"X-RapidAPI-Key": get_settings().platform_rapidapi_key or "", "X-RapidAPI-Host": HOST}
        )
        if response.status_code in (401, 403):
            # The platform's key, so nothing the user could reconnect.
            raise ProviderError(response.status_code)
        if response.status_code in (204, 400, 404):
            return ToolResult(ok=False, content="No such flight was found for that date.", error="not_found")
        if response.status_code == 429:
            return ToolResult(ok=False, content="Flight lookups are used up for now.", error="provider_quota")
        flights = check(response).json()
        if not isinstance(flights, list) or not flights:
            return ToolResult(ok=False, content="No such flight was found for that date.", error="not_found")
        return ToolResult(ok=True, content="\n".join(_describe(f) for f in flights[:3]))


def _describe(flight: dict[str, Any]) -> str:
    airline = (flight.get("airline") or {}).get("name", "")
    return (
        f"{airline} {flight.get('number', '')}: {STATUS.get(flight.get('status'), 'status unknown')}. "
        f"Departs {_movement(flight.get('departure') or {})}. Arrives {_movement(flight.get('arrival') or {})}."
    ).strip()


def _movement(side: dict[str, Any]) -> str:
    airport = side.get("airport") or {}
    parts = [airport.get("municipalityName") or airport.get("name") or "unknown airport"]
    scheduled, revised = _time(side.get("scheduledTime")), _time(side.get("revisedTime"))
    if scheduled:
        parts.append(f"scheduled {scheduled}")
    if revised and revised != scheduled:
        parts.append(f"now {revised}")
    if terminal := side.get("terminal"):
        parts.append(f"terminal {terminal}")
    if gate := side.get("gate"):
        parts.append(f"gate {gate}")
    return ", ".join(parts)


def _time(value: dict[str, Any] | None) -> str | None:
    """``2026-06-01 14:05+05:30`` → ``2026-06-01 14:05`` (airport local time)."""
    match = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", (value or {}).get("local") or "")
    return f"{match[1]} {match[2]}" if match else None


class Flight(Connector):
    id = "flight"
    name = "Flight status"
    auth_kind = "platform"
    description = "Live departure and arrival information for a flight number. 20 lookups a day."

    def configured(self, account=None) -> bool:  # noqa: ANN001
        return bool(get_settings().platform_rapidapi_key)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [FlightStatus()]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        # Each lookup costs money, so this does not spend one.
        return ToolResult(ok=True, content="Flight status is set up.")
