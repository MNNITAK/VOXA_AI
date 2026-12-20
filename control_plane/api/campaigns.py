"""Campaign management: contact lists, pacing, retries."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.schemas import CampaignCreate, CampaignOut
from control_plane.db.models import Agent, Call, Campaign, CampaignContact
from control_plane.db.session import get_session
from control_plane.services import calls as call_service
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.queries import NotFound, require_scoped
from core.config.enums import CallStatus, CampaignKind, CampaignStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


@router.get("", response_model=list[CampaignOut])
async def list_campaigns(session: AsyncSession = Depends(get_session)) -> list[Campaign]:
    rows = await session.execute(
        # Lists of intent calls have a page of their own (``/intent-batches``).
        select(Campaign).where(Campaign.kind == CampaignKind.CAMPAIGN).order_by(Campaign.created_at.desc())
    )
    return list(rows.scalars().all())


@router.post("", response_model=CampaignOut, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    payload: CampaignCreate, session: AsyncSession = Depends(get_session)
) -> Campaign:
    agent = await require_scoped(session, Agent, payload.agent_id)

    campaign = Campaign(
        workspace_id=agent.workspace_id,
        name=payload.name,
        agent_id=payload.agent_id,
        concurrency=payload.concurrency,
        max_attempts=payload.max_attempts,
        retry_delay_minutes=payload.retry_delay_minutes,
        calling_window=payload.calling_window,
        scheduled_at=payload.scheduled_at,
        overrides=payload.overrides,
        status=CampaignStatus.SCHEDULED if payload.scheduled_at else CampaignStatus.DRAFT,
    )
    session.add(campaign)
    await session.flush()

    added, rejected = _add_contacts(session, campaign, payload.contacts)
    campaign.total_contacts = added
    await session.flush()

    if rejected:
        logger.info("campaign %s: rejected %d invalid contacts", campaign.id, len(rejected))
    return campaign


def _add_contacts(
    session: AsyncSession, campaign: Campaign, contacts: list[dict[str, Any]]
) -> tuple[int, list[dict[str, Any]]]:
    """Validate and attach contacts. Bad numbers are reported, not fatal."""
    added = 0
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()

    for entry in contacts:
        raw = entry.get("phone_number") or entry.get("phone") or ""
        try:
            number = normalise_number(raw)
        except TelephonyError as exc:
            rejected.append({"phone_number": raw, "reason": str(exc)})
            continue

        # Dialling the same person twice in one campaign is a support ticket.
        if number in seen:
            rejected.append({"phone_number": number, "reason": "duplicate in upload"})
            continue
        seen.add(number)

        session.add(
            CampaignContact(
                workspace_id=campaign.workspace_id,
                campaign_id=campaign.id,
                phone_number=number,
                name=entry.get("name"),
                variables=entry.get("variables") or {},
            )
        )
        added += 1

    return added, rejected


@router.get("/{campaign_id}")
async def get_campaign(
    campaign_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    campaign = await require_scoped(session, Campaign, campaign_id)

    status_rows = await session.execute(
        select(CampaignContact.status, func.count(CampaignContact.id))
        .where(CampaignContact.campaign_id == campaign_id)
        .group_by(CampaignContact.status)
    )
    totals = await session.execute(
        select(
            func.count(Call.id),
            func.coalesce(func.sum(Call.cost_total), 0.0),
            func.coalesce(func.avg(Call.duration_s), 0.0),
        ).where(Call.campaign_id == campaign_id)
    )
    calls, cost, avg_duration = totals.one()

    return {
        **CampaignOut.model_validate(campaign).model_dump(mode="json"),
        "contacts_by_status": {row[0]: int(row[1]) for row in status_rows},
        "calls_placed": int(calls),
        "cost_total": round(float(cost), 4),
        "avg_duration_s": round(float(avg_duration), 1),
    }


@router.get("/{campaign_id}/contacts")
async def list_contacts(
    campaign_id: str,
    contact_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=1_000),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    await require_scoped(session, Campaign, campaign_id)
    query = select(CampaignContact).where(CampaignContact.campaign_id == campaign_id)
    if contact_status:
        query = query.where(CampaignContact.status == contact_status)

    rows = (
        await session.execute(query.order_by(CampaignContact.created_at).limit(limit).offset(offset))
    ).scalars().all()

    return {
        "items": [
            {
                "id": c.id,
                "phone_number": c.phone_number,
                "name": c.name,
                "variables": c.variables,
                "status": c.status,
                "attempts": c.attempts,
                "last_call_id": c.last_call_id,
                "next_attempt_at": c.next_attempt_at.isoformat() if c.next_attempt_at else None,
            }
            for c in rows
        ],
        "limit": limit,
        "offset": offset,
    }


async def _dial_list(session: AsyncSession, campaign_id: str) -> Campaign:
    """A campaign to act on. A list of intent calls has its own routes: deleted here,
    its calls would still go out."""
    campaign = await require_scoped(session, Campaign, campaign_id)
    if campaign.kind != CampaignKind.CAMPAIGN:
        raise HTTPException(status.HTTP_409_CONFLICT, "this list is managed on the Scheduled calls page")
    return campaign


@router.post("/{campaign_id}/start")
async def start_campaign(
    campaign_id: str,
    batch_size: int = Query(default=0, ge=0, le=500),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Dial the next tranche of contacts.

    Dials at most ``concurrency`` contacts per invocation by default, so a
    10,000-row campaign does not try to open 10,000 SIP legs at once. The
    scheduler (or the operator) calls this repeatedly to drain the list.
    """
    campaign = await _dial_list(session, campaign_id)
    if campaign.status == CampaignStatus.COMPLETED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "campaign is already complete")
    if campaign.status == CampaignStatus.PAUSED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "campaign is paused; resume it first")

    now = datetime.now(timezone.utc)
    limit = batch_size or campaign.concurrency

    pending = (
        await session.execute(
            select(CampaignContact)
            .where(
                CampaignContact.campaign_id == campaign_id,
                CampaignContact.status == CallStatus.QUEUED,
                (CampaignContact.next_attempt_at.is_(None))
                | (CampaignContact.next_attempt_at <= now),
            )
            .order_by(CampaignContact.created_at, CampaignContact.id)
            .limit(limit)
            # A second click waits for nothing and finds these taken.
            .with_for_update(skip_locked=True)
        )
    ).scalars().all()

    if not pending:
        remaining = (
            await session.execute(
                select(func.count(CampaignContact.id)).where(
                    CampaignContact.campaign_id == campaign_id,
                    # A call in progress may still come back for a retry.
                    CampaignContact.status.in_((CallStatus.QUEUED, CallStatus.DIALING)),
                )
            )
        ).scalar_one()
        if not remaining:
            campaign.status = CampaignStatus.COMPLETED
            return {"status": "completed", "dispatched": 0}
        return {"status": "waiting", "dispatched": 0, "queued_for_retry": int(remaining)}

    campaign.status = CampaignStatus.RUNNING
    results: list[dict[str, Any]] = []

    for contact in pending:
        try:
            call = await call_service.launch(
                session,
                agent_id=campaign.agent_id,
                phone_number=contact.phone_number,
                variables={**contact.variables, "name": contact.name or ""},
                overrides=campaign.overrides,
                campaign_id=campaign.id,
                attempt=contact.attempts + 1,
                priority=call_service.PRIORITY_BULK,
            )
            # Not `queued`, which means "waiting to be picked by this query".
            contact.status = CallStatus.DIALING
            contact.last_call_id = call.id
            results.append({"phone_number": contact.phone_number, "call_id": call.id})
        except (NotFound, ValueError, TelephonyError) as exc:
            contact.status = CallStatus.FAILED
            results.append({"phone_number": contact.phone_number, "error": str(exc)})

    return {"status": campaign.status, "dispatched": len(results), "results": results}


@router.post("/{campaign_id}/pause")
async def pause_campaign(
    campaign_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    campaign = await _dial_list(session, campaign_id)
    campaign.status = CampaignStatus.PAUSED
    return {"status": campaign.status}


@router.post("/{campaign_id}/resume")
async def resume_campaign(
    campaign_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    campaign = await _dial_list(session, campaign_id)
    campaign.status = CampaignStatus.RUNNING
    return {"status": campaign.status}


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_campaign(
    campaign_id: str, session: AsyncSession = Depends(get_session)
) -> None:
    campaign = await _dial_list(session, campaign_id)
    await session.delete(campaign)
