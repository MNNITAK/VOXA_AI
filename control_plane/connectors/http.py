"""The HTTP client adapters use to reach their (fixed) provider hosts.

URLs a *user* supplied never go through here: see
:mod:`control_plane.security.outbound`.

Provider errors are reduced to a status code. Their bodies and URLs can hold
tokens (Telegram puts the bot token in the path), so they are never put in an
exception, a log line or a tool result.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from control_plane.connectors.base import ProviderUnauthorized

TIMEOUT_S = 8.0
USER_AGENT = "voxa-connectors/1"

#: httpx logs every request URL at INFO.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

#: Replaces the network in tests.
_transport: httpx.AsyncBaseTransport | None = None


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_transport,
        timeout=TIMEOUT_S,
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )


class ProviderError(Exception):
    """The provider answered with an error. Carries the status, never the body."""

    def __init__(self, status: int) -> None:
        super().__init__(f"provider answered {status}")
        self.status = status


def json_object(response: httpx.Response) -> dict[str, Any]:
    """The body as an object; ``{}`` when it is anything else."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def check(response: httpx.Response) -> httpx.Response:
    """Raise for anything but 2xx, without the body."""
    if response.status_code == 401:
        raise ProviderUnauthorized
    if not response.is_success:
        raise ProviderError(response.status_code)
    return response
