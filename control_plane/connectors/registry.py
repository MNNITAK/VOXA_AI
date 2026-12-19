"""The connector catalog: one line per adapter (ARCHITECTURE §7.1, §7.4)."""

from __future__ import annotations

from control_plane.connectors.adapters import (
    flight,
    gcal,
    gcontacts,
    gmail,
    razorpay,
    sheets,
    spotify,
    telegram,
    voxa_business,
    voxa_personal,
    weather,
    webhook,
)
from control_plane.connectors.adapters.google import GoogleConnector, GoogleSuite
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
    """The adapter, unless it is unknown, not built yet or its feature flag is off."""
    cls = CONNECTORS.get(connector_id)
    if cls is None or not cls.built or (cls.flag and not getattr(get_settings(), cls.flag, False)):
        return None
    return cls()


def connectable(connector_id: str) -> Connector | None:
    """Like :func:`available`, and also ``google:gcal,gmail``: several Google services in one sign-in."""
    group, _, members = connector_id.partition(":")
    if group != GoogleSuite.group or not members:
        return available(connector_id)
    found = [available(name) for name in sorted(set(members.split(",")))]
    if not all(isinstance(c, GoogleConnector) for c in found):
        return None
    return GoogleSuite(found)


def _all() -> list[Connector]:
    return [c for connector_id in CONNECTORS if (c := available(connector_id)) is not None]


def catalog() -> list[Connector]:
    """What a user can connect."""
    return [c for c in _all() if not c.internal]


def internal() -> list[Connector]:
    """What every workspace has."""
    return [c for c in _all() if c.internal]


for _adapter in (
    razorpay.RazorpayLinks,
    telegram.Telegram,
    weather.Weather,
    flight.Flight,
    webhook.Webhook,
    sheets.Sheets,
    spotify.Spotify,
    gcal.GoogleCalendar,
    gcontacts.GoogleContacts,
    gmail.Gmail,
    voxa_personal.VoxaPersonal,
    voxa_business.VoxaBusiness,
):
    register(_adapter)
