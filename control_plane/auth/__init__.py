"""Identity provider selection.

``AUTH_PROVIDER`` decides which backend verifies dashboard sign-ins. The default
is ``none``: local development runs with no user identity. Every other
environment must configure ``clerk`` or the API refuses to start.
"""

from __future__ import annotations

import functools
import logging

from control_plane.auth.base import AuthError, AuthIdentity, AuthProvider
from control_plane.auth.stub import StubAuthProvider
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

__all__ = [
    "AuthError",
    "AuthIdentity",
    "AuthProvider",
    "StubAuthProvider",
    "get_auth_provider",
    "reset_auth_provider",
]


def _jwks_url_for(issuer: str | None, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    if not issuer:
        return None
    return f"{issuer.rstrip('/')}/.well-known/jwks.json"


@functools.lru_cache(maxsize=1)
def get_auth_provider() -> AuthProvider | None:
    """The configured provider, or ``None`` when identity is disabled.

    ``None`` is a first-class answer rather than a null-object: routes must be
    able to tell "identity is switched off, fall back to the API key" from
    "identity is on and this caller failed it". Collapsing those would let a
    misconfiguration read as a successful anonymous sign-in.
    """
    settings = get_settings()
    mode = settings.auth_mode

    if mode == "none":
        return None

    if mode == "stub":
        return StubAuthProvider()

    if mode == "clerk":
        jwks_url = _jwks_url_for(settings.auth_issuer, settings.auth_jwks_url)
        if not jwks_url:
            # Failing closed: an identity provider that cannot verify anything
            # must not silently downgrade to accepting everything.
            logger.error(
                "AUTH_PROVIDER=clerk needs AUTH_ISSUER or AUTH_JWKS_URL. "
                "Identity is disabled until one is set."
            )
            return None

        parties = settings.authorized_party_list
        if not parties and not settings.is_local:
            logger.error(
                "AUTH_PROVIDER=clerk needs AUTH_AUTHORIZED_PARTIES. "
                "Identity is disabled until it is set."
            )
            return None

        # Imported lazily so the JWT dependency is only required by deployments
        # that actually verify tokens.
        from control_plane.auth.clerk import ClerkAuthProvider

        return ClerkAuthProvider(
            jwks_url=jwks_url,
            issuer=settings.auth_issuer,
            audience=settings.auth_audience,
            authorized_parties=parties,
        )

    return None


def reset_auth_provider() -> None:
    """Drop the cached provider. For tests that switch configuration."""
    get_auth_provider.cache_clear()
