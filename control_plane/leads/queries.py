"""Reading leads: the list, one lead and what happened to it (§11.2 B3)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, CallBrief, Contact, Event, Lead, LeadScoreHistory
from control_plane.events.types import EventType
from control_plane.leads import calls, followup, service
from control_plane.leads.schemas import LeadDetail, LeadOut, TimelineItem
from control_plane.tenancy.queries import require_scoped
from core.config.enums import Principal

_TIMELINE = 100
_ORDER = {
    "score": (Lead.score.desc().nulls_last(), Lead.last_interaction_at.desc().nulls_last()),
    "recent": (Lead.last_interaction_at.desc().nulls_last(), Lead.created_at.desc()),
    "next_followup": (Lead.next_followup_at.asc().nulls_last(), Lead.score.desc().nulls_last()),
}


def _shown(lead: Lead, contact: Contact, breakdown: dict[str, Any]) -> dict[str, Any]:
    fields = LeadDetail.model_fields.keys() - {
        "name", "phone", "breakdown", "followup", "followup_enabled", "do_not_call"
    }
    return {
        **{name: getattr(lead, name) for name in fields},
        "name": contact.name,
        "phone": contact.phone_number,
        "breakdown": breakdown,
    }


async def page(
    session: AsyncSession, *, stage: str | None, temperature: str | None, tag: str | None,
    search: str | None, demo: bool, sort: str, limit: int, offset: int,
) -> tuple[list[LeadOut], int]:
    where = [Lead.is_demo.is_(demo)]
    if stage:
        where.append(Lead.stage == stage)
    if temperature:
        where.append(Lead.temperature == temperature)
    if tag:
        where.append(Lead.tags.contains([tag]))
    if search and search.strip():
        wanted = search.strip()
        for char in "\\%_":
            wanted = wanted.replace(char, f"\\{char}")
        like = f"%{wanted}%"
        where.append(or_(Contact.name.ilike(like, escape="\\"), Contact.phone_number.ilike(like, escape="\\")))

    total = (
        await session.execute(
            select(func.count(Lead.id)).join(Contact, Contact.id == Lead.contact_id).where(*where)
        )
    ).scalar_one()
    rows = (
        await session.execute(
            select(Lead, Contact)
            .join(Contact, Contact.id == Lead.contact_id)
            .where(*where)
            .order_by(*_ORDER[sort], Lead.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    why = await service.breakdowns(session, [lead.id for lead, _ in rows])
    return [LeadOut(**_shown(lead, contact, why.get(lead.id, {}))) for lead, contact in rows], total


async def detail(session: AsyncSession, lead: Lead) -> LeadDetail:
    contact = await require_scoped(session, Contact, lead.contact_id)
    why = await service.breakdowns(session, [lead.id])
    shown = _shown(lead, contact, why.get(lead.id, {}))
    return LeadDetail(
        **{
            **shown,
            "signals": service.signals_of(lead),
            "followup": await followup.latest_run(session, lead.id),
            "followup_enabled": (await service.get_policy(session)).followup.enabled,
            "do_not_call": await calls.opted_out(session, contact),
        }
    )


async def scores(session: AsyncSession, lead_id: str) -> list[LeadScoreHistory]:
    found = select(LeadScoreHistory).where(LeadScoreHistory.lead_id == lead_id)
    return list((await session.execute(found.order_by(LeadScoreHistory.id.desc()).limit(200))).scalars())


async def timeline(session: AsyncSession, lead: Lead) -> list[TimelineItem]:
    """Calls, scores, planned calls and the owner's changes, latest first.

    Titles are codes (an outcome, a stage, a score), for the reader's language.
    """
    items: list[TimelineItem] = []

    demo = select(CallBrief.id).where(CallBrief.self_demo.is_(True), CallBrief.contact_id == lead.contact_id)
    spoken = select(Call).where(Call.contact_id == lead.contact_id, Call.redacted.is_(False))
    if lead.is_demo:
        spoken = spoken.where(Call.brief_id.in_(demo))
    else:
        spoken = spoken.where(
            Call.principal != Principal.USER, or_(Call.brief_id.is_(None), Call.brief_id.not_in(demo))
        )
    for call in (await session.execute(spoken.order_by(Call.created_at.desc()).limit(_TIMELINE))).scalars():
        outcome = str(call.outcome or "unknown")
        items.append(
            TimelineItem(
                at=call.ended_at or call.started_at or call.created_at, kind="call", ref_id=call.id,
                title=outcome if outcome != "unknown" else str(call.status), detail=call.summary,
            )
        )

    for row in (await scores(session, lead.id))[:_TIMELINE]:
        items.append(
            TimelineItem(at=row.created_at, kind="score", ref_id=row.call_id, title=str(row.score), detail=row.why)
        )

    briefs = select(CallBrief).where(CallBrief.lead_id == lead.id).order_by(CallBrief.created_at.desc())
    for brief in (await session.execute(briefs.limit(_TIMELINE))).scalars():
        items.append(
            TimelineItem(
                at=brief.created_at, kind="brief", ref_id=brief.id, title=str(brief.status),
                detail=brief.failure_reason,
            )
        )

    changes = select(Event).where(
        Event.subject_type == "lead", Event.subject_id == lead.id, Event.type == EventType.LEAD_UPDATED
    )
    for event in (await session.execute(changes.order_by(Event.id.desc()).limit(_TIMELINE))).scalars():
        changed = event.payload.get("changes") or {}
        if "stage" in changed:
            items.append(
                TimelineItem(
                    at=event.occurred_at, kind="stage", ref_id=None, title=str(changed["stage"]),
                    detail=changed.get("lost_reason") or None,
                )
            )
        if others := sorted(changed.keys() - {"stage", "lost_reason"}):
            items.append(
                TimelineItem(at=event.occurred_at, kind="note", ref_id=None, title=others[0], detail=None)
            )
    return sorted(items, key=lambda item: item.at, reverse=True)[:_TIMELINE]
