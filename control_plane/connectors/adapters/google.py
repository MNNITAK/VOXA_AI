"""What every Google connector shares: one OAuth app (ARCHITECTURE §7.4).

Disconnecting does not revoke the grant at Google. Revoking removes every scope
the user gave this app, which would also cut off their other Google connectors.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from control_plane.connectors import http as provider_http
from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, ReconnectRequired
from control_plane.connectors.oauth2 import OAuth2Connector
from core.config.settings import get_settings

logger = logging.getLogger(__name__)


def auth(ctx: ConnectorContext) -> dict[str, str]:
    return {"Authorization": f"Bearer {ctx.credentials['access_token']}"}


def check(response: httpx.Response) -> httpx.Response:
    """Like ``http.check``, and tells apart the two things a 403 from Google can mean."""
    if response.status_code == 403:
        error = provider_http.json_object(response).get("error")
        details = error.get("details") if isinstance(error, dict) else None
        reasons = {d.get("reason") for d in details or () if isinstance(d, dict)}
        if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons:
            raise ReconnectRequired("the permission was not granted")
        if "SERVICE_DISABLED" in reasons:
            logger.error("a Google API is not enabled in the Google project: %s", response.request.url.host)
    return provider_http.check(response)


class GoogleConnector(OAuth2Connector):
    group = "google"
    authorize_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    #: A refresh token only comes with offline access, and only reliably with the consent screen.
    authorize_params = {"access_type": "offline", "prompt": "consent"}

    def client_id(self) -> str | None:
        return get_settings().google_oauth_client_id

    def client_secret(self) -> str | None:
        return get_settings().google_oauth_client_secret

    def configured(self, account=None) -> bool:  # noqa: ANN001
        return bool(self.client_id() and self.client_secret())


class GoogleSuite(GoogleConnector):
    """Several Google services in one sign-in, asking for exactly their permissions.

    Never stored as an account: each service gets its own, with its own copy of
    the tokens, so that each can be removed or reconnected by itself.
    """

    name = "Google"

    def __init__(self, members: list[GoogleConnector]) -> None:
        self.members = members
        self.id = f"{self.group}:{','.join(m.id for m in members)}"
        self.scopes = tuple(dict.fromkeys(scope for m in members for scope in m.scopes))

    def tools(self, account: Any = None) -> list[ConnectorTool]:
        return []

    def parts(self, credentials: dict[str, Any]) -> list[Connector]:
        """What was ticked is connected; the rest is reported as left out."""
        return [part for member in self.members for part in member.parts(credentials)]
