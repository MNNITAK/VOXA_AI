"""What a call says about a lead: whose calls count, and what was heard (§11.2 B3)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.gate import closed_to_everybody
from control_plane.db.models import Call, CallBrief, DncEntry, Contact, UserPhone, UserProfile
from control_plane.leads.schemas import LeadSignals
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import PERSONAL_KINDS
from core.config.enums import CallOutcome, ContactStage, Principal, Sentiment

#: Where ``call.analyze`` leaves the signals, in ``calls.call_metadata``.
SIGNALS_KEY = "lead_signals"

_SENTIMENT = {Sentiment.POSITIVE: 1.0, Sentiment.NEUTRAL: 0.5, Sentiment.MIXED: 0.4, Sentiment.NEGATIVE: 0.0}


async def is_demo(session: AsyncSession, call: Call) -> bool:
    """The owner plays the customer."""
    brief = await get_scoped(session, CallBrief, call.brief_id) if call.brief_id else None
    return bool(brief and brief.self_demo)


async def excluded(session: AsyncSession, call: Call) -> str | None:
    """Why this call is not with a possible customer, or None if it may be."""
    if call.redacted:
        return "a verification call"
    if await is_demo(session, call):
        return None
    if call.principal == Principal.USER:
        return "with the owner"
    brief = await get_scoped(session, CallBrief, call.brief_id) if call.brief_id else None
    if brief is not None and brief.kind in PERSONAL_KINDS:
        return "a reminder or wake-up"
    if call.agent_id:
        personal = select(UserProfile.user_id).where(UserProfile.personal_agent_id == call.agent_id).limit(1)
        if (await session.execute(personal)).first():
            return "the personal assistant's"
    if call.phone_number:
        own = select(UserPhone.id).where(
            UserPhone.e164 == call.phone_number, UserPhone.verified_at.is_not(None)
        )
        if (await session.execute(own.limit(1))).first():
            return "the owner's own phone"
    return None


def heard(call: Call) -> LeadSignals:
    """The signals of an analysed call. Less is known of one analysed without them."""
    stored = (call.call_metadata or {}).get(SIGNALS_KEY)
    if stored is None:
        return LeadSignals(
            sentiment=_SENTIMENT.get(call.sentiment),  # type: ignore[call-overload]
            not_interested=call.outcome == CallOutcome.NOT_INTERESTED,
        )
    return LeadSignals.model_validate(stored)


def merge(known: LeadSignals, new: LeadSignals) -> LeadSignals:
    """What a later conversation changes. What it did not touch stays as it was,
    but doubts and refusals are only those of the latest conversation."""
    return known.model_copy(
        update={k: v for k, v in new.model_dump().items() if v is not None}
    )


async def opted_out(session: AsyncSession, contact: Contact) -> bool:
    """On any list the gate looks at."""
    if contact.do_not_call or contact.stage == ContactStage.DO_NOT_CALL:
        return True
    if await closed_to_everybody(session, contact.phone_number):
        return True
    found = select(DncEntry.id).where(DncEntry.phone == contact.phone_number).limit(1)
    return (await session.execute(found)).first() is not None
