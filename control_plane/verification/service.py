"""The only way a phone becomes "self" (§11.1 P1, finding 1).

``scheduler.dialer.fire_verification`` places the call, with the rows and the plan
made here: a ``brief_attempts`` row with ``kind='verification'`` and a call with
``redacted=true``. Nothing here dials. The database gets :func:`hash_code` of the
code, and the code itself only inside the sealed script of the call's plan.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Literal

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Agent, BriefAttempt, Call, UserPhone, UserProfile
from control_plane.db.session import session_scope
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.jobs.queue import enqueue
from control_plane.services.telephony import new_call_id
from control_plane.tenancy import require_tenant_scope, system_scope, with_scope
from control_plane.tenancy.queries import get_scoped
from control_plane.verification import script
from core.briefs.contract import AttemptKind, AttemptState
from core.briefs.plan import CallPlan
from core.briefs.script import seal
from core.config.enums import CallDirection, CallStatus, Principal
from core.config.schemas import AgentConfig
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: Wrong codes before a new call is needed, and how long one is valid.
MAX_ATTEMPTS = 5
CODE_TTL = timedelta(minutes=10)
CODE_DIGITS = 6
#: The script takes about 45 seconds; the gate allows no call less than a minute.
MAX_CALL_S = 90
#: Off: the dashboard offers no verification calls.
CALLS_READY = True
#: Payload ``{}``. Runs in the claimant's workspace when the cooling-off ends.
CLAIM_JOB = "phone.claim_due"

_hasher = PasswordHasher()


class NothingToDecide(Exception):
    """Nobody is claiming this number."""


# -- the call -------------------------------------------------------------------


def new_code() -> str:
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}}"


async def begin(session: AsyncSession, phone: UserPhone) -> tuple[Call, BriefAttempt]:
    """The rows of one call: nothing about what it will say. For the dialer."""
    workspace_id = require_tenant_scope().workspace_id
    call = Call(
        id=new_call_id(), workspace_id=workspace_id, direction=CallDirection.OUTBOUND, status=CallStatus.QUEUED,
        phone_number=phone.e164, redacted=True, call_metadata={"phone_id": phone.id},
    )
    session.add(call)
    attempt = BriefAttempt(
        id=str(uuid.uuid4()), workspace_id=workspace_id, kind=AttemptKind.VERIFICATION, attempt_no=1,
        call_id=call.id, state=AttemptState.CLAIMED, effective_purpose="verification",
    )
    await session.flush()
    session.add(attempt)
    await session.flush()
    call.attempt_id = attempt.id
    await session.flush()
    return call, attempt


async def plan_for(session: AsyncSession, phone: UserPhone, call: Call, code: str) -> CallPlan:
    """What the worker speaks. The code is in it, sealed."""
    spoken = script.write(code, await _language(session, phone.user_id))
    config = AgentConfig(
        name="Voxa", language={"input_language": spoken.language, "output_language": spoken.language},
        # Digits are written down by hand.
        voice={"speed": 0.9}, record_call=False, max_call_duration_s=MAX_CALL_S,
    )
    return CallPlan(
        call_id=call.id, workspace_id=call.workspace_id, attempt_id=call.attempt_id, purpose="verification",
        # Whoever answers has proved nothing yet.
        principal=Principal.UNKNOWN, timezone=get_settings().default_timezone, phone=phone.e164,
        mode="scripted_tts", agent_config=config.model_dump(mode="json"), max_duration_s=MAX_CALL_S,
        script_ciphertext=seal(spoken, get_settings().service_token or ""),
    )


async def _language(session: AsyncSession, user_id: str) -> str:
    """The user's, else what their assistant speaks."""
    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == user_id))
    ).scalar_one_or_none()
    if profile is not None and profile.language:
        return profile.language
    agent = await get_scoped(session, Agent, profile.personal_agent_id) if profile and profile.personal_agent_id else None
    return (((agent.config if agent else None) or {}).get("language") or {}).get("output_language") or "hi-IN"


def hash_code(code: str) -> str:
    """Slow on purpose: call it before taking a lock, and in a thread."""
    return _hasher.hash(code)


async def expect_code(session: AsyncSession, phone: UserPhone, code_hash: str, *, now: datetime) -> None:
    """The code that is about to be spoken. An earlier one ends here. For the dialer."""
    phone.code_hash = code_hash
    phone.code_expires_at = now + CODE_TTL
    phone.code_attempts = 0
    await session.flush()


async def forget_code(session: AsyncSession, call: Call) -> None:
    """Whoever answered ``call`` wants no more of them: its code verifies nothing."""
    phone_id = (call.call_metadata or {}).get("phone_id")
    phone = await get_scoped(session, UserPhone, phone_id, for_update=True) if phone_id else None
    if phone is not None:
        phone.code_hash = phone.code_expires_at = None


def _matches(code_hash: str, code: str) -> bool:
    try:
        return _hasher.verify(code_hash, code)
    except (Argon2Error, InvalidHashError):
        return False


async def confirm(
    session: AsyncSession, phone: UserPhone, code: str, *, now: datetime
) -> Literal["verified", "claiming", "wrong", "expired"]:
    """``phone`` is locked by the caller, who commits whatever the answer is: a wrong
    code counts. ``claiming``: the number is verified in another workspace, whose
    owner has ``CLAIM_COOLING_OFF_H`` to block it and is told at once."""
    if (
        not phone.code_hash
        or phone.code_expires_at is None
        or phone.code_expires_at <= now
        or phone.code_attempts >= MAX_ATTEMPTS
    ):
        return "expired"
    phone.code_attempts += 1
    if not await asyncio.to_thread(_matches, phone.code_hash, code):
        await session.flush()
        return "wrong"
    phone.code_hash = phone.code_expires_at = None
    await _lock_number(session, phone.e164)
    owner = await holder(session, phone.e164)
    if owner is None or owner.id == phone.id:
        await _verified(session, phone, now=now)
        return "verified"

    until = now + timedelta(hours=get_settings().claim_cooling_off_h)
    phone.pending_claim_until = until
    await session.flush()
    await enqueue(session, CLAIM_JOB, {}, key=f"{CLAIM_JOB}:{phone.id}:{until.isoformat()}", run_at=until)
    with with_scope(owner.workspace_id, user_id=owner.user_id):
        await outbox.emit(
            session, EventType.PHONE_CLAIM_REQUESTED, subject_type="phone", subject_id=owner.id,
            payload={"phone_id": owner.id, "label": owner.label, "until": until.isoformat()},
        )
    return "claiming"


# -- takeover -------------------------------------------------------------------


async def _lock_number(session: AsyncSession, e164: str) -> None:
    """One decision about a number at a time, over all workspaces."""
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"self:{e164}", 0))))


async def holder(session: AsyncSession, e164: str) -> UserPhone | None:
    """The verified row of this number, in whichever workspace."""
    await session.flush()
    with system_scope("verification.holder"):
        found = await session.execute(
            select(UserPhone).where(UserPhone.e164 == e164, UserPhone.verified_at.is_not(None))
        )
        return found.scalar_one_or_none()


async def claimant(session: AsyncSession, phone: UserPhone) -> UserPhone | None:
    """Who is waiting for this verified number. The first to prove it goes first."""
    if phone.verified_at is None:
        return None
    await session.flush()
    with system_scope("verification.claimant"):
        found = await session.execute(
            select(UserPhone)
            .where(
                UserPhone.e164 == phone.e164, UserPhone.id != phone.id, UserPhone.verified_at.is_(None),
                UserPhone.pending_claim_until.is_not(None),
            )
            .order_by(UserPhone.pending_claim_until, UserPhone.id)
            .limit(1)
        )
        return found.scalar_one_or_none()


async def _verified(session: AsyncSession, phone: UserPhone, *, now: datetime) -> None:
    """In the scope of ``phone``'s workspace."""
    phone.verified_at, phone.pending_claim_until = now, None
    others = await session.execute(
        select(UserPhone.id).where(
            UserPhone.user_id == phone.user_id, UserPhone.is_primary, UserPhone.id != phone.id
        )
    )
    phone.is_primary = others.first() is None
    await session.flush()
    await outbox.emit(
        session, EventType.PHONE_VERIFIED, subject_type="phone", subject_id=phone.id,
        payload={"phone_id": phone.id, "label": phone.label},
    )


async def promote(session: AsyncSession, user_id: str) -> None:
    """Make another verified phone the primary one if there is none."""
    await session.flush()
    phones = (
        await session.execute(
            select(UserPhone)
            .where(UserPhone.user_id == user_id, UserPhone.verified_at.is_not(None))
            .order_by(UserPhone.is_primary.desc(), UserPhone.verified_at)
        )
    ).scalars().all()
    if phones and not phones[0].is_primary:
        phones[0].is_primary = True
        await session.flush()


async def _hand_over(session: AsyncSession, owner: UserPhone | None, claim: UserPhone, *, now: datetime) -> None:
    if owner is not None:
        with with_scope(owner.workspace_id, user_id=owner.user_id):
            owner.verified_at, owner.is_primary = None, False
            await promote(session, owner.user_id)
    with with_scope(claim.workspace_id, user_id=claim.user_id):
        await _verified(session, claim, now=now)


async def release(session: AsyncSession, phone: UserPhone, *, now: datetime) -> None:
    """Give a contested number to the account that claims it, now."""
    await _lock_number(session, phone.e164)
    claim = await claimant(session, phone)
    if claim is None:
        raise NothingToDecide
    await _hand_over(session, phone, claim, now=now)


async def block(session: AsyncSession, phone: UserPhone) -> None:
    """Keep a contested number and end every claim on it."""
    await _lock_number(session, phone.e164)
    blocked = 0
    while (claim := await claimant(session, phone)) is not None:
        with with_scope(claim.workspace_id, user_id=claim.user_id):
            claim.pending_claim_until = None
            await session.flush()
        blocked += 1
        logger.warning("workspace %s: its claim on a phone was blocked by the owner", claim.workspace_id)
    if not blocked:
        raise NothingToDecide


async def complete_claims(*, now: datetime) -> int:
    """Hand over the numbers whose cooling-off ended. Idempotent, and crosses
    workspaces, so it finds them in a ``system_scope``."""
    with system_scope("verification.claims_due"):
        async with session_scope() as session:
            due = (
                await session.execute(
                    select(UserPhone.id, UserPhone.e164)
                    .where(UserPhone.verified_at.is_(None), UserPhone.pending_claim_until <= now)
                    .order_by(UserPhone.pending_claim_until, UserPhone.id)
                    .limit(100)
                )
            ).all()
    done = 0
    for phone_id, e164 in due:
        with system_scope("verification.claim"):
            async with session_scope() as session:
                await _lock_number(session, e164)
                claim = (
                    await session.execute(select(UserPhone).where(UserPhone.id == phone_id).with_for_update())
                ).scalar_one_or_none()
                if claim is None or claim.verified_at or not claim.pending_claim_until or (
                    claim.pending_claim_until > now
                ):
                    continue
                owner = await holder(session, e164)
                if owner is not None and owner.verified_at > claim.pending_claim_until - timedelta(
                    hours=get_settings().claim_cooling_off_h
                ):
                    # Somebody else got it since. Their 72 hours have not been offered to them.
                    claim.pending_claim_until = None
                    continue
                await _hand_over(session, owner, claim, now=now)
                done += 1
    return done
