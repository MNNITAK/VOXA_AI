"""Dedupe of incoming provider webhooks (ARCHITECTURE §8, finding 23).

Providers repeat a delivery until they get a 2xx, and sometimes after. Call
:func:`first_time` in the transaction that applies the delivery, after checking
its signature: a repeat finds the receipt, and a failure rolls it back with
everything else, so the provider's next try counts as the first again.
"""

from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import WebhookReceipt
from control_plane.tenancy.scope import system_scope


async def first_time(session: AsyncSession, provider: str, event_id: str, *, now: datetime) -> bool:
    """Whether this delivery has not been handled before. Records it.

    ``event_id`` must be unique per ``provider``: prefix it with the account if
    the provider numbers events per account. A parallel delivery of the same
    event waits here until the first one commits or rolls back.
    """
    if len(event_id) > 128:  # cut, two could look the same
        event_id = f"sha256:{hashlib.sha256(event_id.encode()).hexdigest()}"
    stmt = (
        insert(WebhookReceipt)
        .values(provider=provider, event_id=event_id, received_at=now)
        .on_conflict_do_nothing()
        .returning(WebhookReceipt.event_id)
    )
    # The table belongs to the platform. Nothing pending of a tenant's may be
    # written under this scope.
    await session.flush()
    with system_scope("events.receipt"):
        return (await session.execute(stmt)).scalar_one_or_none() is not None
