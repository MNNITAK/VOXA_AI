"""Base for connectors that use OAuth 2.0: building the URL, exchanging and refreshing tokens.

The round trip that binds a connection to a user is in
:mod:`control_plane.connectors.oauth`.
"""

from __future__ import annotations

import logging
from abc import abstractmethod
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx

from control_plane.connectors import http as provider_http
from control_plane.connectors.base import Connector, OAuthContext, ReconnectRequired
from control_plane.db.models import ConnectorAccount
from core.utils.clock import Clock

logger = logging.getLogger(__name__)


class OAuthError(Exception):
    """The connection was not made. The message is for the user and gives no provider detail."""


class OAuth2Connector(Connector):
    """An OAuth provider described by its endpoints. Subclasses add tools."""

    auth_kind = "oauth"
    authorize_url: ClassVar[str]
    token_url: ClassVar[str]
    #: Extra query parameters of the authorization request.
    authorize_params: ClassVar[dict[str, str]] = {}

    @abstractmethod
    def client_id(self) -> str | None: ...

    def client_secret(self) -> str | None:
        """None for a provider whose PKCE flow takes no secret."""
        return None

    def configured(self, account: ConnectorAccount | None = None) -> bool:
        return bool(self.client_id())

    def authorization_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        query = {
            "client_id": self.client_id(),
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            **self.authorize_params,
        }
        return f"{self.authorize_url}?{urlencode(query)}"

    def _client_fields(self) -> dict[str, str]:
        fields = {"client_id": self.client_id() or ""}
        if secret := self.client_secret():
            fields["client_secret"] = secret
        return fields

    async def exchange_code(
        self, ctx: OAuthContext, *, code: str, code_verifier: str, redirect_uri: str
    ) -> dict[str, Any]:
        response = await ctx.http.post(
            self.token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                **self._client_fields(),
            },
        )
        if not response.is_success:
            logger.warning("%s refused a code exchange with %d", self.id, response.status_code)
            raise OAuthError(f"{self.name} did not accept the connection. Please try again.")
        bundle = self._bundle(response, ctx.clock, {})
        if not bundle.get("access_token") or not bundle.get("refresh_token"):
            raise OAuthError(f"{self.name} did not grant lasting access. Please try again.")
        if not self.parts(bundle):
            logger.info("%s was not granted all of its scopes", self.id)
            raise OAuthError(
                f"{self.name} needs every permission on its consent screen. Please try again and tick them all."
            )
        return bundle

    def parts(self, credentials: dict[str, Any]) -> list[Connector]:
        """The connectors these credentials are enough for. A user can untick permissions."""
        return [self] if set(self.scopes) <= set(credentials["scope"].split()) else []

    async def refresh(self, ctx: OAuthContext, credentials: dict[str, Any]) -> dict[str, Any]:
        if not credentials.get("refresh_token"):
            raise ReconnectRequired("no refresh token")
        response = await ctx.http.post(
            self.token_url,
            data={
                "grant_type": "refresh_token",
                "refresh_token": credentials["refresh_token"],
                **self._client_fields(),
            },
        )
        if response.is_success:
            bundle = self._bundle(response, ctx.clock, credentials)
            if bundle.get("access_token"):
                return bundle
            raise provider_http.ProviderError(response.status_code)
        if provider_http.json_object(response).get("error") == "invalid_grant":
            raise ReconnectRequired("invalid_grant")
        # An outage, or our own client settings: the user's grant is still good.
        logger.error("%s refused a token refresh with %d", self.id, response.status_code)
        raise provider_http.ProviderError(response.status_code)

    def _bundle(self, response: httpx.Response, clock: Clock, previous: dict[str, Any]) -> dict[str, Any]:
        body = provider_http.json_object(response)
        try:
            lifetime = int(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            lifetime = 3600
        return {
            "access_token": body.get("access_token"),
            # Often omitted on refresh, meaning "keep using the one you have".
            "refresh_token": body.get("refresh_token") or previous.get("refresh_token"),
            # Omitted means "as requested" (RFC 6749 §5.1).
            "scope": body.get("scope") or previous.get("scope") or " ".join(self.scopes),
            "expires_at": int(clock.now().timestamp()) + lifetime,
        }
