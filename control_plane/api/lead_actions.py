"""The owner calls a lead (ARCHITECTURE §11.2 B4, §12)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.briefs import BriefOut
from control_plane.api.deps import Scope
from control_plane.briefs import service as briefs
from control_plane.db.models import CallBrief
from control_plane.db.session import get_session
from control_plane.leads import followup
from control_plane.scheduler.dialer import fire_now
from core.utils.clock import system_clock

router = APIRouter(prefix="/leads", tags=["leads"])
Session = Annotated[AsyncSession, Depends(get_session)]


class CallLead(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    #: What the call is for. Blank: to go on from the last conversation.
    note: str = Field(default="", max_length=2_000)


class ScheduleLead(CallLead):
    at: AwareDatetime


async def _plan(session: AsyncSession, lead_id: str, payload: CallLead, response: Response) -> tuple[CallBrief, bool]:
    now = system_clock.now()
    try:
        brief, created = await followup.call_lead(
            session, lead_id, at=getattr(payload, "at", None), note=payload.note, now=now
        )
    except (followup.Refused, briefs.Conflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except briefs.Invalid as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except ValueError as exc:  # a contact whose number was withheld
        raise HTTPException(status.HTTP_409_CONFLICT, "this lead has no number that can be called") from exc
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.commit()
    await followup.sweep(lead_id, now=now)
    return brief, created


@router.post("/{lead_id}/call-now", response_model=BriefOut, status_code=status.HTTP_201_CREATED)
async def call_now(
    lead_id: str, scope: Scope, response: Response, session: Session, payload: CallLead | None = None
) -> CallBrief:
    """Call this lead now, in place of a waiting recall. 200 with the same brief while such
    a call is under way. The compliance gate decides; the brief says how it went."""
    brief, created = await _plan(session, lead_id, payload or CallLead(), response)
    if created:
        await fire_now(brief.id)
        await session.refresh(brief)
    return brief


@router.post("/{lead_id}/schedule", response_model=BriefOut, status_code=status.HTTP_201_CREATED)
async def schedule_call(
    lead_id: str, payload: ScheduleLead, scope: Scope, response: Response, session: Session
) -> CallBrief:
    """Call this lead at a time the owner chose, in place of a waiting recall."""
    return (await _plan(session, lead_id, payload, response))[0]
