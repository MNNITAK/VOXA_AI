"""The user's profile, phones, PIN, notes and tasks (ARCHITECTURE §11.1 P1, §12). P1's file."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi import status as http
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.briefs import BriefDetail
from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
from control_plane.briefs import service
from control_plane.compliance.gate import ReasonCode
from control_plane.db.models import Agent, CallBrief, UserPhone, UserProfile, Workspace
from control_plane.db.session import get_session
from control_plane.personal import daily, notes, tasks
from control_plane.personal.overnight import model as overnight_model
from control_plane.personal.overnight import service as overnight
from control_plane.personal.overnight.schemas import Allow, ListCreate, ListOut, ListStart
from control_plane.personal.schemas import (
    InboundIn,
    InboundOut,
    NoteCreate,
    NoteList,
    NoteOut,
    NoteUpdate,
    PhoneConfirm,
    PhoneCreate,
    PhoneOut,
    PhoneUpdate,
    PinSet,
    ProfileOut,
    ProfileUpdate,
    TaskCreate,
    TaskList,
    TaskOut,
    TaskStatus,
    TaskUpdate,
    TelegramLinkOut,
    VerifyOut,
)
from control_plane.scheduler.dialer import fire_now, fire_verification
from control_plane.security import pin, ratelimit
from control_plane.services.bootstrap import valid_timezone
from control_plane.services.credentials import agent_readiness
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.queries import NotFound, get_scoped, require_scoped, tenant_key
from control_plane.verification import service as verification
from core.config.languages import BY_CODE
from core.config.settings import get_settings
from core.utils.clock import system_clock

router = APIRouter(prefix="/personal", tags=["personal"])

MAX_PHONES = 5
#: A PIN is reset without the old one only this soon after signing in.
RECENT_SIGN_IN_MIN = 10


def _user(scope: Scope) -> str:
    if not scope.user_id:
        raise HTTPException(403, "Sign in with your own account to use your assistant.")
    return scope.user_id


UserId = Annotated[str, Depends(_user)]
Db = Annotated[AsyncSession, Depends(get_session)]


# -- profile ------------------------------------------------------------------


async def _profile(session: AsyncSession, user_id: str) -> UserProfile:
    query = select(UserProfile).where(UserProfile.user_id == user_id)
    profile = (await session.execute(query)).scalar_one_or_none()
    if profile is None:
        raise NotFound("your assistant is not set up yet; sign in again")
    return profile


async def _profile_out(session: AsyncSession, profile: UserProfile) -> ProfileOut:
    zone = profile.timezone or (await session.execute(select(Workspace.timezone))).scalar_one_or_none()
    return ProfileOut(
        **{name: getattr(profile, name) for name in ProfileUpdate.model_fields if name != "timezone"},
        timezone=zone or get_settings().default_timezone,
        has_pin=bool(profile.pin_hash),
        personal_agent_id=profile.personal_agent_id,
        telegram_linked=bool(profile.telegram_chat_id),
    )


@router.get("/profile", response_model=ProfileOut)
async def get_profile(user_id: UserId, session: Db) -> Any:
    return await _profile_out(session, await _profile(session, user_id))


@router.put("/profile", response_model=ProfileOut)
async def update_profile(payload: ProfileUpdate, user_id: UserId, session: Db) -> Any:
    fields = payload.model_dump(exclude_unset=True)
    if fields.get("timezone") and not valid_timezone(fields["timezone"]):
        raise HTTPException(400, "That time zone does not exist.")
    if fields.get("language") and fields["language"] not in BY_CODE:
        raise HTTPException(400, "That language is not supported.")
    if fields.get("require_pin_inbound", True) is None:
        del fields["require_pin_inbound"]
    profile = await _profile(session, user_id)
    for name, value in fields.items():
        setattr(profile, name, value)
    await session.flush()
    if fields.keys() & {"timezone", "language", "display_name"}:
        await daily.refresh(session, user_id=user_id)
        profile = await _profile(session, user_id)
    return await _profile_out(session, profile)


# -- who answers the user's own calls -------------------------------------------


async def _inbound_out(session: AsyncSession, profile: UserProfile) -> InboundOut:
    chosen = profile.inbound_agent_id
    verified = select(UserPhone.id).where(
        UserPhone.user_id == profile.user_id, UserPhone.verified_at.is_not(None), UserPhone.pending_claim_until.is_(None)
    )
    return InboundOut(
        agent_id=chosen, unavailable=bool(chosen) and await _cannot_answer(session, chosen) is not None,
        number=get_settings().shared_did, phone_verified=(await session.execute(verified.limit(1))).first() is not None,
        has_pin=bool(profile.pin_hash),
    )


async def _cannot_answer(session: AsyncSession, agent_id: str) -> str | None:
    agent = await get_scoped(session, Agent, agent_id)
    if agent is None or not agent.is_active:
        return "This agent is switched off. Activate it first."
    if not (await agent_readiness(session, agent.config))["ready"]:
        return "This agent is not ready to take calls yet."
    return None


@router.get("/inbound", response_model=InboundOut)
async def get_inbound(user_id: UserId, session: Db) -> Any:
    return await _inbound_out(session, await _profile(session, user_id))


@router.put("/inbound", response_model=InboundOut)
async def choose_inbound(payload: InboundIn, user_id: UserId, session: Db) -> Any:
    """From then on the user's own calls reach this agent without a PIN, and it treats
    them as a customer. Calls to the user are not affected."""
    profile = await _profile(session, user_id)
    if payload.agent_id is not None:
        await require_scoped(session, Agent, payload.agent_id)
        if payload.agent_id == profile.personal_agent_id:
            raise HTTPException(409, "This is your assistant. It answers when no business agent is chosen.")
        if problem := await _cannot_answer(session, payload.agent_id):
            raise HTTPException(409, problem)
    profile.inbound_agent_id = payload.agent_id
    await session.flush()
    return await _inbound_out(session, profile)


# -- the morning briefing and the evening wrap-up --------------------------------


@router.get("/daily-calls", response_model=daily.DailyCalls)
async def get_daily_calls(user_id: UserId, session: Db) -> Any:
    return daily.settings_of(await _profile(session, user_id))


@router.put("/daily-calls", response_model=daily.DailyCalls)
async def set_daily_calls(payload: daily.DailyCalls, user_id: UserId, session: Db) -> Any:
    """409 without a verified phone."""
    try:
        return await daily.save(session, payload, user_id=user_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# -- phones -------------------------------------------------------------------


async def _phone(session: AsyncSession, phone_id: str, user_id: str) -> UserPhone:
    phone = await require_scoped(session, UserPhone, phone_id, for_update=True)
    if phone.user_id != user_id:
        raise NotFound(f"userphone {phone_id} not found")
    return phone


async def _phone_out(session: AsyncSession, phone: UserPhone) -> PhoneOut:
    status, until = "unverified", None
    if phone.verified_at is not None:
        claim = await verification.claimant(session, phone)
        status, until = ("contested", claim.pending_claim_until) if claim else ("verified", None)
    elif phone.pending_claim_until is not None:
        status, until = "claiming", phone.pending_claim_until
    return PhoneOut(
        id=phone.id, e164=phone.e164, label=phone.label, is_primary=phone.is_primary, status=status,
        verified_at=phone.verified_at, claim_until=until,
    )


@router.get("/phones", response_model=list[PhoneOut])
async def list_phones(user_id: UserId, session: Db) -> Any:
    rows = await session.execute(
        select(UserPhone).where(UserPhone.user_id == user_id).order_by(UserPhone.created_at, UserPhone.id)
    )
    return [await _phone_out(session, phone) for phone in rows.scalars().all()]


@router.post("/phones", response_model=PhoneOut, status_code=201)
async def add_phone(payload: PhoneCreate, user_id: UserId, session: Db) -> Any:
    """Add a number. It is not verified until its code is confirmed."""
    try:
        e164 = normalise_number(payload.phone)
    except TelephonyError as exc:
        raise HTTPException(400, str(exc)) from exc
    indian = e164.startswith("+91")
    if not any(e164.startswith(p) for p in get_settings().allowed_dial_prefix_list) or (
        indian and not (len(e164) == 13 and e164[3] in "6789")
    ):
        raise HTTPException(400, "Use an Indian mobile number: +91 and ten digits.")
    # One at a time, or two requests could add the same number.
    await session.execute(
        select(UserProfile.user_id).where(UserProfile.user_id == user_id).with_for_update()
    )
    held = (await session.execute(select(UserPhone.e164).where(UserPhone.user_id == user_id))).scalars().all()
    if e164 in held:
        raise HTTPException(409, "You have added this number already.")
    if len(held) >= MAX_PHONES:
        raise HTTPException(409, f"You can have at most {MAX_PHONES} phones. Remove one first.")
    phone = UserPhone(user_id=user_id, e164=e164, label=payload.label, code_attempts=0, is_primary=False)
    session.add(phone)
    await session.flush()
    return await _phone_out(session, phone)


@router.patch("/phones/{phone_id}", response_model=PhoneOut)
async def update_phone(phone_id: str, payload: PhoneUpdate, user_id: UserId, session: Db) -> Any:
    """Rename it, or make it the one that reminders ring."""
    phone = await _phone(session, phone_id, user_id)
    if payload.label is not None:
        phone.label = payload.label
    if payload.is_primary:
        if phone.verified_at is None:
            raise HTTPException(409, "Verify this number first.")
        await session.execute(
            update(UserPhone)
            .where(UserPhone.user_id == user_id, UserPhone.id != phone.id)
            .values(is_primary=False)
        )
        phone.is_primary = True
        await session.flush()
        await daily.refresh(session, user_id=user_id)
        phone = await _phone(session, phone_id, user_id)
    await session.flush()
    return await _phone_out(session, phone)


_TOMORROW = "No more verification calls today. Try again tomorrow."
_NOT_NOW = (503, "We cannot make verification calls at the moment. Please try again later.")
#: Why there was no call, for the user. The first that applies; anything else is :data:`_NOT_NOW`.
_NOT_CALLED = {
    ReasonCode.ON_DNC: (409, "Someone at this number asked Voxa not to call it. Call our number from that phone to allow it again."),
    ReasonCode.VERIFY_CAP: (429, "No more verification calls for now. Try again tomorrow, or in a week."),
    ReasonCode.OUTSIDE_HOURS: (409, "We make these calls between 9 in the morning and 9 at night. Try again then."),
    ReasonCode.FREQ_CAP_IN_FLIGHT: (409, "This number is on a call already. Try again in two minutes."),
    ReasonCode.CONCURRENCY: (429, "All our lines are busy. Please try again in a minute."),
    **dict.fromkeys(
        (ReasonCode.USER_CAP_CALLS, ReasonCode.USER_CAP_MINUTES, ReasonCode.USER_CAP_USD), (429, _TOMORROW)
    ),
}


@router.post("/phones/{phone_id}/verify", response_model=VerifyOut, status_code=202)
async def verify_phone(phone_id: str, user_id: UserId, session: Db) -> Any:
    """Call it and speak a code. 429 when the number or the account has had its calls,
    409 when it cannot be called (now), 503 when no such calls are made."""
    await _phone(session, phone_id, user_id)
    if not (verification.CALLS_READY and get_settings().service_token):
        raise HTTPException(503, "Verification calls are not switched on yet. Your number is saved.")
    await session.commit()  # the dialer takes its own locks
    now = system_clock.now()
    claim = await fire_verification(phone_id, user_id=user_id)
    if claim.status == "skipped":
        raise HTTPException(409, "You have already proved that this number is yours.")
    if claim.status != "dialing":
        status, text = next((v for k, v in _NOT_CALLED.items() if k in claim.reasons), _NOT_NOW)
        raise HTTPException(status, text)
    return VerifyOut(call_id=claim.call_id, expires_at=now + verification.CODE_TTL)


@router.post("/phones/{phone_id}/confirm", response_model=PhoneOut)
async def confirm_phone(phone_id: str, payload: PhoneConfirm, user_id: UserId, session: Db) -> Any:
    """The code that was heard. A number of another account starts a claim instead."""
    phone = await _phone(session, phone_id, user_id)
    answer = await verification.confirm(session, phone, payload.code, now=system_clock.now())
    if answer in ("wrong", "expired"):
        await session.commit()  # a wrong code counts
        raise HTTPException(
            400,
            "That code is not right. Please try again." if answer == "wrong"
            else "This code is no longer valid. Ask for a new call.",
        )
    return await _phone_out(session, phone)


@router.post("/phones/{phone_id}/release", response_model=None, status_code=204)
async def release_phone(phone_id: str, user_id: UserId, session: Db) -> None:
    """Give a contested number to the account that claims it, now."""
    phone = await _phone(session, phone_id, user_id)
    try:
        await verification.release(session, phone, now=system_clock.now())
    except verification.NothingToDecide as exc:
        raise HTTPException(409, "Nobody is claiming this number.") from exc


@router.post("/phones/{phone_id}/block-claim", response_model=PhoneOut)
async def block_claim(phone_id: str, user_id: UserId, session: Db) -> Any:
    """Keep a contested number and end the claim."""
    phone = await _phone(session, phone_id, user_id)
    try:
        await verification.block(session, phone)
    except verification.NothingToDecide as exc:
        raise HTTPException(409, "Nobody is claiming this number.") from exc
    return await _phone_out(session, phone)


@router.delete("/phones/{phone_id}", response_model=None, status_code=204)
async def delete_phone(phone_id: str, user_id: UserId, session: Db) -> None:
    phone = await _phone(session, phone_id, user_id)
    try:
        await verification.release(session, phone, now=system_clock.now())
    except verification.NothingToDecide:
        pass
    await session.execute(
        update(UserProfile)
        .where(UserProfile.user_id == user_id, UserProfile.escalation_phone_id == phone.id)
        .values(escalation_phone_id=None)
    )
    await session.delete(phone)
    await verification.promote(session, user_id)
    await session.flush()
    await daily.refresh(session, user_id=user_id)


# -- PIN and Telegram ---------------------------------------------------------

#: ``pin_attempts.caller_e164`` of the settings page. Not a caller ID that can be forged.
_DASHBOARD = f"{pin.TRUSTED}dashboard"


async def _store_pin(session: AsyncSession, profile: UserProfile, pin_hash: str | None) -> None:
    profile.pin_hash = pin_hash
    await pin.clear_lockout(session, profile.user_id, now=system_clock.now())


@router.put("/pin", response_model=None, status_code=204)
async def set_pin(payload: PinSet, user_id: UserId, session: Db) -> None:
    """Set it, or change it by naming the current one."""
    profile = await _profile(session, user_id)
    if profile.pin_hash:
        if not payload.current_pin:
            raise HTTPException(400, "Enter your current PIN as well.")
        result = await pin.check_pin(
            session, user_id=user_id, caller=_DASHBOARD, call_id=None, digits=payload.current_pin,
            now=system_clock.now(),
        )
        if not result.ok:
            await session.commit()  # the try counts
            if result.reason == "wrong":
                raise HTTPException(400, "The current PIN is not right.")
            raise HTTPException(429, "Too many wrong PINs. Try again later, or reset it.")
    try:
        pin_hash = await asyncio.to_thread(pin.hash_pin, payload.pin)
    except pin.InvalidPin as exc:
        raise HTTPException(400, str(exc)) from exc
    await _store_pin(session, profile, pin_hash)


def _signed_in_recently(authorization: str | None) -> bool:
    """``fva``: minutes since this session last proved who it is (Clerk).

    The token was verified when the scope was established, so only its contents
    are read here. A session that does not say is recent in development only.
    """
    try:
        claims = jwt.decode((authorization or "").partition(" ")[2], options={"verify_signature": False})
        minutes = claims["fva"][0]
    except (jwt.PyJWTError, KeyError, IndexError, TypeError):
        return not get_settings().is_production
    return type(minutes) is int and 0 <= minutes <= RECENT_SIGN_IN_MIN


@router.post("/pin/reset", response_model=None, status_code=204)
async def reset_pin(
    user_id: UserId, session: Db, authorization: Annotated[str | None, Header()] = None
) -> None:
    """Remove the PIN and its lockouts. Needs a recent sign-in."""
    if not _signed_in_recently(authorization):
        raise HTTPException(403, "Sign out, sign in again, and reset your PIN within ten minutes.")
    await _store_pin(session, await _profile(session, user_id), None)


@router.post("/telegram/link", response_model=TelegramLinkOut, status_code=201)
@unbuilt
async def link_telegram(scope: Scope) -> Any:
    """The link that opens the bot. The same as connecting ``telegram``."""
    todo()


# -- notes --------------------------------------------------------------------


@router.get("/notes", response_model=NoteList)
async def list_notes(
    user_id: UserId,
    session: Db,
    q: str | None = Query(default=None, max_length=200, description="By words."),
    tag: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Any:
    items, total = await notes.page(session, user_id=user_id, query=q, tag=tag, limit=limit, offset=offset)
    return {"items": items, "total": total}


@router.post("/notes", response_model=NoteOut, status_code=201)
async def add_note(payload: NoteCreate, user_id: UserId, session: Db) -> Any:
    try:
        return await notes.add(session, payload, user_id=user_id, source="dashboard")
    except notes.LimitReached as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/notes/{note_id}", response_model=NoteOut)
async def get_note(note_id: str, user_id: UserId, session: Db) -> Any:
    return await notes.get(session, note_id, user_id=user_id)


@router.patch("/notes/{note_id}", response_model=NoteOut)
async def update_note(note_id: str, payload: NoteUpdate, user_id: UserId, session: Db) -> Any:
    return await notes.update(session, note_id, payload, user_id=user_id)


@router.delete("/notes/{note_id}", response_model=None, status_code=204)
async def delete_note(note_id: str, user_id: UserId, session: Db) -> None:
    await session.delete(await notes.get(session, note_id, user_id=user_id))


# -- tasks --------------------------------------------------------------------


@router.get("/tasks", response_model=TaskList)
async def list_tasks(
    user_id: UserId,
    session: Db,
    q: str | None = Query(default=None, max_length=200, description="By words of the title."),
    status: TaskStatus | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Any:
    items, total = await tasks.page(
        session, user_id=user_id, status=status, query=q, limit=limit, offset=offset
    )
    return {"items": items, "total": total}


@router.post("/tasks", response_model=TaskOut, status_code=201)
async def add_task(payload: TaskCreate, user_id: UserId, session: Db) -> Any:
    try:
        return await tasks.add(session, payload, user_id=user_id, source="dashboard")
    except notes.LimitReached as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch("/tasks/{task_id}", response_model=TaskOut)
async def update_task(task_id: str, payload: TaskUpdate, user_id: UserId, session: Db) -> Any:
    return await tasks.update(session, task_id, payload, user_id=user_id)


@router.delete("/tasks/{task_id}", response_model=None, status_code=204)
async def delete_task(task_id: str, user_id: UserId, session: Db) -> None:
    await session.delete(await tasks.get(session, task_id, user_id=user_id))


# -- overnight ----------------------------------------------------------------


@contextmanager
def _conflicts() -> Iterator[None]:
    try:
        yield
    except (overnight.Conflict, notes.LimitReached) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/overnight", response_model=list[ListOut])
async def list_overnight(
    user_id: UserId, session: Db, limit: int = Query(default=10, ge=1, le=50)
) -> Any:
    """What was left to the assistant, newest first: what is done, what needs the user, what failed."""
    return await overnight.recent(session, user_id=user_id, limit=limit)


@router.post("/overnight", response_model=ListOut, status_code=201)
async def add_overnight(payload: ListCreate, user_id: UserId, session: Db) -> Any:
    """Store a list and say what each item would do. Nothing runs before ``/start``."""
    allowed = await ratelimit.hit(
        session, tenant_key("overnight.lists"), limit=20, window_s=ratelimit.DAY_S, now=system_clock.now()
    )
    if not allowed:
        raise HTTPException(429, "That is as many lists as you can make in a day.")
    batch_id = str(uuid.uuid4())
    await session.commit()  # the model may take half a minute
    items = await overnight_model.suggest(batch_id, payload.items, user_id=user_id)
    batch = await overnight.add(session, items, user_id=user_id, allowed=False, batch_id=batch_id)
    return await overnight.view(session, batch)


@router.post("/overnight/{list_id}/start", response_model=ListOut)
async def start_overnight(list_id: str, payload: ListStart, user_id: UserId, session: Db) -> Any:
    """Start it, with the user's yes to the actions they name. The others are held and asked about."""
    with _conflicts():
        return await overnight.view(
            session, await overnight.start(session, list_id, payload.allow, user_id=user_id)
        )


@router.post("/overnight/{list_id}/stop", response_model=ListOut)
async def stop_overnight(list_id: str, user_id: UserId, session: Db) -> Any:
    with _conflicts():
        return await overnight.view(session, await overnight.stop(session, list_id, user_id=user_id))


@router.post("/overnight/items/{item_id}/allow", response_model=ListOut)
async def allow_overnight(item_id: str, payload: Allow, user_id: UserId, session: Db) -> Any:
    """Say yes to a held item. It runs now."""
    with _conflicts():
        return await overnight.view(
            session, await overnight.allow(session, item_id, payload.action_hash, user_id=user_id)
        )


@router.post("/overnight/items/{item_id}/dismiss", response_model=ListOut)
async def dismiss_overnight(item_id: str, user_id: UserId, session: Db) -> Any:
    with _conflicts():
        return await overnight.view(session, await overnight.dismiss(session, item_id, user_id=user_id))


# -- calls --------------------------------------------------------------------


class CallMeIn(BaseModel):
    """No number: the assistant only rings a phone that the user has verified."""

    model_config = ConfigDict(extra="forbid")

    #: One of the user's verified phones. Their primary one unless given.
    phone_id: str | None = Field(default=None, max_length=36)


@router.post("/call-me", response_model=BriefDetail, status_code=http.HTTP_201_CREATED)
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
        raise HTTPException(http.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (service.Conflict, service.Invalid) as exc:
        raise HTTPException(http.HTTP_409_CONFLICT, str(exc)) from exc
    if not created:
        response.status_code = http.HTTP_200_OK
    await session.commit()
    await fire_now(brief.id)
    await session.refresh(brief)
    return brief
