"""The scheduler process: ``python -m control_plane.scheduler`` (ARCHITECTURE §5.1)."""

from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path

from control_plane.db.session import dispose_db, init_db
from control_plane.scheduler.loop import run_background
from control_plane.services.telephony import telephony
from core.config.settings import get_settings
from core.utils.logging import configure_logging

logger = logging.getLogger(__name__)

#: Touched every minute; docker-compose.yml checks its age.
ALIVE_FILE = Path("/tmp/voxa-scheduler-alive")
#: A phone rings for at most 30 s. Less than ``stop_grace_period``.
SHUTDOWN_S = 40.0


async def serve() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)
    if problems := settings.access_problems():
        raise SystemExit("refusing to start:\n  - " + "\n  - ".join(problems))
    await init_db()
    # Registers the provider adapters that the analysis uses.
    import core.providers  # noqa: F401

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    logger.info("scheduler running")
    try:
        await run_background(stop, alive_file=ALIVE_FILE, shutdown_s=SHUTDOWN_S)
    finally:
        await telephony.aclose()
        await dispose_db()
    logger.info("scheduler stopped")


if __name__ == "__main__":
    asyncio.run(serve())
