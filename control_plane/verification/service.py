"""The only way a phone becomes "self" (§11.1 P1, finding 1). P1 writes the bodies.

``request`` makes a ``brief_attempts`` row with ``kind='verification'`` and a call
with ``redacted=true``, and asks the gate with purpose ``verification`` (its own
caps, the platform's budget). The dialer places it: nothing here calls
``place_call``. The code exists in the dialer and in ``plan.script_ciphertext``;
the database gets its hash.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, UserPhone

#: Wrong codes before a new call is needed, and how long one is valid.
MAX_ATTEMPTS = 5
CODE_TTL_MINUTES = 10
CODE_DIGITS = 6


class VerificationRefused(Exception):
    """``reason`` is a :class:`~control_plane.compliance.gate.ReasonCode`; the message is for the user."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


async def request(session: AsyncSession, phone: UserPhone, *, now: datetime) -> Call:
    """Queue the call. Raises :class:`VerificationRefused`."""
    raise NotImplementedError


async def confirm(
    session: AsyncSession, phone: UserPhone, code: str, *, now: datetime
) -> Literal["verified", "claiming", "wrong", "expired"]:
    """``claiming``: the number is verified in another workspace, whose owner has
    ``CLAIM_COOLING_OFF_H`` to block it and is told at once."""
    raise NotImplementedError


async def complete_claims(*, now: datetime) -> int:
    """Hand over the numbers whose cooling-off ended. Idempotent, and crosses
    workspaces, so it runs in a ``system_scope``."""
    raise NotImplementedError
