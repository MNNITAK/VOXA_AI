"""Advisory locks that order dials across processes (ARCHITECTURE §5.2).

Held until the transaction ends. Whoever holds the first one may count live
calls, spend and frequency and act on the result: nobody else is deciding a dial.
Always taken in this order, and **before** any row lock, so that two dialers, or
a dialer and a report, cannot wait for each other. Taking them again in the same
transaction is free, so the gate may ask for them too.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


def _key(name: str) -> int:
    return int.from_bytes(hashlib.blake2b(name.encode(), digest_size=8).digest(), signed=True)


async def lock_lines(session: AsyncSession) -> None:
    """The ``global`` one alone, for a call that is let in without being dialled."""
    await session.execute(select(func.pg_advisory_xact_lock(_key("dial:global"))))


async def lock_for_dial(session: AsyncSession, *, workspace_id: str, phone: str) -> None:
    """``global``, then the workspace, then the phone number."""
    await lock_lines(session)
    for name in (f"dial:ws:{workspace_id}", f"dial:phone:{phone}"):
        await session.execute(select(func.pg_advisory_xact_lock(_key(name))))


__all__ = ["lock_for_dial", "lock_lines"]
