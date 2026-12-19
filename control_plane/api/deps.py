"""Shared FastAPI dependencies.

Three kinds of caller reach this API and they must not be confused with one
another:

* a **tenant** - a customer signed in to the dashboard. Established by
  :func:`resolve_scope` from their verified token. Platform admins are tenants
  too, confined to their own workspace like everyone else.
* a **platform admin** on an ``/admin`` route. Works across all workspaces on
  purpose, which is the deliberate exception and therefore its own dependency
  (:func:`require_platform_admin`) rather than a flag checked inside a
  tenant-scoped handler.
* a **service** - the worker. Internal, not a person: ``SERVICE_TOKEN`` opens
  ``/internal/v1``, and anything about one call also needs that call's token
  (:func:`require_call`).

``api/registry.py`` attaches one of these to every router, so a new route is
authenticated without its author doing anything. Each also enters the matching
tenancy scope, which is what confines the route's queries: a handler reached
without one of them cannot read a tenant table at all.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane import tenancy
from control_plane.auth import get_auth_provider
from control_plane.auth.base import AuthError
from control_plane.crypto import hash_api_key
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call, Workspace
from control_plane.db.session import get_session
from control_plane.security.calltoken import call_token_matches
from control_plane.security.client_ip import resolve_client_ip
from control_plane.security.service import secret_matches
from control_plane.services.bootstrap import valid_timezone
from control_plane.services.users import resolve_user, workspace_for_identity
from control_plane.tenancy import system_scope
from control_plane.tenancy.middleware import enter_scope
from control_plane.tenancy.queries import locate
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

    #: Empty only for ``ADMIN_API_KEY``, which has no workspace and opens
    #: nothing but ``/admin``.
    workspace_id: str
    source: str
    user_id: str | None = None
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


async def _scope_from_identity(
    session: AsyncSession, token: str, timezone: str | None
) -> TenantScope:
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

    workspace = await workspace_for_identity(
        session,
        identity,
        user,
        auto_provision=get_settings().auto_provision_workspace,
        timezone=valid_timezone(timezone),
    )
    if workspace is None:
        # Never a fallback to some other workspace: guessing a tenant is how
        # one customer ends up reading another's data.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="There is no workspace for this account yet.",
        )

    if not workspace.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This workspace is suspended."
        )

    return TenantScope(
        workspace_id=workspace.id,
        source=SOURCE_IDENTITY,
        user_id=user.id,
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


async def identify(
    session: AsyncSession = Depends(get_session),
    x_api_key: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
    x_timezone: Annotated[str | None, Header()] = None,
) -> TenantScope:
    """Establish who is calling, in order of specificity.

    1. A verified bearer token, when an identity provider is configured.
    2. A workspace API key.
    3. ``ADMIN_API_KEY``, for operator scripts: platform staff, no workspace.
    4. Nothing at all, only where :attr:`Settings.open_access` says so: local
       development with no identity provider configured. Served as an admin in
       the ``default`` workspace.

    Anything else is a 401.

    Ordering matters. Identity comes first so that once a customer signs in, a
    stray admin key cannot silently widen their scope.
    """
    settings = get_settings()

    # Who someone is has to be looked up before there is a workspace to
    # confine the lookup to.
    with system_scope("sign-in"):
        token = _bearer(authorization)
        if token and get_auth_provider() is not None:
            return await _scope_from_identity(session, token, x_timezone)

        if x_api_key:
            scope = await _scope_from_workspace_key(session, x_api_key)
            if scope is not None:
                return scope

    if secret_matches(x_api_key, settings.admin_api_key):
        return TenantScope(workspace_id="", source=SOURCE_ADMIN_KEY, is_platform_admin=True)

    if settings.open_access:
        return TenantScope(
            workspace_id=DEFAULT_WORKSPACE_ID,
            source=SOURCE_OPEN,
            is_platform_admin=True,
        )

    raise _unauthorised("Sign in to continue.")


async def resolve_scope(scope: TenantScope = Depends(identify)) -> TenantScope:
    """Confine the rest of the request to the caller's workspace."""
    if not scope.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The operator key has no workspace: it opens /admin routes only.",
        )
    enter_scope(
        tenancy.Scope(
            workspace_id=scope.workspace_id,
            user_id=scope.user_id,
            is_admin=scope.is_platform_admin,
        )
    )
    return scope


async def require_platform_admin(scope: TenantScope = Depends(identify)) -> TenantScope:
    """Gate ``/admin`` routes, and let them work across workspaces.

    A separate dependency rather than a role check inside a tenant handler: the
    two answer different questions, and conflating them is how an admin bypass
    becomes a tenant bypass. A route either filters by workspace or it does not,
    and that is visible in which table of ``api/registry.py`` it sits.
    """
    if not scope.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Platform administrators only."
        )
    enter_scope(tenancy.SystemScope(reason=f"admin:{scope.user_id or scope.source}"))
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
    enter_scope(tenancy.SystemScope(reason="internal"))


async def require_call(
    call_id: str,
    session: AsyncSession = Depends(get_session),
    x_call_token: str | None = Header(default=None),
) -> Call:
    """The call in the path, if ``X-Call-Token`` is the token minted for it.

    An unknown call and a wrong token get the same answer, so call ids cannot
    be probed. From here on the request acts in that call's workspace.
    """
    call = await locate(session, Call, call_id)
    if call is None or not call_token_matches(x_call_token, call.call_token_hash):
        raise _unauthorised("Invalid or missing call token.")
    enter_scope(tenancy.Scope(workspace_id=call.workspace_id))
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
