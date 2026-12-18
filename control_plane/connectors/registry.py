"""The connector catalog: one line per adapter (ARCHITECTURE §7.1, §7.4).

Adapters register with :func:`register` (or by listing them in
:data:`CONNECTORS`). Empty in W0-1; F4b adds wave-1 adapters.
"""

from __future__ import annotations

from control_plane.connectors.base import Connector

CONNECTORS: dict[str, type[Connector]] = {}


def register(cls: type[Connector]) -> type[Connector]:
    """Class decorator: ``@register class Weather(Connector): ...``."""
    if cls.id in CONNECTORS:
        raise ValueError(f"connector {cls.id!r} registered twice")
    CONNECTORS[cls.id] = cls
    return cls


def get(connector_id: str) -> type[Connector] | None:
    return CONNECTORS.get(connector_id)
