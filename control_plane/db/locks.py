"""Advisory locks that order dials across processes (ARCHITECTURE §5.2).

The only module that takes them: a lock under another key would order nothing.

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


async def _lock(session: AsyncSession, name: str) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(_key(name))))


async def lock_lines(session: AsyncSession) -> None:
    """The global one alone, for a call that is let in without being dialled."""
    await _lock(session, "dial:global")


async def lock_workspace(session: AsyncSession, workspace_id: str) -> None:
    """Global, then the workspace: for whoever spends its budget."""
    await lock_lines(session)
    await _lock(session, f"dial:ws:{workspace_id}")


async def lock_phone(session: AsyncSession, phone: str) -> None:
    """The last one. Alone, for a change to what one number may be called for."""
    await _lock(session, f"dial:phone:{phone}")


async def lock_for_dial(session: AsyncSession, *, workspace_id: str, phone: str) -> None:
    """All three: global, then the workspace, then the phone number."""
    await lock_workspace(session, workspace_id)
    await lock_phone(session, phone)


__all__ = ["lock_for_dial", "lock_lines", "lock_phone", "lock_workspace"]
