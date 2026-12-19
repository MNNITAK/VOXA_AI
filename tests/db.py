"""Database access for tests that set up or inspect rows directly."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.session import session_scope
from control_plane.tenancy import system_scope


@asynccontextmanager
async def system_session() -> AsyncIterator[AsyncSession]:
    """``session_scope`` in a system scope: unfiltered, and only inside the block."""
    with system_scope("test"):
        async with session_scope() as session:
            yield session
