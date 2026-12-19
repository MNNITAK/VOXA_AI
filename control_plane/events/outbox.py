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
    # "my PIN is 482913", but not the postal "pin code 560001".
    r"|\b(?:pin|otp|passcode|password|cvv)\b(?!\W*codes?\b)\D{0,12}\d{3,8}\b",
    re.I,
)


def _is_secret_name(key: str) -> bool:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    if words == "pin_code":
        return False  # an Indian postal code, which businesses capture in addresses
    return bool(_SECRET_WORDS & set(re.split(r"[^a-z0-9]+", words)) or _SECRET_NAMES.search(key))


def _is_secret(key: Any, value: Any) -> bool:
    return value is not None and not isinstance(value, bool) and _is_secret_name(str(key))


def scrub(value: Any) -> Any:
    """``value`` without anything that is, or looks like, a secret."""
    if isinstance(value, dict):
        return {
            scrub(str(key)): REDACTED if _is_secret(key, item) else scrub(item)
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
