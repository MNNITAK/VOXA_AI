"""OAuth 2.0 authorization code flow with PKCE (ARCHITECTURE §7.1, finding 9).

The round trip is bound to the browser that started it three ways: the state
must exist for the signed-in user, the ``voxa_oauth_nonce`` cookie must match
the hash stored with it, and it works once within ten minutes. Without this, an
attacker could finish *their* authorization in a victim's session and receive
what the victim's assistant writes.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
from abc import abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete, select, update

from control_plane.connectors import accounts, audit, registry
from control_plane.connectors import http as provider_http
from control_plane.connectors.base import (
    Connection,
    Connector,
    ConnectorContext,
    OAuthContext,
    ReconnectRequired,
)
from control_plane.db.models import ConnectorAccount, OAuthState
from control_plane.db.session import session_scope
from control_plane.tenancy import require_tenant_scope
from core.config.enums import Principal
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

COOKIE = "voxa_oauth_nonce"
STATE_TTL = timedelta(minutes=10)
CALLBACK_PATH = "/connectors/callback"
DEFAULT_REDIRECT = "/connectors"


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

    def configured(self) -> bool:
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
        if missing := set(self.scopes) - set(bundle["scope"].split()):
            logger.info("%s connected without scopes %s", self.id, sorted(missing))
            raise OAuthError(
                f"{self.name} needs every permission on its consent screen. Please try again and tick them all."
            )
        return bundle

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


# --------------------------------------------------------------------------- #
#  The round trip
# --------------------------------------------------------------------------- #


def redirect_uri() -> str:
    """The dashboard page the provider returns to. Must be registered there exactly."""
    settings = get_settings()
    if settings.public_base_url:
        base = settings.public_base_url.rstrip("/")
    elif settings.domain:
        base = f"https://{settings.domain}"
    elif settings.is_local:
        # Spotify refuses "localhost"; the loopback address is accepted by all.
        base = "http://127.0.0.1:3000"
    else:
        raise OAuthError("This server has no public address configured (DOMAIN).")
    return base + CALLBACK_PATH


def safe_redirect(path: str | None) -> str:
    """A path on our own dashboard, or the default. Never another site."""
    if path and re.fullmatch(r"/(?![/\\])[A-Za-z0-9\-._~/?=&%]*", path) and len(path) <= 500:
        return path
    return DEFAULT_REDIRECT


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Started:
    authorization_url: str
    #: For the HttpOnly cookie. Only its hash is stored.
    nonce: str


async def start(
    connector: Connector, *, user_id: str, redirect_to: str | None, clock: Clock = system_clock
) -> Started:
    workspace_id = require_tenant_scope().workspace_id
    callback = redirect_uri()
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    now = clock.now()
    async with session_scope() as session:
        # Keep the table small: nothing needs a state once it is a day old.
        await session.execute(
            delete(OAuthState).where(
                OAuthState.workspace_id == workspace_id, OAuthState.expires_at < now - timedelta(days=1)
            )
        )
        session.add(
            OAuthState(
                state=state,
                workspace_id=workspace_id,
                user_id=user_id,
                connector_id=connector.id,
                code_verifier=verifier,
                cookie_nonce_hash=_hash(nonce),
                redirect_to=safe_redirect(redirect_to),
                created_at=now,
                expires_at=now + STATE_TTL,
            )
        )
    url = connector.authorization_url(state=state, code_challenge=challenge, redirect_uri=callback)
    return Started(url, nonce)


@dataclass(frozen=True)
class Completed:
    account: ConnectorAccount
    redirect_to: str


async def complete(
    *,
    user_id: str,
    state: str,
    code: str | None,
    cookie: str | None,
    clock: Clock = system_clock,
) -> Completed:
    """Finish a round trip, or raise :class:`OAuthError`. Run in the user's scope.

    Every mismatch gives the same answer and an audit row with the real reason.
    """
    row, problem = await _redeem(user_id=user_id, state=state, cookie=cookie, now=clock.now())
    if problem is None and not code:
        problem = "refused_at_provider"
    if row is None or problem is not None:
        await _audit(user_id, row.connector_id if row else "unknown", "denied", problem)
        if problem == "refused_at_provider":
            raise OAuthError("The connection was cancelled.")
        raise OAuthError("This connection link is not valid any more. Start again from the Connectors page.")

    connector = registry.available(row.connector_id)
    if connector is None:
        raise OAuthError("This connector is not available.")

    try:
        async with provider_http.client() as http:
            credentials = await connector.exchange_code(
                OAuthContext(http=http, clock=clock),
                code=code,
                code_verifier=row.code_verifier or "",
                redirect_uri=redirect_uri(),
            )
            async with session_scope() as session:
                account = await accounts.save(
                    session,
                    connector,
                    Connection(credentials=credentials),
                    user_id=user_id,
                    scopes=credentials["scope"].split(),
                )
            await _after_connect(connector, account, credentials, http, clock)
    except OAuthError:
        await _audit(user_id, connector.id, "failed", "exchange_failed")
        raise
    except httpx.HTTPError as exc:
        await _audit(user_id, connector.id, "failed", "provider_unreachable")
        raise OAuthError(f"{connector.name} could not be reached. Please try again.") from exc
    await _audit(user_id, connector.id, "executed", None)
    return Completed(account, safe_redirect(row.redirect_to))


async def _redeem(
    *, user_id: str, state: str, cookie: str | None, now: datetime
) -> tuple[OAuthState | None, str | None]:
    """The state row, spent, and what is wrong with it."""
    workspace_id = require_tenant_scope().workspace_id
    async with session_scope() as session:
        # Another workspace's state looks exactly like an unknown one.
        row = (
            await session.execute(
                select(OAuthState)
                .where(OAuthState.state == state, OAuthState.workspace_id == workspace_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            return None, "unknown_state"
        if row.user_id != user_id:
            return row, "other_user"
        if row.consumed_at is not None:
            return row, "already_used"
        # Spent on the first try, right or wrong, before the provider is contacted.
        await session.execute(update(OAuthState).where(OAuthState.state == state).values(consumed_at=now))
        if row.expires_at <= now:
            return row, "expired"
        if not cookie or not secrets.compare_digest(_hash(cookie), row.cookie_nonce_hash):
            return row, "cookie_mismatch"
        return row, None


async def _after_connect(
    connector: Connector, account: ConnectorAccount, credentials: dict[str, Any], http: httpx.AsyncClient, clock: Clock
) -> None:
    """Let the adapter prepare the account. Failing here does not undo the connection."""
    ctx = ConnectorContext(
        workspace_id=account.workspace_id,
        user_id=account.user_id,
        principal=Principal.USER,
        account=account,
        credentials=credentials,
        http=http,
        clock=clock,
    )
    try:
        added = await connector.on_connected(ctx)
    except Exception as exc:  # noqa: BLE001 - reported by the connector's test button
        logger.warning("%s: setup after connecting failed with %s", connector.id, type(exc).__name__)
        return
    if added:
        async with session_scope() as session:
            account.settings = {**(account.settings or {}), **added}
            await session.merge(account)


async def _audit(user_id: str, connector_id: str, decision: str, reason: str | None) -> None:
    async with session_scope() as session:
        audit.record(
            session,
            workspace_id=require_tenant_scope().workspace_id,
            connector_id=connector_id,
            tool_name="oauth.complete",
            tier="write",
            decision=decision,
            reason=reason,
            user_id=user_id,
        )
