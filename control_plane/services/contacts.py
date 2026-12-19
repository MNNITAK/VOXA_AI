"""The CRM's write path.

A phone system knows exactly one thing about a caller at the moment the call
arrives: their number. So that is the identity key, and every other attribute -
name, email, the fields the agent captured - accretes onto it over time.

Two rules keep this honest and are worth stating because both have bitten
similar systems:

* **Never overwrite a known value with a guess.** A caller who mumbles their
  name on call three should not clobber the spelling they gave on call one.
  :func:`apply_captures` fills blanks and appends history; it does not replace.
* **Resolution must be idempotent under concurrency.** Two calls to the same
  number can land at once, and ``(workspace_id, phone_number)`` is unique, so
  the insert races. :func:`resolve` handles the collision rather than 500ing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, Contact, Workspace
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.queries import get_scoped
from core.config.enums import ContactStage

logger = logging.getLogger(__name__)

#: Attributes a call may fill in on a contact, in the order we trust them.
#: ``fields`` is handled separately because it is schema-driven.
_IDENTITY_KEYS = ("name", "email", "company")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def prompt_variables(contact: Contact) -> dict[str, Any]:
    """What the CRM knows about this person, as (uncoerced) prompt variables."""
    known: dict[str, Any] = {
        key: value for key in _IDENTITY_KEYS if (value := getattr(contact, key))
    }
    if isinstance(contact.fields, dict):
        known.update({k: v for k, v in contact.fields.items() if v not in (None, "")})
    return known


async def call_timezone(
    session: AsyncSession, workspace_id: str, contact: Contact | None = None
) -> dict[str, str]:
    """``{"timezone": ...}`` for a call's metadata: the recipient's zone, else the
    workspace's; empty when neither is known (the worker then uses its default)."""
    zone = contact.timezone if contact else None
    if not zone:
        workspace = await session.get(Workspace, workspace_id)
        zone = workspace.timezone if workspace else None
    return {"timezone": zone} if zone else {}


async def resolve(
    session: AsyncSession,
    phone_number: str,
    *,
    workspace_id: str,
    source: str = "",
    name: str | None = None,
) -> Contact:
    """Find the contact for this number, or create it.

    Numbers are normalised first so ``+91 98765 43210`` from a CSV and
    ``+919876543210`` from caller ID resolve to the same person - without this
    every inbound call from a known contact would mint a duplicate.
    """
    try:
        number = normalise_number(phone_number)
    except TelephonyError:
        # Caller ID is occasionally withheld or malformed. Keep the raw value
        # so the call still has a subject rather than dropping it on the floor.
        number = (phone_number or "").strip() or "unknown"

    existing = (
        await session.execute(
            select(Contact).where(
                Contact.workspace_id == workspace_id, Contact.phone_number == number
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        if name and not existing.name:
            existing.name = name
        return existing

    contact = Contact(
        workspace_id=workspace_id,
        phone_number=number,
        name=name,
        source=source,
        stage=ContactStage.NEW,
        first_seen_at=_now(),
    )
    try:
        # A savepoint, so losing the race undoes this insert and not the rest of
        # the caller's transaction.
        async with session.begin_nested():
            session.add(contact)
    except IntegrityError:
        # Another request created it between the select and the insert.
        return (
            await session.execute(
                select(Contact).where(
                    Contact.workspace_id == workspace_id, Contact.phone_number == number
                )
            )
        ).scalar_one()

    logger.info("contact created %s (%s)", number, contact.id)
    return contact


async def attach_to_call(
    session: AsyncSession,
    call: Call,
    *,
    source: str = "",
    name: str | None = None,
) -> Contact | None:
    """Link a call to its contact, creating the contact if needed. A verification
    call has none: the user only says that the number is theirs."""
    if not call.phone_number or call.redacted:
        return None

    contact = await resolve(
        session,
        call.phone_number,
        workspace_id=call.workspace_id,
        source=source,
        name=name,
    )
    call.contact_id = contact.id
    return contact


async def record_call_result(
    session: AsyncSession,
    call: Call,
    *,
    captures: dict[str, Any] | None = None,
    follow_up: str = "",
    next_action_at: datetime | None = None,
    promote: dict[str, str] | None = None,
    count: bool = True,
) -> Contact | None:
    """Fold a finished call into its contact.

    Called at finalise, and again with ``count=False`` when a better record of
    the same call arrives (a late report, the analysis). This is what turns a pile of call records into a
    CRM: the contact's stage, last-contacted time and captured fields all move
    here, so the timeline view needs no aggregation at read time.
    """
    if not call.contact_id:
        return None

    # Locked: two calls to one person can end together.
    contact = await get_scoped(session, Contact, call.contact_id, for_update=True)
    if contact is None:
        return None

    if count:
        contact.call_count += 1
        contact.last_call_id = call.id
    ended_at = call.ended_at or _now()
    if contact.last_contacted_at is None or ended_at > contact.last_contacted_at:
        contact.last_contacted_at = ended_at

    if captures:
        apply_captures(contact, captures, promote=promote)

    if follow_up:
        contact.next_action = follow_up
        contact.next_action_at = next_action_at

    _advance_stage(contact, call)
    return contact


def apply_captures(
    contact: Contact,
    captures: dict[str, Any],
    *,
    promote: dict[str, str] | None = None,
) -> None:
    """Merge captured values into the contact.

    Identity attributes are promoted to real columns so they are queryable;
    everything else lands in ``fields``. ``promote`` carries the agent's
    ``capture_fields[].maps_to`` declarations, which is how a dental agent's
    ``patient_name`` becomes the contact's ``name`` without the CRM needing to
    know anything about dentistry.

    Existing values win - see the module docstring for why.
    """
    fields = dict(contact.fields or {})
    mapping = {**{k: k for k in _IDENTITY_KEYS}, **(promote or {})}

    for key, value in captures.items():
        if value in (None, "", [], {}):
            continue

        target = mapping.get(key)
        if target in _IDENTITY_KEYS:
            if not getattr(contact, target, None):
                setattr(contact, target, str(value)[:255])
            # Keep it in `fields` too when the source key differs, so the CRM
            # can still show "Patient name" under its own label.
            if key == target:
                continue

        # A later call correcting an earlier answer is normal; a later call
        # repeating it is not a change. Only write when it actually differs.
        if fields.get(key) != value:
            fields[key] = value

    contact.fields = fields


def _advance_stage(contact: Contact, call: Call) -> None:
    """Move the contact along the pipeline based on how the call went.

    Deliberately one-directional apart from the explicit opt-out: an agent
    should never quietly demote a contact a human has already qualified.
    """
    from core.config.enums import CallOutcome

    if call.outcome == CallOutcome.NOT_INTERESTED:
        contact.move_to(ContactStage.LOST)
        return

    ranked = (
        ContactStage.NEW,
        ContactStage.CONTACTED,
        ContactStage.QUALIFIED,
        ContactStage.BOOKED,
        ContactStage.WON,
    )
    target = {
        CallOutcome.GOAL_ACHIEVED: ContactStage.BOOKED,
        CallOutcome.CALLBACK_REQUESTED: ContactStage.CONTACTED,
        CallOutcome.TRANSFERRED_TO_HUMAN: ContactStage.QUALIFIED,
        CallOutcome.PARTIAL: ContactStage.CONTACTED,
    }.get(call.outcome, ContactStage.CONTACTED)  # type: ignore[arg-type]

    if contact.stage in (ContactStage.LOST, ContactStage.DO_NOT_CALL):
        return
    try:
        if ranked.index(target) > ranked.index(contact.stage):  # type: ignore[arg-type]
            contact.stage = target
    except ValueError:
        contact.stage = target


async def backfill_from_calls(
    session: AsyncSession, *, workspace_id: str
) -> int:
    """Create contacts for calls that predate the CRM.

    Idempotent - only touches calls with no ``contact_id``. Runs once at boot
    so an existing install gains a populated CRM rather than an empty one.
    """
    rows = (
        await session.execute(
            select(Call)
            .where(
                Call.contact_id.is_(None),
                Call.phone_number.isnot(None),
                Call.workspace_id == workspace_id,
            )
            .order_by(Call.created_at)
        )
    ).scalars().all()

    if not rows:
        return 0

    linked = 0
    for call in rows:
        contact = await attach_to_call(session, call, source="backfill")
        if contact is None:
            continue
        linked += 1
        # Rebuild the rollup from the call itself rather than incrementing,
        # so re-running cannot inflate the counts.
        if call.extracted:
            apply_captures(contact, {k: v for k, v in call.extracted.items() if k != "follow_up"})
        # These calls really happened and really had outcomes; leaving every
        # historic contact at NEW would misrepresent the pipeline on day one.
        _advance_stage(contact, call)

    await session.flush()
    await _recount(session, workspace_id)
    logger.info("backfill: linked %d calls to contacts", linked)
    return linked


async def _recount(session: AsyncSession, workspace_id: str) -> None:
    """Recompute call_count / last_contacted_at from the calls table."""
    rows = (
        await session.execute(
            select(
                Call.contact_id,
                func.count(Call.id),
                func.max(Call.ended_at),
            )
            .where(Call.contact_id.isnot(None), Call.workspace_id == workspace_id)
            .group_by(Call.contact_id)
        )
    ).all()

    for contact_id, count, last_at in rows:
        contact = await get_scoped(session, Contact, contact_id)
        if contact is not None:
            contact.call_count = int(count or 0)
            contact.last_contacted_at = last_at or contact.last_contacted_at
