"""Voxa Personal: what the signed-in user does with their own assistant.

So far only "call me now". The rest of ``/personal`` is still to come (P1).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.briefs import BriefDetail
from control_plane.api.deps import Scope
from control_plane.briefs import service
from control_plane.db.models import CallBrief
from control_plane.db.session import get_session
from control_plane.scheduler.dialer import fire_now

router = APIRouter(prefix="/personal", tags=["personal"])


class CallMeIn(BaseModel):
    """No number: the assistant only rings a phone that the user has verified."""

    model_config = ConfigDict(extra="forbid")

    #: One of the user's verified phones. Their primary one unless given.
    phone_id: str | None = Field(default=None, max_length=36)


@router.post("/call-me", response_model=BriefDetail, status_code=status.HTTP_201_CREATED)
async def call_me(
    scope: Scope, response: Response, payload: CallMeIn | None = None,
    session: AsyncSession = Depends(get_session),
) -> CallBrief:
    """The user's assistant calls them now. 200 with the same brief while such a call is
    under way. The compliance gate decides, like for any call; the brief says how it went."""
    try:
        brief, created = await service.call_me(
            session, user_id=scope.user_id, phone_id=payload.phone_id if payload else None
        )
    except service.NotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (service.Conflict, service.Invalid) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.commit()
    await fire_now(brief.id)
    await session.refresh(brief)
    return brief
