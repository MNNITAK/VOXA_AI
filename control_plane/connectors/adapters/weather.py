"""Weather from Open-Meteo. No key and no account. https://open-meteo.com/en/docs"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import check, json_object

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"

#: WMO weather interpretation codes.
CODES = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers", 85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 97: "heavy thunderstorm", 99: "thunderstorm with heavy hail",
}


class Forecast(ConnectorTool):
    name = "weather.forecast"
    description = "Weather now and the forecast for a city or town, for today or up to six days ahead."
    tier = RiskTier.READ
    deferrable = True
    personal = False
    third_party_opt_in = True
    parameters = {
        "type": "object",
        "properties": {
            "place": {
                "type": "string", "minLength": 2, "maxLength": 80,
                "description": "City or town in English letters, optionally with the country: 'Pune, India'.",
            },
            "days_ahead": {
                "type": "integer", "minimum": 0, "maximum": 6,
                "description": "0 for today (default), 1 for tomorrow, and so on.",
            },
        },
        "required": ["place"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        found = json_object(
            check(await ctx.http.get(GEOCODE, params={"name": args["place"], "count": 1, "language": "en"}))
        )
        if not found.get("results"):
            return ToolResult(ok=False, content="No place with that name was found.", error="place_not_found")
        place = found["results"][0]
        day = args.get("days_ahead", 0)
        body = json_object(
            check(
                await ctx.http.get(
                    FORECAST,
                    params={
                        "latitude": place["latitude"],
                        "longitude": place["longitude"],
                        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code",
                        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                        "timezone": "auto",
                        "forecast_days": day + 1,
                    },
                )
            )
        )
        where = ", ".join(str(place[k]) for k in ("name", "admin1", "country") if place.get(k))
        daily, parts = body["daily"], [f"{where}."]
        if day == 0:
            now = body["current"]
            parts.append(
                f"Now: {_sky(now['weather_code'])}, {now['temperature_2m']:.0f} degrees Celsius, "
                f"feels like {now['apparent_temperature']:.0f}, humidity {now['relative_humidity_2m']:.0f} percent."
            )
        parts.append(
            f"{daily['time'][day]}: {_sky(daily['weather_code'][day])}, "
            f"high {daily['temperature_2m_max'][day]:.0f}, low {daily['temperature_2m_min'][day]:.0f}."
        )
        if (rain := daily["precipitation_probability_max"][day]) is not None:
            parts.append(f"Chance of rain {rain:.0f} percent.")
        return ToolResult(ok=True, content=" ".join(parts))


def _sky(code: Any) -> str:
    return CODES.get(code, "unknown conditions")


class Weather(Connector):
    id = "weather"
    name = "Weather"
    auth_kind = "none"
    #: Open-Meteo's free service is for non-commercial use.
    flag = "connector_weather"
    description = "Current weather and a seven-day forecast for any place."

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [Forecast()]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        result = await Forecast().run(ctx, {"place": "Mumbai"})
        return ToolResult(ok=result.ok, content="Weather is working." if result.ok else result.content)
