"""The CRM.

Read-heavy: the timeline in :func:`get_contact` is the screen a business owner
actually looks at, so it assembles the person, their calls and the field labels
in one request rather than making the browser stitch three together.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.schemas import (
    ContactDetail,
    ContactOut,
    ContactUpdate,
    Paginated,
)
from control_plane.briefs.cancel import cancel_waiting
from control_plane.db.locks import lock_for_dial
from control_plane.db.models import Agent, Call, Contact, Lead
from control_plane.db.session import get_session
from control_plane.leads import followup
from control_plane.services import contacts as contact_service
from control_plane.services.telephony import telephony
from control_plane.tenancy.queries import require_scoped
from core.config.enums import ContactStage
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/contacts", tags=["contacts"])


@router.get("", response_model=Paginated)
async def list_contacts(
    search: str | None = Query(default=None, description="name, phone, email or company"),
    stage: str | None = None,
    needs_follow_up: bool = False,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> Paginated:
    query = select(Contact)
    count_query = select(func.count(Contact.id))

    filters = []
    if search:
        like = f"%{search.strip()}%"
        filters.append(
            or_(
                Contact.name.ilike(like),
                Contact.phone_number.ilike(like),
                Contact.email.ilike(like),
                Contact.company.ilike(like),
            )
        )
    if stage:
        filters.append(Contact.stage == stage)
    if needs_follow_up:
        filters.append(Contact.next_action != "")

    for condition in filters:
        query = query.where(condition)
        count_query = count_query.where(condition)

    total = (await session.execute(count_query)).scalar_one()
    rows = (
        await session.execute(
            # Most-recently-contacted first, but a contact who has never been
            # called still needs to appear - NULLs would sort unpredictably
            # across SQLite and Postgres otherwise.
            query.order_by(
                func.coalesce(Contact.last_contacted_at, Contact.first_seen_at).desc()
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    return Paginated(
        items=[ContactOut.model_validate(row).model_dump(mode="json") for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/pipeline")
async def pipeline(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Counts per stage, plus who needs chasing. The CRM's landing view."""
    rows = (
        await session.execute(select(Contact.stage, func.count(Contact.id)).group_by(Contact.stage))
    ).all()
    counts = {stage: 0 for stage in (s.value for s in ContactStage)}
    counts.update({stage: int(n) for stage, n in rows})

    pending = (
        await session.execute(
            select(func.count(Contact.id)).where(Contact.next_action != "")
        )
    ).scalar_one()

    return {
        "stages": counts,
        "total": sum(counts.values()),
        "awaiting_follow_up": int(pending),
    }


@router.get("/{contact_id}", response_model=ContactDetail)
async def get_contact(
    contact_id: str, session: AsyncSession = Depends(get_session)
) -> ContactDetail:
    contact = await require_scoped(session, Contact, contact_id)

    calls = (
        await session.execute(
            select(Call)
            .where(Call.contact_id == contact_id)
            .order_by(Call.created_at.desc())
            .limit(100)
        )
    ).scalars().all()

    detail = ContactDetail.model_validate(contact)
    detail.calls = [
        {
            "id": call.id,
            "direction": call.direction,
            "status": call.status,
            "outcome": call.outcome,
            "sentiment": call.sentiment,
            "summary": call.summary,
            "duration_s": call.duration_s,
            "started_at": call.started_at.isoformat() if call.started_at else None,
            "ended_at": call.ended_at.isoformat() if call.ended_at else None,
            "agent_id": call.agent_id,
            "extracted": call.extracted,
            "turns": call.turns,
        }
        for call in calls
    ]
    detail.field_schema = await _field_schema(session, {c.agent_id for c in calls if c.agent_id})
    return detail


async def _field_schema(
    session: AsyncSession, agent_ids: set[str]
) -> list[dict[str, Any]]:
    """Capture-field definitions from the agents that have called this person.

    Without this the UI can only show raw keys like ``reason_for_visit``. With
    it, the CRM renders the labels and types the agent declared - which is the
    whole point of the capture schema living on the agent.
    """
    if not agent_ids:
        return []

    rows = (
        await session.execute(select(Agent).where(Agent.id.in_(agent_ids)))
    ).scalars().all()

    seen: dict[str, dict[str, Any]] = {}
    for agent in rows:
        for field in (agent.config or {}).get("capture_fields") or []:
            name = field.get("name")
            if name and name not in seen:
                seen[name] = {
                    "name": name,
                    "label": field.get("label") or name.replace("_", " ").title(),
                    "type": field.get("type", "string"),
                    "options": field.get("options") or [],
                }
    return list(seen.values())


@router.patch("/{contact_id}", response_model=ContactOut)
async def update_contact(
    contact_id: str, payload: ContactUpdate, session: AsyncSession = Depends(get_session)
) -> Contact:
    contact = await require_scoped(session, Contact, contact_id)

    for field in ("name", "email", "company", "tags", "notes", "next_action"):
        value = getattr(payload, field)
        if value is not None:
            setattr(contact, field, value)

    if payload.next_action_at is not None:
        contact.next_action_at = payload.next_action_at

    was_blocked = contact.do_not_call
    if payload.do_not_call is not None:
        contact.set_do_not_call(payload.do_not_call)
    if payload.stage is not None:
        if payload.stage == ContactStage.DO_NOT_CALL and payload.do_not_call is False:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "the stage do_not_call and do_not_call=false contradict each other"
            )
        if not contact.move_to(payload.stage):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this contact is on do-not-call; allow calls to them before moving them"
            )

    if payload.fields is not None:
        # Merged, not replaced - a partial edit from the UI must not silently
        # drop fields captured by an agent the operator cannot see.
        contact_service.apply_captures(contact, payload.fields)

    if payload.do_not_call is not None or contact.do_not_call != was_blocked:
        await session.commit()
        await followup.consent_changed(contact.phone_number, now=system_clock.now())
    return contact


@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_contact(contact_id: str, session: AsyncSession = Depends(get_session)) -> None:
    """Nobody calls them any more either: every call that is planned or ringing is cancelled."""
    now = system_clock.now()
    contact = await require_scoped(session, Contact, contact_id)
    # The order of the dialer, then of the follow-up rules. With these held, no call to
    # this contact can be planned or claimed until they are gone.
    await lock_for_dial(session, workspace_id=contact.workspace_id, phone=contact.phone_number)
    await session.execute(
        select(Lead.id).where(Lead.contact_id == contact_id).order_by(Lead.id).with_for_update()
    )
    contact = await require_scoped(session, Contact, contact_id, for_update=True)
    rooms = await cancel_waiting(session, contact, now=now)
    await session.delete(contact)
    await session.commit()
    for room in rooms:
        await telephony.hangup(room)
