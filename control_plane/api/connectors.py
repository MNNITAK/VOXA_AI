"""Connected accounts, tool policies and the tool audit of the signed-in user (ARCHITECTURE §7, §12).

Every handler works through :func:`_tenant`: a session inside the caller's
workspace scope. Secrets only travel inwards; the API never returns one, except
a webhook's signing secret or a Telegram link, once, when they are created.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.connectors import accounts, audit, executor, oauth, policy, registry
from control_plane.connectors import http as provider_http
from control_plane.connectors.base import (
    Connector,
    ConnectorContext,
    ConnectorTool,
    OAuthContext,
    PolicyMode,
    RiskTier,
)
from control_plane.connectors.schema import InvalidArguments, validate
from control_plane.db.models import ConnectorAccount, ToolAudit, ToolPolicy
from control_plane.db.session import session_scope
from control_plane.security import ratelimit
from control_plane.tenancy import with_scope
from core.config.enums import Principal
from core.config.settings import get_settings
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(tags=["connectors"])

#: Each of these can contact an outside service, per workspace and hour.
CONNECTS_PER_HOUR = 30
TESTS_PER_HOUR = 60


@asynccontextmanager
async def _tenant(scope: Scope) -> AsyncIterator[AsyncSession]:
    with with_scope(scope.workspace_id, user_id=scope.user_id):
        async with session_scope() as session:
            yield session


def _user(scope: Scope) -> str:
    """Accounts belong to a person, so an operator key or an open install cannot own one."""
    if not scope.user_id:
        raise HTTPException(403, "Sign in with your own account to use connectors.")
    return scope.user_id


def _connector(connector_id: str) -> Connector:
    connector = registry.available(connector_id)
    if connector is None or connector.internal:
        raise HTTPException(404, "Unknown connector.")
    return connector


async def _limit(scope: Scope, what: str, limit: int) -> None:
    async with _tenant(scope) as session:
        ok = await ratelimit.hit(
            session,
            f"{what}:{scope.workspace_id}",
            limit=limit,
            window_s=ratelimit.HOUR_S,
            now=system_clock.now(),
        )
    if not ok:
        raise HTTPException(429, "Too many attempts. Please try again in an hour.")


# --------------------------------------------------------------------------- #
#  Schemas
# --------------------------------------------------------------------------- #


class ToolOut(BaseModel):
    name: str
    description: str
    tier: RiskTier
    #: What happens when the assistant wants to use it.
    mode: PolicyMode
    #: Only the account's owner can use it on a call.
    personal: bool
    #: With other people only in calls of agents whose ``third_party_tools`` names it.
    agent_opt_in: bool


class AccountOut(BaseModel):
    id: str
    label: str
    #: ``connected``, ``pending`` (a step is left to do) or ``error`` (reconnect it).
    status: str
    needs_reconnect: bool
    scopes: list[str]
    settings: dict[str, Any]
    last_ok_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None
    created_at: datetime
    tools: list[ToolOut]


class ConnectorOut(BaseModel):
    id: str
    name: str
    description: str
    #: ``oauth`` connects through ``/oauth/start``; everything else through ``/connect``.
    auth_kind: str
    #: Connectors with the same group share one sign-in: ``google``.
    group: str | None
    #: False until the platform owner has added the app credentials.
    configured: bool
    max_accounts: int
    #: JSON Schema of the ``fields`` for ``/connect``.
    connect_schema: dict[str, Any]
    tools: list[ToolOut]
    accounts: list[AccountOut]


class ConnectIn(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)


class ConnectOut(BaseModel):
    account: AccountOut
    #: Shown this one time, e.g. a webhook's signing secret.
    show_once: dict[str, str]


class OAuthStartOut(BaseModel):
    authorization_url: str


class OAuthCompleteIn(BaseModel):
    state: str = Field(min_length=1, max_length=128)
    #: Absent when the user declined at the provider.
    code: str | None = Field(default=None, max_length=4_096)


class OAuthCompleteOut(BaseModel):
    #: ``google:gcal,gmail`` after connecting several Google services at once.
    connector_id: str
    redirect_to: str
    #: Names of the services connected, and of those whose permission was not given.
    connected: list[str]
    declined: list[str]


class TestIn(BaseModel):
    #: Needed only when the connector has several accounts.
    account_id: str | None = None


class TestOut(BaseModel):
    ok: bool
    message: str


class PolicyIn(BaseModel):
    #: ``*`` with a ``tool_name`` of ``tier:<risk tier>`` sets a default for every connector.
    connector_id: str = Field(max_length=48)
    #: A tool name, or ``*`` for every tool of the connector.
    tool_name: str = Field(default="*", max_length=64)
    mode: PolicyMode


class PoliciesIn(BaseModel):
    policies: list[PolicyIn] = Field(max_length=200)


class PolicyOut(BaseModel):
    connector_id: str
    tool_name: str
    tier: RiskTier
    mode: PolicyMode


class AuditOut(BaseModel):
    id: int
    occurred_at: datetime
    call_id: str | None
    connector_id: str
    tool_name: str
    tier: str
    principal: str | None
    decision: str
    reason: str | None
    args: dict[str, Any]
    result_summary: str | None
    latency_ms: int | None


def _tool_out(connector: Connector, tool: ConnectorTool, policies: list[ToolPolicy]) -> ToolOut:
    return ToolOut(
        name=tool.name,
        description=tool.description,
        tier=tool.tier,
        mode=policy.mode_for(tool, connector.id, policies),
        personal=tool.personal,
        agent_opt_in=tool.third_party_opt_in,
    )


def _account_out(connector: Connector, account: ConnectorAccount, policies: list[ToolPolicy]) -> AccountOut:
    return AccountOut(
        id=account.id,
        label=account.account_label,
        status=account.status,
        needs_reconnect=account.status == accounts.ERROR,
        scopes=account.scopes or [],
        settings={k: v for k, v in (account.settings or {}).items() if k not in connector.hidden_settings},
        last_ok_at=account.last_ok_at,
        last_error_at=account.last_error_at,
        last_error=account.last_error,
        created_at=account.created_at,
        tools=[_tool_out(connector, t, policies) for t in connector.tools(account)],
    )


async def _policies(session: AsyncSession, scope: Scope) -> list[ToolPolicy]:
    stmt = select(ToolPolicy).where(ToolPolicy.workspace_id == scope.workspace_id)
    return list((await session.execute(stmt)).scalars())


# --------------------------------------------------------------------------- #
#  Catalog and accounts
# --------------------------------------------------------------------------- #


@router.get("/connectors", response_model=list[ConnectorOut])
async def list_connectors(scope: Scope) -> list[ConnectorOut]:
    """The catalog, with this workspace's accounts and their health."""
    async with _tenant(scope) as session:
        mine = await accounts.list_accounts(session)
        policies = await _policies(session, scope)
    return [
        ConnectorOut(
            id=connector.id,
            name=connector.name,
            description=connector.description,
            auth_kind=connector.auth_kind,
            group=connector.group,
            configured=connector.configured(),
            max_accounts=connector.max_accounts,
            connect_schema=connector.connect_schema,
            tools=[_tool_out(connector, t, policies) for t in connector.tools()],
            accounts=[_account_out(connector, a, policies) for a in mine if a.connector_id == connector.id],
        )
        for connector in registry.catalog()
    ]


@router.post("/connectors/{connector_id}/connect", response_model=ConnectOut, status_code=201)
async def connect(connector_id: str, payload: ConnectIn, scope: Scope, response: Response) -> ConnectOut:
    """Connect anything that does not use OAuth."""
    user_id = _user(scope)
    connector = _connector(connector_id)
    if connector.auth_kind == "oauth":
        raise HTTPException(400, f"{connector.name} is connected by signing in to it.")
    try:
        validate(connector.connect_schema, payload.fields)
    except InvalidArguments as exc:
        raise HTTPException(422, f"{exc}.") from None
    await _limit(scope, "connect", CONNECTS_PER_HOUR)

    try:
        async with provider_http.client() as http:
            connection = await connector.connect(OAuthContext(http=http, clock=system_clock), payload.fields)
        async with _tenant(scope) as session:
            account = await accounts.save(session, connector, connection, user_id=user_id)
            _audit_change(session, scope, connector.id, "connect")
            policies = await _policies(session, scope)
    except accounts.AccountConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except (httpx.HTTPError, TimeoutError, provider_http.ProviderError):
        raise HTTPException(502, f"{connector.name} could not be reached. Please try again.") from None
    response.headers["Cache-Control"] = "no-store"
    return ConnectOut(account=_account_out(connector, account, policies), show_once=connection.show_once)


@router.post("/connectors/{connector_id}/test", response_model=TestOut)
async def test_connection(connector_id: str, scope: Scope, payload: TestIn | None = None) -> TestOut:
    """Check that a connected account works. Uses the same path as a tool, so it updates its health."""
    connector = _connector(connector_id)
    async with _tenant(scope) as session:
        mine = await accounts.list_accounts(session, connector_id=connector.id)
    wanted = payload.account_id if payload else None
    account = next((a for a in mine if wanted in (None, a.id)), None)
    if account is None:
        raise HTTPException(404, f"{connector.name} is not connected.")
    if account.status == accounts.PENDING:
        return TestOut(ok=False, message="Finish connecting first.")
    if not connector.configured(account):
        return TestOut(ok=False, message=f"{connector.name} is not set up on this platform yet.")
    await _limit(scope, "conntest", TESTS_PER_HOUR)

    ctx = ConnectorContext(
        workspace_id=scope.workspace_id,
        user_id=account.user_id,
        principal=Principal.USER,
        account=account,
        clock=system_clock,
    )
    with with_scope(scope.workspace_id, user_id=scope.user_id):
        result, _ = await executor.run_tool(accounts.BoundTool(connector, account, None), None, ctx)
    return TestOut(ok=result.ok, message=result.content)


@router.delete("/connectors/{connector_id}/accounts/{account_id}", status_code=204, response_model=None)
async def disconnect(connector_id: str, account_id: str, scope: Scope) -> None:
    """Delete an account and the credentials stored for it."""
    adapter = registry.get(connector_id)  # even if its flag is off now
    if adapter is not None and adapter.internal:
        raise HTTPException(404, "Unknown account.")
    async with _tenant(scope) as session:
        mine = await accounts.list_accounts(session, connector_id=connector_id)
        if not any(a.id == account_id for a in mine):
            raise HTTPException(404, "Unknown account.")
        await accounts.remove(session, account_id)
        _audit_change(session, scope, connector_id, "disconnect")


def _audit_change(session: AsyncSession, scope: Scope, connector_id: str, what: str) -> None:
    audit.record(
        session,
        workspace_id=scope.workspace_id,
        connector_id=connector_id,
        tool_name=f"account.{what}",
        tier=RiskTier.WRITE,
        decision="executed",
        user_id=scope.user_id,
    )


# --------------------------------------------------------------------------- #
#  OAuth
# --------------------------------------------------------------------------- #


@router.get("/connectors/{connector_id}/oauth/start", response_model=OAuthStartOut)
async def oauth_start(
    connector_id: str,
    scope: Scope,
    response: Response,
    redirect_to: str | None = Query(default=None, max_length=500),
    service: list[str] = Query(
        default_factory=list, max_length=10, description="With ``google`` only: what to connect, e.g. ``gcal``."
    ),
) -> OAuthStartOut:
    """Begin connecting an OAuth account. The browser then goes to ``authorization_url``.

    ``google`` connects several Google services in one sign-in: those named by
    ``service``. Only their permissions are asked for.
    """
    user_id = _user(scope)
    if connector_id == "google":
        if not service:
            raise HTTPException(422, "Choose at least one Google service.")
        connector = registry.connectable(f"google:{','.join(service)}")
        if connector is None:
            raise HTTPException(404, "Unknown connector.")
    else:
        connector = _connector(connector_id)
    if connector.auth_kind != "oauth":
        raise HTTPException(400, f"{connector.name} does not use OAuth.")
    if not connector.configured():
        raise HTTPException(409, f"{connector.name} is not set up on this platform yet.")
    await _limit(scope, "connect", CONNECTS_PER_HOUR)
    try:
        with with_scope(scope.workspace_id, user_id=user_id):
            started = await oauth.start(connector, user_id=user_id, redirect_to=redirect_to)
    except oauth.OAuthError as exc:
        raise HTTPException(503, str(exc)) from None
    response.set_cookie(
        oauth.COOKIE,
        started.nonce,
        max_age=int(oauth.STATE_TTL.total_seconds()),
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_settings().is_production,
    )
    response.headers["Cache-Control"] = "no-store"
    return OAuthStartOut(authorization_url=started.authorization_url)


@router.post("/connectors/oauth/complete", response_model=OAuthCompleteOut)
async def oauth_complete(
    payload: OAuthCompleteIn, scope: Scope, request: Request, response: Response
) -> OAuthCompleteOut:
    """Finish connecting. Called by the dashboard's callback page, in the user's own session."""
    user_id = _user(scope)
    try:
        with with_scope(scope.workspace_id, user_id=user_id):
            done = await oauth.complete(
                user_id=user_id,
                state=payload.state,
                code=payload.code,
                cookie=request.cookies.get(oauth.COOKIE),
            )
    except oauth.OAuthError as exc:
        raise HTTPException(400, str(exc)) from None
    response.delete_cookie(oauth.COOKIE, path="/")
    return OAuthCompleteOut(
        connector_id=done.connector_id,
        redirect_to=done.redirect_to,
        connected=done.connected,
        declined=done.declined,
    )


# --------------------------------------------------------------------------- #
#  Policies and audit
# --------------------------------------------------------------------------- #


@router.get("/tool-policies", response_model=list[PolicyOut])
async def list_policies(scope: Scope) -> list[PolicyOut]:
    """What the user set explicitly. Everything else follows its tier (see ``GET /connectors``)."""
    async with _tenant(scope) as session:
        return [_policy_out(p) for p in await _policies(session, scope)]


def _policy_out(row: ToolPolicy) -> PolicyOut:
    return PolicyOut(connector_id=row.connector_id, tool_name=row.tool_name, tier=row.tier, mode=row.mode)


def _tier_of(item: PolicyIn, mine: list[ConnectorAccount]) -> RiskTier:
    """The risk tier a setting is about: the highest one it covers."""
    if item.connector_id == policy.EVERY_CONNECTOR:
        tier = next((t for t in RiskTier if policy.tier_rule(t) == item.tool_name), None)
        if tier is None:
            raise HTTPException(404, "Unknown risk tier.")
        return tier
    connector = _connector(item.connector_id)
    known: dict[str, ConnectorTool] = {t.name: t for t in connector.tools()}
    for account in mine:
        if account.connector_id == connector.id:
            known.update({t.name: t for t in connector.tools(account)})
    if item.tool_name == "*":
        tiers = [t.tier for t in known.values()] or [RiskTier.READ]
        return max(tiers, key=policy.TIER_ORDER.__getitem__)
    if item.tool_name not in known:
        raise HTTPException(404, f"{connector.name} has no such tool.")
    return known[item.tool_name].tier


@router.put("/tool-policies", response_model=list[PolicyOut])
async def set_policies(payload: PoliciesIn, scope: Scope) -> list[PolicyOut]:
    """Set the mode of the listed tools; others keep theirs. The tier is ours, not the client's."""
    async with _tenant(scope) as session:
        mine = await accounts.list_accounts(session)
        existing = {(p.connector_id, p.tool_name): p for p in await _policies(session, scope)}
        for item in payload.policies:
            tier = _tier_of(item, mine)
            if tier is RiskTier.MONEY and item.mode is PolicyMode.AUTO:
                raise HTTPException(422, "Actions that spend money always need your confirmation.")
            row = existing.get((item.connector_id, item.tool_name))
            if row is None:
                row = ToolPolicy(
                    workspace_id=scope.workspace_id, connector_id=item.connector_id, tool_name=item.tool_name
                )
                existing[(item.connector_id, item.tool_name)] = row
                session.add(row)
            row.user_id = scope.user_id
            row.tier = tier.value
            row.mode = item.mode.value
        await session.flush()
        return [_policy_out(p) for p in existing.values()]


@router.get("/tool-audit", response_model=list[AuditOut])
async def list_audit(
    scope: Scope,
    call_id: str | None = Query(default=None, max_length=36),
    before_id: int | None = Query(default=None, description="Return rows older than this id."),
    limit: int = Query(default=50, ge=1, le=200),
    decision: Literal["allowed", "denied", "confirm_requested", "confirmed", "executed", "failed"] | None = None,
) -> list[AuditOut]:
    """Every decision about a tool, newest first."""
    stmt = select(ToolAudit).where(ToolAudit.workspace_id == scope.workspace_id)
    if call_id:
        stmt = stmt.where(ToolAudit.call_id == call_id)
    if before_id is not None:
        stmt = stmt.where(ToolAudit.id < before_id)
    if decision:
        stmt = stmt.where(ToolAudit.decision == decision)
    async with _tenant(scope) as session:
        rows = (await session.execute(stmt.order_by(ToolAudit.id.desc()).limit(limit))).scalars().all()
    return [
        AuditOut(
            id=r.id,
            occurred_at=r.occurred_at,
            call_id=r.call_id,
            connector_id=r.connector_id,
            tool_name=r.tool_name,
            tier=r.tier,
            principal=r.principal,
            decision=r.decision,
            reason=r.reason,
            args=r.args_redacted or {},
            result_summary=r.result_summary,
            latency_ms=r.latency_ms,
        )
        for r in rows
    ]
