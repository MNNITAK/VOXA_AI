"""FastAPI application entry point.

Run with::

    uvicorn control_plane.main:app --reload
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from control_plane.api import (
    agents,
    analytics,
    calls,
    campaigns,
    contacts,
    credentials,
    meta,
    monitor,
    numbers,
    providers,
    vad,
)
from control_plane.api.deps import require_api_key
from control_plane.db.session import dispose_db, init_db
from control_plane.services.telephony import telephony
from core.config.settings import get_settings
from core.utils.logging import configure_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)

    await init_db()

    # Importing the providers package is what registers every adapter; do it
    # explicitly at startup so a broken adapter fails here rather than on the
    # first call.
    import core.providers  # noqa: F401

    from core.config.enums import Modality
    from core.providers import registry

    logger.info(
        "providers registered — STT:%d TTS:%d LLM:%d",
        len(registry.catalogue(Modality.STT)),
        len(registry.catalogue(Modality.TTS)),
        len(registry.catalogue(Modality.LLM)),
    )

    for problem in settings.validate_for_runtime():
        logger.warning("configuration: %s", problem)

    logger.info("control plane ready on %s:%s", settings.api_host, settings.api_port)
    yield

    await telephony.aclose()
    await dispose_db()
    logger.info("control plane shut down")


app = FastAPI(
    title="Voice OS — Control Plane",
    description=(
        "Self-hosted voice AI platform: agent configuration, provider failover, "
        "call orchestration and live monitoring."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

_settings = get_settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Every router is behind the API-key dependency, which is a no-op until
# API_KEY is configured. WebSocket routes authenticate via query parameter
# instead, since browsers cannot set headers on a WebSocket handshake.
_protected = [Depends(require_api_key)]

API_PREFIX = "/api/v1"

app.include_router(meta.router, prefix=API_PREFIX)
app.include_router(agents.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(credentials.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(calls.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(contacts.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(numbers.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(campaigns.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(providers.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(analytics.router, prefix=API_PREFIX, dependencies=_protected)
# Mounted under the same /calls prefix as the call router: a VAD trace is a
# property of a call, not a separate resource.
app.include_router(vad.router, prefix=API_PREFIX, dependencies=_protected)
app.include_router(monitor.router, prefix=API_PREFIX)


@app.get("/health", tags=["meta"])
async def health() -> JSONResponse:
    """Liveness probe. Deliberately does no I/O so it stays fast under load."""
    return JSONResponse({"status": "ok", "service": "voice-os-control-plane"})


@app.get("/", tags=["meta"])
async def root() -> dict[str, str]:
    return {
        "service": "Voice OS Control Plane",
        "version": "1.0.0",
        "docs": "/docs",
        "api": API_PREFIX,
    }


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "control_plane.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=not settings.is_production,
        log_config=None,  # our own logging is already configured
    )


if __name__ == "__main__":
    main()
