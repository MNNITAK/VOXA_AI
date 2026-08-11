"""Shared FastAPI dependencies."""

from __future__ import annotations

import logging
import secrets

from fastapi import Header, HTTPException, status

from core.config.settings import get_settings

logger = logging.getLogger(__name__)


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Authenticate dashboard → API requests.

    Enforced only when ``API_KEY`` is configured, so local development works
    with no setup. Startup validation warns loudly when a production
    environment leaves it unset - see :meth:`Settings.validate_for_runtime`.
    """
    expected = get_settings().api_key
    if not expected:
        return

    # Constant-time compare: a naive `!=` leaks key length and prefix through
    # timing, which is cheap to avoid.
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )
