"""``emit()``: write an event to the outbox (ARCHITECTURE §8).

``emit`` inserts an ``events`` row **in the caller's transaction**, so an event
exists exactly when the change that caused it was committed. It stamps the
workspace from the current scope and notifies :data:`CHANNEL`. From there:

* ``events.dispatcher`` fans the row out to the same workspace's webhooks and to
  internal jobs (notifications);
* ``services.live_events`` pushes it to the same workspace's open dashboards.

Payloads leave the platform, so they never carry a PIN, key or token:
:func:`scrub` takes out what looks like one, whoever put it there.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Event
from control_plane.events.types import EventType
from control_plane.tenancy.scope import Scope, ScopeMissing, get_scope
from core.utils.jsonsafe import json_safe

logger = logging.getLogger(__name__)

#: ``LISTEN`` channel. The message is ``"{workspace_id}:{event id}"``, with no
#: workspace for ``system.*``. A hint only: readers take the workspace from the row.
CHANNEL = "voxa_events"

REDACTED = "[redacted]"

_SECRET_WORDS = frozenset(
    {
        "pin", "otp", "cvv", "passcode", "password", "passwd", "secret", "token", "jwt", "cookie",
        "authorization", "credential", "credentials", "ciphertext", "digits", "dtmf", "nonce",
    }
)
_SECRET_NAMES = re.compile(r"(?:api|access|private|secret|signing|master|auth)[_-]?key", re.I)
_SECRET_VALUES = re.compile(
    r"-----BEGIN[\s\S]*?(?:-----END[^-]*-----|\Z)"
    r"|\bBearer\s+[\w.~+/=-]{8,}"
    r"|\beyJ[\w-]{8,}\.[\w-]+\.[\w-]+"  # JWT
    r"|\bgAAAA[\w-]{40,}={0,2}"  # Fernet, our vault
    r"|\b(?:sk|pk|rk|xi|gsk|whsec|rzp_live|rzp_test)[-_][\w-]{12,}"
    r"|\b(?:AIza|ya29\.|xox[abprs]-|gh[pousr]_|AKIA)[\w.-]{10,}"
    r"|\b\d{8,10}:[\w-]{30,}"  # Telegram bot token
    # "my PIN is 4-8-2-9-1-3", in English and Hindi, but not the postal "pin code
    # 560001". Not \b: Python does not count Devanagari vowel signs as letters.
    r"|(?<!\w)(?:pin|otp|passcode|password|cvv|verification code|one[- ]time code"
    r"|पिन|ओटीपी|पासवर्ड|पासकोड)(?!\w)(?!\W*(?:codes?|कोड)(?!\w))"
    r"\D{0,12}?\d(?:[\s.,:/-]{0,3}\d){2,}",
    re.I,
)


#: "token" next to one of these is a number of tokens, a place in a queue, or the
#: deposit that India calls token money.
_COUNTED = frozenset(
    {
        "amount", "count", "number", "no", "total", "usage", "used", "limit", "price", "balance", "money",
        "paid", "deposit", "advance", "booking", "appointment", "visit", "queue", "counter", "clinic",
    }
)
_PLAIN_NUMBER = re.compile(r"\d[\d.,]{0,11}")
#: Where, or beside which, "pin" means the postal code it commonly does in India.
_CAPTURED = frozenset({"captured", "final_values"})
#: Not "state" or "area": a lock has a state too.
_ADDRESS = frozenset({"address", "city", "town", "village", "district", "locality", "street", "landmark"})
_POSTAL = re.compile(r"[1-9]\d{2}\s?\d{3}")


def _words(key: str) -> set[str]:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    return set(re.split(r"[^a-z0-9]+", snake)) - {""}


def _is_secret(key: Any, value: Any, *, postal: bool) -> bool:
    """``postal``: a six-digit ``pin`` here is a postal code. In doubt it is a PIN."""
    if value is None or isinstance(value, bool):
        return False
    words, shown = _words(str(key)), str(value)
    found = words & _SECRET_WORDS
    if words == {"pin", "code"}:
        found = set()  # a postal code, which businesses capture in addresses
    elif found == {"pin"} and postal and _POSTAL.fullmatch(shown):
        found = set()
    elif found == {"token"} and words & _COUNTED and _PLAIN_NUMBER.fullmatch(shown):
        found = set()
    return bool(found or _SECRET_NAMES.search(str(key)))


def scrub(value: Any, *, _inside: str = "") -> Any:
    """``value`` without anything that is, or looks like, a secret."""
    if isinstance(value, dict):
        postal = _inside in _CAPTURED or any(_words(str(key)) & _ADDRESS for key in value)
        return {
            scrub(str(key)): REDACTED
            if _is_secret(key, item, postal=postal)
            else scrub(item, _inside=str(key))
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [scrub(item) for item in value]
    if isinstance(value, str):
        return _SECRET_VALUES.sub(REDACTED, value)
    return value


async def emit(
    session: AsyncSession,
    type: EventType,
    *,
    subject_type: str | None = None,
    subject_id: str | None = None,
    payload: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
    event_uid: str | None = None,
) -> Event:
    """Record an event in the current scope. It is flushed, not committed.

    ``system.*`` events may be emitted only in a system scope, all others only in
    a tenant scope: a system scope does not say whose event it would be.
    ``payload`` must be JSON. ``event_uid`` is for callers that may run twice and
    look the event up first.
    """
    type = EventType(type)
    scope = get_scope()
    workspace_id = scope.workspace_id if isinstance(scope, Scope) else None
    if type.admin_only != (workspace_id is None):
        raise ScopeMissing(f"{type} must be emitted in a {'system' if type.admin_only else 'tenant'} scope")

    clean = json_safe(payload or {})
    scrubbed = scrub(clean)
    if scrubbed != clean:
        # Which field is enough to find the caller; the value must not be logged.
        fields = sorted(k for k in clean if scrubbed.get(k) != clean[k])
        logger.error("%s: a secret was taken out of the event payload %s", type, fields)

    event = Event(
        workspace_id=workspace_id,
        type=type.value,
        subject_type=subject_type,
        subject_id=subject_id,
        payload=scrubbed,
        **({"occurred_at": occurred_at} if occurred_at else {}),
        **({"event_uid": event_uid} if event_uid else {}),
    )
    session.add(event)
    # Now, so that a caller may enter another scope next.
    await session.flush()
    await session.execute(select(func.pg_notify(CHANNEL, f"{workspace_id or ''}:{event.id}")))
    return event


__all__ = ["CHANNEL", "REDACTED", "emit", "scrub"]
