"""DialPermit and the AttemptJournal protocol (ARCHITECTURE §5.2, §6.1). Frozen in W0-1.

``can_dial()`` is the only issuer of a :class:`DialPermit`; ``place_call()``
is the only consumer. A permit is bound to one attempt, one call and one
phone number, expires within :data:`PERMIT_TTL_S`, and is signed with
``HKDF(MASTER_KEY, "dial-permit")``. Signature and expiry are checked here
(:func:`verify_permit`); **single use** is enforced by the journal's atomic
consume (§5.2 step 1), because only the database can make "exactly once"
true across processes.

``services.telephony`` may import this module and nothing else from
``compliance`` (§1.3), which is why the journal protocol lives here.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from control_plane.crypto import derive_key

#: Upper bound on a permit's life (§6.1: "expiry ≤ 120 s").
PERMIT_TTL_S = 120
_KEY_PURPOSE = "dial-permit"


class PermitInvalid(Exception):
    """Forged, expired, or bound to a different call/phone. Never dial."""


@dataclass(frozen=True)
class DialPermit:
    attempt_id: str | None
    call_id: str
    phone: str
    #: The number to call from. No other may be shown to the person called.
    caller_id: str | None
    nonce: str
    #: Expiry, epoch seconds (UTC).
    exp: int
    #: hex HMAC-SHA256 over the other fields.
    sig: str

    def signing_payload(self) -> bytes:
        return _payload(self.attempt_id, self.call_id, self.phone, self.caller_id, self.nonce, self.exp)


def _payload(
    attempt_id: str | None, call_id: str, phone: str, caller_id: str | None, nonce: str, exp: int
) -> bytes:
    return "|".join(["v2", attempt_id or "-", call_id, phone, caller_id or "-", nonce, str(exp)]).encode()


def _sign(payload: bytes) -> str:
    return hmac.new(derive_key(_KEY_PURPOSE), payload, hashlib.sha256).hexdigest()


def _epoch(now: datetime | None) -> int:
    return int((now or datetime.now(timezone.utc)).timestamp())


def issue_permit(
    *,
    attempt_id: str | None,
    call_id: str,
    phone: str,
    caller_id: str | None = None,
    now: datetime | None = None,
    ttl_s: int = PERMIT_TTL_S,
) -> DialPermit:
    """Mint a permit. Call only from the gate, after an ``allow`` verdict."""
    ttl_s = min(ttl_s, PERMIT_TTL_S)
    nonce = secrets.token_hex(16)
    exp = _epoch(now) + ttl_s
    return DialPermit(
        attempt_id=attempt_id,
        call_id=call_id,
        phone=phone,
        caller_id=caller_id,
        nonce=nonce,
        exp=exp,
        sig=_sign(_payload(attempt_id, call_id, phone, caller_id, nonce, exp)),
    )


def verify_permit(
    permit: DialPermit, *, call_id: str, phone: str, caller_id: str | None = None, now: datetime | None = None
) -> None:
    """Raise :class:`PermitInvalid` unless the permit is authentic, live and matches."""
    if not hmac.compare_digest(_sign(permit.signing_payload()), permit.sig):
        raise PermitInvalid("signature mismatch")
    if _epoch(now) >= permit.exp:
        raise PermitInvalid("expired")
    if permit.exp - _epoch(now) > PERMIT_TTL_S:
        raise PermitInvalid("expiry beyond the permitted window")
    if not permit.attempt_id:
        raise PermitInvalid("permit is for no attempt, so nothing could consume it")
    if permit.call_id != call_id:
        raise PermitInvalid("permit is for a different call")
    if permit.phone != phone:
        raise PermitInvalid("permit is for a different phone")
    if permit.caller_id != caller_id:
        raise PermitInvalid("permit is for another number to call from")


@runtime_checkable
class AttemptJournal(Protocol):
    """The dial journal for one attempt (§5.2). Each method is its own short transaction.

    Implemented over ``brief_attempts`` by F2/W0-3 and by ``FakeTelephony``'s
    harness (W0-5). The order of calls made by ``place_call`` is fixed:

    1. :meth:`consume_permit` - atomic single-use consume; ``False`` aborts
       (replay, cancel, or lost lease). Nothing external has happened yet.
    2. :meth:`record_dispatch` - after ``create_dispatch``; state ``dispatched``.
    3. :meth:`still_wanted` - ``False`` means the brief was cancelled: the
       caller deletes the room and calls :meth:`mark_abandoned`.
    4. :meth:`mark_sip_requested` - persisted **before** the SIP request. From
       here the attempt is "possibly dialed" and is never re-dialed.
    5. :meth:`record_sip_outcome` - after the single, never-retried
       ``create_sip_participant``.
    """

    async def consume_permit(self, permit: DialPermit) -> bool: ...

    async def record_dispatch(self, dispatch_id: str | None, room_name: str) -> None: ...

    async def still_wanted(self) -> bool: ...

    async def mark_abandoned(self, reason: str) -> None: ...

    async def mark_sip_requested(self) -> None: ...

    async def record_sip_outcome(
        self,
        *,
        answered: bool,
        sip_call_id: str | None,
        call_status: str,
        sip_status_code: int | None,
    ) -> None: ...


__all__ = [
    "PERMIT_TTL_S",
    "AttemptJournal",
    "DialPermit",
    "PermitInvalid",
    "issue_permit",
    "verify_permit",
]
