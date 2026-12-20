"""FastAPI application entry point.

Run with::

    uvicorn control_plane.main:app --reload
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from control_plane.api.registry import mount_routers
from control_plane.auth import get_auth_provider
from control_plane.db.session import dispose_db, init_db
from control_plane.scheduler.dialer import finish_dials
from control_plane.scheduler.loop import run_background
from control_plane.services import live_events
from control_plane.services.telephony import telephony
from control_plane.services.users import SignupRefused
from control_plane.tenancy.guard import CrossTenantReference
from control_plane.tenancy.middleware import ScopeMiddleware
from control_plane.tenancy.queries import NotFound
from core.config.settings import get_settings
from core.utils.logging import configure_logging

logger = logging.getLogger(__name__)


class InsecureConfiguration(RuntimeError):
    """The environment is not local and its access settings are incomplete."""


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)

    # Before anything else: a deployed API without working auth must not serve
    # a single request.
    if problems := settings.access_problems():
        raise InsecureConfiguration(
            "refusing to start in environment "
            f"{settings.environment!r}:\n  - " + "\n  - ".join(problems)
        )
    if settings.open_access:
        logger.warning(
            "AUTH_PROVIDER=none: every request is served as the operator. "
            "Local development only - do not expose this port."
        )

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

    stop = asyncio.Event()
    background: asyncio.Task[None] | None = None
    if settings.background_loops:
        # Off where the scheduler process runs them. Started outside any request,
        # so it carries no tenant scope.
        background = asyncio.create_task(run_background(stop), name="background")

    # In the process that holds the dashboards' sockets, wherever events are written.
    live = asyncio.create_task(live_events.listen(stop), name="live-events")

    logger.info("control plane ready on %s:%s", settings.api_host, settings.api_port)
    yield

    stop.set()
    await asyncio.gather(live, return_exceptions=True)
    if background is not None:
        await asyncio.gather(background, return_exceptions=True)
    await finish_dials()  # what fire_now() started for a request
    await telephony.aclose()
    if provider := get_auth_provider():
        await provider.close()
    await dispose_db()
    logger.info("control plane shut down")


_settings = get_settings()

app = FastAPI(
    title="Voice OS — Control Plane",
    description=(
        "Self-hosted voice AI platform: agent configuration, provider failover, "
        "call orchestration and live monitoring."
    ),
    version="1.0.0",
    lifespan=lifespan,
    # The schema lists every route, /internal included. Local development only.
    docs_url="/docs" if _settings.is_local else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _settings.is_local else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Outside every router: each request starts with no tenant and leaves none behind.
app.add_middleware(ScopeMiddleware)

mount_routers(app)


@app.exception_handler(RequestValidationError)
async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's own answer without ``input``: that may be a PIN, a code or a key."""
    errors = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
    return JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)


@app.exception_handler(NotFound)
async def not_found(_: Request, exc: NotFound) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=404)


@app.exception_handler(CrossTenantReference)
async def foreign_reference(_: Request, exc: CrossTenantReference) -> JSONResponse:
    """The guard stopped a link to another workspace's row. The route should
    have looked the id up with ``require_scoped``, so it is logged as a bug."""
    logger.error("unchecked reference refused: %s", exc)
    return JSONResponse({"detail": "not found"}, status_code=404)


@app.exception_handler(SignupRefused)
async def signup_refused(_: Request, exc: SignupRefused) -> JSONResponse:
    headers = {"Retry-After": "3600"} if exc.status == 429 else None
    return JSONResponse({"detail": str(exc), "code": exc.code}, exc.status, headers)


@app.exception_handler(IntegrityError)
async def conflict(_: Request, exc: IntegrityError) -> JSONResponse:
    """A duplicate, or a row something else still needs, that no route expected.

    The database's message names the value and its row, possibly another
    workspace's: neither it nor the parameters are answered or logged.
    """
    state = getattr(exc.orig, "sqlstate", None)
    cause = getattr(exc.orig, "__cause__", None)
    name = getattr(cause, "constraint_name", None)
    logger.error("constraint %s violated (%s)", name, state)
    if state in ("23505", "23503"):  # unique, foreign key
        return JSONResponse({"detail": "That conflicts with existing data."}, status_code=409)
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


@app.get("/health", tags=["meta"])
async def health() -> JSONResponse:
    """Liveness probe. Deliberately does no I/O so it stays fast under load."""
    return JSONResponse({"status": "ok", "service": "voice-os-control-plane"})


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
