"""Shared FastAPI dependencies.

Three kinds of caller reach this API and they must not be confused with one
another:

* a **tenant** - a customer signed in to the dashboard. Established by
  :func:`resolve_scope` from their verified token.
* a **platform admin** - you. Reads across all workspaces on purpose, which is
  the deliberate exception to that filtering and therefore its own dependency
  rather than a flag checked inside a tenant-scoped handler.
* a **service** - the worker. Internal, not a person: ``SERVICE_TOKEN`` opens
  ``/internal/v1``, and anything about one call also needs that call's token
  (:func:`require_call`).

``api/registry.py`` attaches one of these to every router, so a new route is
authenticated without its author doing anything.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.auth import get_auth_provider
from control_plane.auth.base import AuthError
from control_plane.crypto import hash_api_key
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call, Workspace
from control_plane.db.session import get_session
from control_plane.security.calltoken import call_token_matches
from control_plane.security.client_ip import resolve_client_ip
from control_plane.security.service import secret_matches
from control_plane.services.users import resolve_user, workspace_for_identity
from core.config.settings import get_settings

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
#  Tenant scope
# --------------------------------------------------------------------------- #

#: How a scope was established. Recorded because "which workspace" and "how did
#: we decide that" are different questions, and the second one is what an audit
#: log needs.
SOURCE_IDENTITY = "identity"
SOURCE_WORKSPACE_KEY = "workspace_key"
SOURCE_ADMIN_KEY = "admin_key"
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
    3. ``ADMIN_API_KEY``, for operator scripts - scoped to the default
       workspace and treated as platform staff.
    4. Nothing at all, only where :attr:`Settings.open_access` says so: local
       development with no identity provider configured.

    Anything else is a 401.

    Ordering matters. Identity comes first so that once a customer signs in, a
    stray admin key cannot silently widen their scope.
    """
    settings = get_settings()

    token = _bearer(authorization)
    if token and get_auth_provider() is not None:
        return await _scope_from_identity(session, token)

    if x_api_key:
        scope = await _scope_from_workspace_key(session, x_api_key)
        if scope is not None:
            return scope

    if secret_matches(x_api_key, settings.admin_api_key):
        return TenantScope(
            workspace_id=DEFAULT_WORKSPACE_ID,
            source=SOURCE_ADMIN_KEY,
            is_platform_admin=True,
        )

    if settings.open_access:
        return TenantScope(
            workspace_id=DEFAULT_WORKSPACE_ID,
            source=SOURCE_OPEN,
            is_platform_admin=True,
        )

    raise _unauthorised("Sign in to continue.")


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
) -> None:
    """Authenticate the worker calling back into the control plane.

    Closed while ``SERVICE_TOKEN`` is unset, in development too: what sits
    behind it includes every provider key in plain text.
    """
    expected = get_settings().service_token
    if not expected:
        logger.error("SERVICE_TOKEN is not set: refusing an internal request")
    if not secret_matches(x_service_token, expected):
        raise _unauthorised("Invalid or missing service credentials.")


async def require_call(
    call_id: str,
    session: AsyncSession = Depends(get_session),
    x_call_token: str | None = Header(default=None),
) -> Call:
    """The call in the path, if ``X-Call-Token`` is the token minted for it.

    An unknown call and a wrong token get the same answer, so call ids cannot
    be probed.
    """
    call = await session.get(Call, call_id)
    if call is None or not call_token_matches(x_call_token, call.call_token_hash):
        raise _unauthorised("Invalid or missing call token.")
    return call


async def client_ip(request: Request) -> str | None:
    """The caller's real address, for rate limits and audit (§9.2)."""
    settings = get_settings()
    return resolve_client_ip(
        request.headers,
        request.client.host if request.client else None,
        proxy_secret=settings.proxy_secret,
        trusted_proxies=settings.trusted_proxy_list,
    )


#: Handler-friendly aliases.
Scope = Annotated[TenantScope, Depends(resolve_scope)]
AdminScope = Annotated[TenantScope, Depends(require_platform_admin)]
#: The call named in the path, proven by its own token.
WorkerCall = Annotated[Call, Depends(require_call)]
ClientIP = Annotated[str | None, Depends(client_ip)]
