"""Connected accounts: storage, encryption, token refresh, health (ARCHITECTURE §7.1).

Tokens and keys are one JSON object, encrypted with the credential vault
(``control_plane.crypto``) and decrypted only to run a tool. Every query names
the workspace explicitly as well as running inside its scope.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane import crypto
from control_plane.connectors import http as provider_http
from control_plane.connectors import registry
from control_plane.connectors.base import (
    Connection,
    Connector,
    ConnectorTool,
    OAuthContext,
    ReconnectRequired,
)
from control_plane.db.models import ConnectorAccount, ToolPolicy, Workspace
from control_plane.db.session import session_scope
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.tenancy import require_tenant_scope
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

CONNECTED, PENDING, ERROR = "connected", "pending", "error"
#: Refresh this long before a token expires, so it cannot expire mid-request.
REFRESH_EARLY = timedelta(seconds=90)

RECONNECT_TEXT = "needs reconnecting in the dashboard"


class AccountConflict(ValueError):
    """The account cannot be added. The message is for the user."""


def seal(credentials: dict[str, Any]) -> str | None:
    return crypto.encrypt(json.dumps(credentials)) if credentials else None


def unseal(account: ConnectorAccount) -> dict[str, Any]:
    if not account.ciphertext:
        return {}
    try:
        return json.loads(crypto.decrypt(account.ciphertext))
    except (crypto.VaultError, ValueError) as exc:
        # Encrypted under another MASTER_KEY: only connecting again helps.
        raise ReconnectRequired("stored credentials cannot be read") from exc


@dataclass(frozen=True)
class BoundTool:
    """A tool together with the account it acts on."""

    connector: Connector
    account: ConnectorAccount
    #: None only for a connector's own test, which belongs to no tool.
    tool: ConnectorTool | None


async def list_accounts(
    session: AsyncSession, *, connector_id: str | None = None
) -> list[ConnectorAccount]:
    stmt = select(ConnectorAccount).where(
        ConnectorAccount.workspace_id == require_tenant_scope().workspace_id
    )
    if connector_id:
        stmt = stmt.where(ConnectorAccount.connector_id == connector_id)
    stmt = stmt.order_by(ConnectorAccount.created_at, ConnectorAccount.id)
    return list((await session.execute(stmt)).scalars())


def tools_of(accounts: list[ConnectorAccount]) -> dict[str, BoundTool]:
    """Every tool of these accounts by name. Pending accounts and flagged-off connectors have none.

    An account in ``error`` keeps its tools, so the caller hears that it needs
    reconnecting instead of the tool silently disappearing.
    """
    found: dict[str, BoundTool] = {}
    for account in accounts:
        if account.status not in (CONNECTED, ERROR):
            continue
        connector = registry.available(account.connector_id)
        if connector is None:
            continue
        for tool in connector.tools(account):
            if tool.name in found:
                logger.error("connector tool %s is defined twice in one workspace", tool.name)
                continue
            found[tool.name] = BoundTool(connector, account, tool)
    return found


async def ensure_internal(session: AsyncSession, *, user_id: str | None) -> None:
    """Give the workspace its accounts of our own connectors, which make them
    enabled like any other. They belong to the workspace's owner, or to ``user_id`` when it has none."""
    wanted = registry.internal()
    if not wanted:
        return
    workspace_id = require_tenant_scope().workspace_id
    have = set(
        (
            await session.execute(
                select(ConnectorAccount.connector_id).where(
                    ConnectorAccount.workspace_id == workspace_id,
                    ConnectorAccount.connector_id.in_([c.id for c in wanted]),
                )
            )
        ).scalars()
    )
    missing = [c for c in wanted if c.id not in have]
    if not missing:
        return
    workspace = await session.get(Workspace, workspace_id)
    owner = workspace.owner_user_id if workspace else None
    if not (owner or user_id):
        return
    for connector in missing:
        # Two calls may start at once.
        await session.execute(
            pg_insert(ConnectorAccount)
            .values(
                workspace_id=workspace_id, connector_id=connector.id, user_id=owner or user_id,
                auth_kind=connector.auth_kind,
            )
            .on_conflict_do_nothing()
        )


async def save(
    session: AsyncSession,
    connector: Connector,
    connection: Connection,
    *,
    user_id: str,
    scopes: list[str] | None = None,
) -> ConnectorAccount:
    """Store a new connection. A single-account connector replaces its account."""
    workspace_id = require_tenant_scope().workspace_id
    # One connect at a time, or two could both pass the checks below.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"connect:{workspace_id}:{connector.id}", 0)))
    )
    existing = await list_accounts(session, connector_id=connector.id)
    account = None
    if connector.max_accounts == 1:
        account = existing[0] if existing else None
    elif any(a.account_label == connection.label for a in existing):
        raise AccountConflict(f"You already have one called '{connection.label}'. Remove it first.")
    elif len(existing) >= connector.max_accounts:
        raise AccountConflict(f"You can have at most {connector.max_accounts} of these.")

    if account is None:
        account = ConnectorAccount(workspace_id=workspace_id, connector_id=connector.id, settings={})
        session.add(account)
    account.user_id = user_id
    account.auth_kind = connector.auth_kind
    account.status = connection.status
    account.account_label = connection.label[:160]
    account.external_account_id = connection.external_account_id
    # Kept across a reconnect, e.g. the spreadsheet the first connection created.
    account.settings = {**(account.settings or {}), **connection.settings}
    account.ciphertext = seal(connection.credentials)
    account.scopes = scopes or []
    account.expires_at = _expiry(connection.credentials)
    account.last_error = None
    account.last_error_at = None
    account.error_count = 0
    await session.flush()
    return account


async def remove(session: AsyncSession, account_id: str) -> ConnectorAccount | None:
    """Delete an account and its credentials. None if it is not this workspace's."""
    workspace_id = require_tenant_scope().workspace_id
    account = (
        await session.execute(
            select(ConnectorAccount).where(
                ConnectorAccount.id == account_id, ConnectorAccount.workspace_id == workspace_id
            )
        )
    ).scalar_one_or_none()
    if account is None:
        return None
    adapter = registry.get(account.connector_id)  # even if its flag is off now
    connector = adapter() if adapter else None
    if connector is not None:
        await connector.on_removed(session, account)
    if connector is not None and connector.max_accounts > 1:
        # Its tool names are gone with it. A later account of the same name must
        # not inherit "auto".
        names = [tool.name for tool in connector.tools(account)]
        await session.execute(
            delete(ToolPolicy).where(
                ToolPolicy.workspace_id == workspace_id,
                ToolPolicy.connector_id == connector.id,
                ToolPolicy.tool_name.in_(names),
            )
        )
    await session.delete(account)
    await session.flush()
    return account


def _expiry(credentials: dict[str, Any]) -> datetime | None:
    at = credentials.get("expires_at")
    return datetime.fromtimestamp(at, tz=timezone.utc) if at else None


#: Refreshes in progress. A task nobody refers to can be garbage collected.
_refreshing: set[asyncio.Task[dict[str, Any]]] = set()


async def fresh_credentials(
    connector: Connector,
    account: ConnectorAccount,
    *,
    clock: Clock = system_clock,
    rejected_token: str | None = None,
) -> dict[str, Any]:
    """Decrypted credentials, refreshed first when the access token is expiring.

    ``rejected_token`` is an access token the provider just refused: refresh
    even if it looks valid, unless somebody else already has. The row stays
    locked meanwhile, because some providers invalidate the old refresh token
    the moment a new one is issued. Raises :class:`ReconnectRequired` when the
    user has to act, after recording that on the account.

    Runs to its end even if the caller gives up: once the provider has issued a
    new refresh token the old one may be dead, so the new one must be stored.
    """
    task = asyncio.create_task(_fresh(connector, account, clock, rejected_token))
    _refreshing.add(task)
    task.add_done_callback(_refreshed)
    return await asyncio.shield(task)


def _refreshed(task: asyncio.Task[dict[str, Any]]) -> None:
    _refreshing.discard(task)
    if not task.cancelled():
        task.exception()  # seen; whoever waits gets it, if anybody still does


async def _fresh(
    connector: Connector, account: ConnectorAccount, clock: Clock, rejected_token: str | None
) -> dict[str, Any]:
    failed: ReconnectRequired | None = None
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ConnectorAccount)
                .where(
                    ConnectorAccount.id == account.id,
                    ConnectorAccount.workspace_id == require_tenant_scope().workspace_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise ReconnectRequired("the account was removed")
        try:
            credentials = unseal(row)
            if connector.auth_kind != "oauth":
                return credentials
            expiry = _expiry(credentials)
            expiring = expiry is not None and expiry <= clock.now() + REFRESH_EARLY
            rejected = rejected_token is not None and credentials.get("access_token") == rejected_token
            if expiring or rejected:
                async with provider_http.client() as http:
                    credentials = await connector.refresh(OAuthContext(http=http, clock=clock), credentials)
                row.ciphertext = seal(credentials)
                row.expires_at = _expiry(credentials)
            return credentials
        except ReconnectRequired as exc:
            await mark_reconnect(session, row, clock=clock)
            failed = exc
    raise failed


async def mark_reconnect(session: AsyncSession, account: ConnectorAccount, *, clock: Clock) -> None:
    """The grant is gone: show it in the dashboard and tell the user (finding 20)."""
    if account.status != ERROR:
        await _emit_error(session, account)
    account.status = ERROR
    account.last_error = "The connection was refused or has expired. Reconnect it."
    account.last_error_at = clock.now()
    account.error_count = (account.error_count or 0) + 1


async def record_health(account_id: str, *, error: str | None, clock: Clock) -> None:
    """Remember the latest outcome. ``error`` is our own wording, never the provider's."""
    async with session_scope() as session:
        account = (
            await session.execute(
                select(ConnectorAccount).where(
                    ConnectorAccount.id == account_id,
                    ConnectorAccount.workspace_id == require_tenant_scope().workspace_id,
                )
            )
        ).scalar_one_or_none()
        if account is None:
            return
        if error is None:
            account.last_ok_at = clock.now()
            account.error_count = 0
            if account.status != ERROR:
                account.last_error = None
        else:
            account.last_error = error
            account.last_error_at = clock.now()
            account.error_count = (account.error_count or 0) + 1


async def _emit_error(session: AsyncSession, account: ConnectorAccount) -> None:
    await outbox.emit(
        session,
        EventType.CONNECTOR_ERROR,
        subject_type="connector_account",
        subject_id=account.id,
        payload={"connector_id": account.connector_id, "account_label": account.account_label},
    )
