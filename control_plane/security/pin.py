"""The keypad PIN: hashing, verification and lockout (ARCHITECTURE §7.3 steps 3-4).

The digits exist only as an argument here. They are never logged, stored,
audited or returned, and no error message contains them.

Lockout, per (user, caller number): a wait after 3/5/7/9 wrong PINs in a row.
Per user: 20 wrong PINs within 24 hours stop all attempts until the user
resets the PIN in the dashboard (:func:`clear_lockout`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import PinAttempt, UserProfile
from control_plane.tenancy import system_scope
from core.config.settings import get_settings

MAX_DIGITS = 8
#: (wrong PINs in a row, wait before the next try), highest first.
BACKOFF = (
    (9, timedelta(hours=24)),
    (7, timedelta(hours=1)),
    (5, timedelta(minutes=15)),
    (3, timedelta(minutes=1)),
)
#: ``caller_e164`` of the row that marks a dashboard reset; earlier rows no longer count.
RESET_MARK = "dashboard-reset"

_hasher = PasswordHasher()


class InvalidPin(ValueError):
    """Not an acceptable PIN. The message never repeats the digits."""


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
    #: ``ok`` / ``wrong`` / ``locked`` / ``reset_required`` / ``not_set``.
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
    with system_scope("pin.attempt"):
        session.add(
            PinAttempt(user_id=user_id, caller_e164=caller[:32], call_id=call_id, ok=ok, at=now)
        )
        await session.flush()
    if ok:
        return PinResult(True, "ok")
    return await lock_state(session, user_id=user_id, caller=caller, now=now) or PinResult(False, "wrong")


async def lock_state(
    session: AsyncSession, *, user_id: str, caller: str, now: datetime
) -> PinResult | None:
    """The lock in force for this caller, or ``None`` when a try is allowed."""
    daily = get_settings().pin_daily_max_fails
    with system_scope("pin.lock_state"):
        reset_id = (
            await session.execute(
                select(func.coalesce(func.max(PinAttempt.id), 0)).where(
                    PinAttempt.user_id == user_id, PinAttempt.caller_e164 == RESET_MARK
                )
            )
        ).scalar_one()
        mine = (PinAttempt.user_id == user_id, PinAttempt.id > reset_id)
        failures = (
            (
                await session.execute(
                    select(PinAttempt.at)
                    .where(*mine, PinAttempt.ok.is_(False))
                    .order_by(PinAttempt.id.desc())
                    .limit(daily)
                )
            )
            .scalars()
            .all()
        )
        # Nothing is recorded while blocked, so these stay within 24 hours of
        # each other, and the stop holds, until a reset.
        if len(failures) >= daily and failures[0] - failures[-1] <= timedelta(hours=24):
            return PinResult(False, "reset_required")

        streak = []
        for ok, at in await session.execute(
            select(PinAttempt.ok, PinAttempt.at)
            .where(*mine, PinAttempt.caller_e164 == caller[:32])
            .order_by(PinAttempt.id.desc())
            .limit(BACKOFF[0][0])
        ):
            if ok:
                break
            streak.append(at)

    for count, wait in BACKOFF:
        if len(streak) >= count:
            retry_at = streak[0] + wait
            return PinResult(False, "locked", retry_at) if now < retry_at else None
    return None


async def clear_lockout(session: AsyncSession, user_id: str, *, now: datetime) -> None:
    """Forget earlier failures. Only for a signed-in user resetting their PIN (P1)."""
    with system_scope("pin.reset"):
        session.add(PinAttempt(user_id=user_id, caller_e164=RESET_MARK, ok=True, at=now))
        await session.flush()
