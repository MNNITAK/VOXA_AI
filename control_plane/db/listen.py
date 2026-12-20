"""Wake up on a Postgres ``NOTIFY`` instead of waiting for the next poll."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from control_plane.db import session as db

logger = logging.getLogger(__name__)

RETRY_S = 5.0
PING_S = 30.0


async def listen(channel: str, wake: asyncio.Event) -> None:
    """Set ``wake`` for every message, until cancelled. Holds one connection.

    Only a shortcut: messages are lost while the database is away, so whoever
    waits must poll as well.
    """
    while True:
        try:
            async with db.engine.connect() as connection:
                driver = (await connection.get_raw_connection()).driver_connection
                await driver.add_listener(channel, lambda *_: wake.set())
                try:
                    while True:
                        await asyncio.sleep(PING_S)
                        await driver.execute("SELECT 1")  # raises once the connection is dead
                finally:
                    with contextlib.suppress(Exception):  # it must not replace a cancel
                        await driver.reset()  # a pooled connection must not go on listening
        except Exception as exc:  # noqa: BLE001 - the database may be away for a while
            logger.warning("not listening on %s, trying again: %s", channel, type(exc).__name__)
        await asyncio.sleep(RETRY_S)


__all__ = ["listen"]
