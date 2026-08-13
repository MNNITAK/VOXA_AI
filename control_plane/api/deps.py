"""Shared FastAPI dependencies.

Three kinds of caller reach this API and they must not be confused with one
another:

* a **tenant** - a customer signed in to the dashboard, or holding a workspace
  API key. Every query they make is filtered to their own workspace.
* a **platform admin** - you. Reads across all workspaces on purpose, which is
  the deliberate exception to that filtering and therefore its own dependency
  rather than a flag checked inside a tenant-scoped handler.
* a **service** - the worker reporting call progress. Internal, not a person,
  and scoped by the data it carries rather than by a signed-in identity.

:func:`require_api_key` is kept exactly as it was so existing deployments, the
dashboard proxy and the worker keep working unchanged while routes migrate.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.auth import get_auth_provider
from control_plane.auth.base import AuthError
from control_plane.crypto import hash_api_key
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Workspace
from control_plane.db.session import get_session
from control_plane.services.users import resolve_user, workspace_for_identity
from core.config.settings import get_settings

logger = logging.getLogger(__name__)


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Authenticate dashboard → API requests.

    Enforced only when ``API_KEY`` is configured, so local development works
    with no setup. Startup validation warns loudly when a production
    environment leaves it unset - see :meth:`Settings.validate_for_runtime`.
    """
    expected = get_settings().api_key
    if not expected:
        return

    # Constant-time compare: a naive `!=` leaks key length and prefix through
    # timing, which is cheap to avoid.
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


# --------------------------------------------------------------------------- #
#  Tenant scope
# --------------------------------------------------------------------------- #

#: How a scope was established. Recorded because "which workspace" and "how did
#: we decide that" are different questions, and the second one is what an audit
#: log needs.
SOURCE_IDENTITY = "identity"
SOURCE_WORKSPACE_KEY = "workspace_key"
SOURCE_GLOBAL_KEY = "global_key"
SOURCE_OPEN = "unauthenticated"


@dataclass(frozen=True)
class TenantScope:
    """Who is asking, and which workspace their queries are confined to.

    Frozen so a handler cannot widen its own scope part-way through a request.
    """

    workspace_id: str
    source: str
    user_id: str | None = None
    role: str = ""
    is_platform_admin: bool = False


def _unauthorised(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def _scope_from_identity(session: AsyncSession, token: str) -> TenantScope:
    provider = get_auth_provider()
    assert provider is not None  # caller checked

    try:
        identity = await provider.verify(token)
    except AuthError as exc:
        # Deliberately not echoing the reason: "expired" vs "bad signature" vs
        # "wrong issuer" is useful to an attacker probing the setup and useless
        # to a legitimate client, which can only re-authenticate either way.
        logger.info("token rejected: %s", exc)
        raise _unauthorised("Invalid or expired token.") from exc

    user = await resolve_user(session, identity)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This account is disabled."
        )

    # Platform staff are excluded from provisioning: they legitimately have no
    # organisation, and giving them a personal tenant would hide the fact that
    # their reach comes from the admin dependency, not from a workspace.
    workspace = await workspace_for_identity(
        session,
        identity,
        auto_provision=get_settings().auto_provision_workspace
        and not user.is_platform_admin,
    )
    if workspace is None:
        # A platform admin legitimately has no organisation of their own, so
        # they are scoped to the default workspace and rely on the admin
        # dependency for cross-tenant reads. A customer without a mapped
        # workspace has nothing to read yet, and must not be handed someone
        # else's - so this is a 403, never a fallback.
        if user.is_platform_admin:
            return TenantScope(
                workspace_id=DEFAULT_WORKSPACE_ID,
                source=SOURCE_IDENTITY,
                user_id=user.id,
                role=identity.org_role,
                is_platform_admin=True,
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No workspace is linked to your organisation yet.",
        )

    if not workspace.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This workspace is suspended."
        )

    return TenantScope(
        workspace_id=workspace.id,
        source=SOURCE_IDENTITY,
        user_id=user.id,
        role=identity.org_role,
        is_platform_admin=user.is_platform_admin,
    )


async def _scope_from_workspace_key(session: AsyncSession, raw_key: str) -> TenantScope | None:
    """Match a presented key against a workspace's stored hash.

    This is what finally uses ``Workspace.api_key_hash``, whose docstring has
    always claimed it scopes every request while nothing read it.
    """
    workspace = (
        await session.execute(
            select(Workspace).where(Workspace.api_key_hash == hash_api_key(raw_key))
        )
    ).scalar_one_or_none()

    if workspace is None:
        return None
    if not workspace.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This workspace is suspended."
        )
    return TenantScope(workspace_id=workspace.id, source=SOURCE_WORKSPACE_KEY)


async def resolve_scope(
    session: AsyncSession = Depends(get_session),
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> TenantScope:
    """Establish the calling tenant, in order of specificity.

    1. A verified bearer token, when an identity provider is configured.
    2. A workspace API key.
    3. The global ``API_KEY``, which is the single-tenant operator - scoped to
       the default workspace and treated as platform staff, because that is
       exactly what it already grants today.
    4. No ``API_KEY`` configured at all: unauthenticated local development,
       which is the current documented behaviour and must keep working.

    Ordering matters. Identity comes first so that once a customer signs in, a
    stray global key in an environment variable cannot silently widen their
    scope.
    """
    settings = get_settings()

    token = _bearer(authorization)
    if token and get_auth_provider() is not None:
        return await _scope_from_identity(session, token)

    if x_api_key:
        scope = await _scope_from_workspace_key(session, x_api_key)
        if scope is not None:
            return scope

    if settings.api_key:
        if x_api_key and secrets.compare_digest(x_api_key, settings.api_key):
            return TenantScope(
                workspace_id=DEFAULT_WORKSPACE_ID,
                source=SOURCE_GLOBAL_KEY,
                is_platform_admin=True,
            )
        raise _unauthorised("Invalid or missing credentials.")

    # No API_KEY set: the API is open, as it is today. Unchanged behaviour, and
    # `validate_for_runtime()` already warns about it in production.
    return TenantScope(
        workspace_id=DEFAULT_WORKSPACE_ID,
        source=SOURCE_OPEN,
        is_platform_admin=True,
    )


async def require_platform_admin(
    scope: TenantScope = Depends(resolve_scope),
) -> TenantScope:
    """Gate cross-tenant routes.

    A separate dependency rather than a role check inside a tenant handler: the
    two answer different questions, and conflating them is how an admin bypass
    becomes a tenant bypass. A route either filters by workspace or it does not,
    and that is visible in its signature.
    """
    if not scope.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Platform administrators only."
        )
    return scope


async def require_service_token(
    x_service_token: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    """Authenticate the worker calling back into the control plane.

    Falls back to the global ``API_KEY`` when no dedicated service token is
    configured, because that is what the worker sends today and A3 must not
    break it. A5 introduces the dedicated token and moves the worker onto it.
    """
    settings = get_settings()
    expected = settings.service_token or settings.api_key
    if not expected:
        return

    presented = x_service_token or x_api_key
    if not presented or not secrets.compare_digest(presented, expected):
        raise _unauthorised("Invalid or missing service credentials.")


#: Handler-friendly aliases.
Scope = Annotated[TenantScope, Depends(resolve_scope)]
AdminScope = Annotated[TenantScope, Depends(require_platform_admin)]
