"""Credential vault endpoints.

There is deliberately **no endpoint that returns a stored secret**. The
dashboard shows a masked hint and can re-verify a key against its provider, but
plaintext only ever travels inbound. Losing a key means rotating it at the
provider, which is the right operational answer anyway.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.schemas import CredentialIn, CredentialOut
from control_plane.db.session import get_session
from control_plane.services import credentials as service
from core.providers import registry

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/credentials", tags=["credentials"])


@router.get("", response_model=list[CredentialOut])
async def list_credentials(session: AsyncSession = Depends(get_session)) -> list[dict]:
    """Every known provider and whether it has a working credential."""
    return await service.status(session)


@router.put("", response_model=CredentialOut, status_code=status.HTTP_200_OK)
async def upsert_credential(
    payload: CredentialIn, session: AsyncSession = Depends(get_session)
) -> dict:
    provider = payload.provider.strip().lower()

    known = any(info.id == provider for info in registry.catalogue())
    if not known:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"'{provider}' is not a registered provider. "
            f"Known: {', '.join(sorted({i.id for i in registry.catalogue()}))}",
        )

    await service.upsert(
        session,
        provider,
        payload.secret.strip(),
        label=payload.label,
        settings=payload.settings,
    )
    await session.flush()

    entries = await service.status(session)
    return next(e for e in entries if e["provider"] == provider)


@router.post("/{provider}/verify")
async def verify_credential(
    provider: str, session: AsyncSession = Depends(get_session)
) -> dict[str, object]:
    """Make a real authenticated request to confirm the key works.

    Worth doing at setup time: a typo'd key otherwise surfaces mid-call, where
    it costs a live conversation.
    """
    ok, error = await service.verify(session, provider)
    return {"provider": provider.lower(), "ok": ok, "error": error}


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_credential(
    provider: str, session: AsyncSession = Depends(get_session)
) -> None:
    if not await service.delete(session, provider):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"no credential stored for '{provider}'"
        )
