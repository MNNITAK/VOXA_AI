"""Routes anyone may call without signing in.

Keep this list short: everything here is on the internet with no credential in
front of it (ARCHITECTURE §9.2).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from control_plane.api import meta

router = APIRouter(prefix="/public", tags=["public"])


@router.get("/meta/languages")
async def languages() -> list[dict[str, Any]]:
    """Supported languages, for the landing page."""
    return await meta.supported_languages()
