"""Read-backs waiting for the caller's yes (ARCHITECTURE §7.3 step 2).

A confirmation belongs to one call, one tool and one exact set of arguments.
Its token goes to the worker, never to the model. It works once, only after
the caller said yes, and only for a few minutes after they had heard it all.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import PendingConfirmation
from control_plane.tenancy import require_tenant_scope

#: How long after the read-back has ended a yes still counts.
TTL = timedelta(minutes=3)
#: How long a read-back may take to be heard: a long one, spoken three times.
MAX_OPEN = timedelta(minutes=15)


def args_hash(args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def request(
    session: AsyncSession,
    *,
    call_id: str,
    connector_id: str,
    tool_name: str,
    args: dict[str, Any],
    readback: str,
    now: datetime,
) -> str:
    """Store a read-back and return its token. Replaces the call's earlier one.

    Only one can be open, so a yes can only mean the last sentence read out.
    """
    workspace_id = require_tenant_scope().workspace_id
    await session.execute(
        update(PendingConfirmation)
        .where(
            PendingConfirmation.workspace_id == workspace_id,
            PendingConfirmation.call_id == call_id,
            PendingConfirmation.consumed_at.is_(None),
        )
        .values(consumed_at=now)
    )
    token = secrets.token_urlsafe(32)
    session.add(
        PendingConfirmation(
            workspace_id=workspace_id,
            call_id=call_id,
            connector_id=connector_id,
            tool_name=tool_name,
            args_hash=args_hash(args),
            readback=readback,
            token_hash=_hash(token),
            created_at=now,
            expires_at=now + MAX_OPEN,
        )
    )
    return token


def _open(call_id: str, token: str, now: datetime) -> tuple[Any, ...]:
    return (
        PendingConfirmation.workspace_id == require_tenant_scope().workspace_id,
        PendingConfirmation.call_id == call_id,
        PendingConfirmation.token_hash == _hash(token),
        PendingConfirmation.consumed_at.is_(None),
        PendingConfirmation.expires_at > now,
    )


async def find(
    session: AsyncSession, *, call_id: str, token: str, now: datetime
) -> PendingConfirmation | None:
    stmt = select(PendingConfirmation).where(*_open(call_id, token, now)).with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


def too_late(pending: PendingConfirmation, waited_s: float | None, now: datetime) -> bool:
    """``waited_s``: since the read-back ended. Without it, since it was written."""
    return (timedelta(seconds=waited_s) if waited_s is not None else now - pending.created_at) > TTL


async def consume(
    session: AsyncSession,
    *,
    call_id: str,
    token: str,
    tool_name: str,
    args: dict[str, Any],
    now: datetime,
) -> str | None:
    """Use up a confirmed token for exactly this action. Atomic: it works once.

    Returns the confirmation's id, or None when the token does not fit.
    """
    stmt = (
        update(PendingConfirmation)
        .where(
            *_open(call_id, token, now),
            PendingConfirmation.tool_name == tool_name,
            PendingConfirmation.args_hash == args_hash(args),
            PendingConfirmation.confirmed_at.is_not(None),
        )
        .values(consumed_at=now)
        .returning(PendingConfirmation.id)
        .execution_options(synchronize_session=False)
    )
    return (await session.execute(stmt)).scalar_one_or_none()
