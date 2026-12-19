"""The keypad PIN: hashing, verification and lockout (ARCHITECTURE §7.3 steps 3-4).

The digits exist only as an argument here. They are never logged, stored,
audited or returned, and no error message contains them.

Lockout, per (user, caller number): a wait after 3/5/7/9 wrong PINs in a row.
Per user: no more than 20 wrong PINs within 24 hours. Failures are forgotten
after 24 hours, or when the user resets in the dashboard (:func:`clear_lockout`).

A caller ID can be forged, so anybody can use up the *inbound* tries of a number.
That must not shut the owner out: calls we placed ourselves and browser calls,
which a forger cannot get, are counted separately (:func:`caller_key`), and the
owner is told about every lock (``pin.locked``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import PinAttempt, UserProfile
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.tenancy import system_scope
from core.config.enums import CallDirection
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

MAX_DIGITS = 8
#: (wrong PINs in a row, wait before the next try), highest first.
BACKOFF = (
    (9, timedelta(hours=24)),
    (7, timedelta(hours=1)),
    (5, timedelta(minutes=15)),
    (3, timedelta(minutes=1)),
)
#: Failures older than this count for nothing.
MEMORY = timedelta(hours=24)
#: Marks callers whose identity does not rest on a caller ID.
TRUSTED = "trusted:"
#: ``caller_e164`` of the row that marks a dashboard reset; earlier rows no longer count.
RESET_MARK = "dashboard-reset"

_hasher = PasswordHasher()


class InvalidPin(ValueError):
    """Not an acceptable PIN. The message never repeats the digits."""


def caller_key(direction: str, phone_number: str | None) -> str:
    """Whose tries these are. Only an inbound number can be forged."""
    if direction == CallDirection.INBOUND:
        return (phone_number or "unknown")[:32]
    return f"{TRUSTED}{phone_number or 'web'}"[:32]


def hash_pin(digits: str) -> str:
    """Hash a new PIN for ``user_profile.pin_hash`` (6-8 digits)."""
    minimum = get_settings().pin_min_digits
    if not digits.isascii() or not digits.isdigit() or not minimum <= len(digits) <= MAX_DIGITS:
        raise InvalidPin(f"The PIN must be {minimum} to {MAX_DIGITS} digits.")
    steps = {(int(b) - int(a)) % 10 for a, b in zip(digits, digits[1:])}
    if len(steps) == 1 and steps <= {0, 1, 9}:
        raise InvalidPin("Choose a PIN that is not one repeated digit or a simple sequence.")
    return _hasher.hash(digits)


def _matches(pin_hash: str, digits: str) -> bool:
    try:
        return _hasher.verify(pin_hash, digits)
    except (Argon2Error, InvalidHashError):
        return False


@dataclass(frozen=True)
class PinResult:
    ok: bool
    #: ``ok`` / ``wrong`` / ``locked`` (this caller) / ``too_many`` (every such caller) / ``not_set``.
    reason: str
    retry_at: datetime | None = None


async def check_pin(
    session: AsyncSession, *, user_id: str, caller: str, call_id: str, digits: str, now: datetime
) -> PinResult:
    """Verify ``digits`` and record the attempt. The caller must commit, also on failure.

    Run inside the user's tenant scope. A blocked attempt is not verified and
    not recorded, so it reveals nothing and cannot extend the lock.
    """
    # One attempt at a time per user, or parallel calls would each see the
    # count before the others' failures.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"pin:{user_id}", 0)))
    )
    pin_hash = (
        await session.execute(select(UserProfile.pin_hash).where(UserProfile.user_id == user_id))
    ).scalar_one_or_none()
    if not pin_hash:
        return PinResult(False, "not_set")

    if (blocked := await lock_state(session, user_id=user_id, caller=caller, now=now)) is not None:
        return blocked

    # argon2 is deliberately slow; off the event loop, which is carrying calls.
    ok = await asyncio.to_thread(_matches, pin_hash, digits)
    await session.flush()  # nothing of the tenant's may be written in the system scope
    with system_scope("pin.attempt"):
        session.add(
            PinAttempt(user_id=user_id, caller_e164=caller[:32], call_id=call_id, ok=ok, at=now)
        )
        await session.flush()
    if ok:
        return PinResult(True, "ok")
    locked = await lock_state(session, user_id=user_id, caller=caller, now=now)
    if locked is None:
        return PinResult(False, "wrong")
    await _tell_owner(session, user_id, locked)
    return locked


async def _tell_owner(session: AsyncSession, user_id: str, locked: PinResult) -> None:
    """Once per lock, since blocked tries are not recorded. No digits, no caller number."""
    try:
        await outbox.emit(
            session,
            EventType.PIN_LOCKED,
            subject_type="user",
            subject_id=user_id,
            payload={"retry_at": locked.retry_at.isoformat(), "all_callers": locked.reason == "too_many"},
        )
    except NotImplementedError:
        # TEMPORARY(F5): the outbox is a stub, so nobody is told yet.
        logger.warning("user %s: PIN locked; no event outbox yet", user_id)


async def lock_state(
    session: AsyncSession, *, user_id: str, caller: str, now: datetime
) -> PinResult | None:
    """The lock in force for this caller, or ``None`` when a try is allowed."""
    daily = get_settings().pin_daily_max_fails
    trusted = PinAttempt.caller_e164.startswith(TRUSTED, autoescape=True)
    await session.flush()
    with system_scope("pin.lock_state"):
        reset_id = (
            await session.execute(
                select(func.coalesce(func.max(PinAttempt.id), 0)).where(
                    PinAttempt.user_id == user_id, PinAttempt.caller_e164 == RESET_MARK
                )
            )
        ).scalar_one()
        mine = (PinAttempt.user_id == user_id, PinAttempt.id > reset_id)
        same_kind = trusted if caller.startswith(TRUSTED) else ~trusted
        failures = (
            (
                await session.execute(
                    select(PinAttempt.at)
                    .where(*mine, same_kind, PinAttempt.ok.is_(False), PinAttempt.at > now - MEMORY)
                    .order_by(PinAttempt.id.desc())
                    .limit(daily)
                )
            )
            .scalars()
            .all()
        )
        if len(failures) >= daily:
            return PinResult(False, "too_many", failures[-1] + MEMORY)

        streak: list[datetime] = []
        for ok, at in await session.execute(
            select(PinAttempt.ok, PinAttempt.at)
            .where(*mine, PinAttempt.caller_e164 == caller[:32])
            .order_by(PinAttempt.id.desc())
            .limit(BACKOFF[0][0])
        ):
            # A day without a wrong PIN ends the row. Measured from one to the
            # next, or the 24-hour lock would lift as the first of nine ages.
            if ok or (streak[-1] if streak else now) - at >= MEMORY:
                break
            streak.append(at)

    for count, wait in BACKOFF:
        if len(streak) >= count:
            retry_at = streak[0] + wait
            return PinResult(False, "locked", retry_at) if now < retry_at else None
    return None


async def clear_lockout(session: AsyncSession, user_id: str, *, now: datetime) -> None:
    """Forget earlier failures. Only for a signed-in user, with or without a new PIN (P1)."""
    await session.flush()
    with system_scope("pin.reset"):
        session.add(PinAttempt(user_id=user_id, caller_e164=RESET_MARK, ok=True, at=now))
        await session.flush()
