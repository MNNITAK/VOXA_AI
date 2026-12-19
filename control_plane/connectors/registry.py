"""The connector catalog: one line per adapter (ARCHITECTURE §7.1, §7.4)."""

from __future__ import annotations

from control_plane.connectors.adapters import flight, razorpay, sheets, spotify, telegram, weather, webhook
from control_plane.connectors.base import Connector
from core.config.settings import get_settings

CONNECTORS: dict[str, type[Connector]] = {}


def register(cls: type[Connector]) -> type[Connector]:
    """Add an adapter. Usable as a class decorator."""
    if cls.id in CONNECTORS:
        raise ValueError(f"connector {cls.id!r} registered twice")
    CONNECTORS[cls.id] = cls
    return cls


def get(connector_id: str) -> type[Connector] | None:
    return CONNECTORS.get(connector_id)


def available(connector_id: str) -> Connector | None:
    """The adapter, unless it is unknown or its feature flag is off."""
    cls = CONNECTORS.get(connector_id)
    if cls is None or (cls.flag and not getattr(get_settings(), cls.flag, False)):
        return None
    return cls()


def catalog() -> list[Connector]:
    return [c for connector_id in CONNECTORS if (c := available(connector_id)) is not None]


for _adapter in (
    razorpay.RazorpayLinks,
    telegram.Telegram,
    weather.Weather,
    flight.Flight,
    webhook.Webhook,
    sheets.Sheets,
    spotify.Spotify,
):
    register(_adapter)
