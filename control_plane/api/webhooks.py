"""Webhook endpoints, their deliveries, and the event log (ARCHITECTURE §8, §12)."""

from __future__ import annotations

import ipaddress
import secrets
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.crypto import VaultError, decrypt, encrypt, mask
from control_plane.db.models import Event, WebhookDelivery, WebhookSubscription
from control_plane.db.session import get_session
from control_plane.events import dispatcher, webhooks
from control_plane.events.types import SUBSCRIBABLE, EventType
from control_plane.scheduler.features import subscribable
from control_plane.security import ratelimit
from control_plane.services.live_events import event_view
from control_plane.tenancy.queries import NotFound, require_scoped, tenant_key
from core.utils.clock import system_clock
from core.utils.outbound import UnsafeURL, check_url, is_public

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
events_router = APIRouter(prefix="/events", tags=["events"])
admin_router = APIRouter(prefix="/events", tags=["admin"])

_BIGINT = 2**63 - 1


def _check_url(value: str) -> str:
    """What can be said without DNS. The rest is checked on every delivery."""
    try:
        host = check_url(value).host.strip("[]")
    except UnsafeURL as exc:
        raise ValueError(str(exc)) from None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value.strip()
    if not is_public(host):
        raise ValueError("The URL must point to a public internet address.")
    return value.strip()


def _check_types(value: list[str]) -> list[str]:
    if unknown := sorted(set(value) - SUBSCRIBABLE):
        raise ValueError(f"unknown event types: {', '.join(unknown)[:200]}")
    return sorted(set(value))


class WebhookCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    description: str = Field("", max_length=255)
    #: Event types, families such as ``call.*``, or ``*``.
    event_types: list[str] = Field(min_length=1, max_length=100)

    _url = field_validator("url")(_check_url)
    _types = field_validator("event_types")(_check_types)


class WebhookUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    description: str | None = Field(None, max_length=255)
    event_types: list[str] | None = Field(None, min_length=1, max_length=100)
    is_active: bool | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return None if value is None else _check_url(value)

    @field_validator("event_types")
    @classmethod
    def _types(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _check_types(value)


class WebhookOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    url: str
    description: str
    event_types: list[str]
    #: The end of the signing secret, to tell two apart.
    secret_hint: str
    is_active: bool
    consecutive_failures: int
    disabled_at: datetime | None
    disabled_reason: str | None
    created_at: datetime


class WebhookCreated(WebhookOut):
    #: Shown this once. Checks ``X-Voxa-Signature``.
    secret: str


class DeliveryOut(BaseModel):
    id: int
    event_uid: str
    event_type: str
    #: pending / delivered / dead.
    status: str
    attempts: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None
    created_at: datetime


class DeliveryPage(BaseModel):
    items: list[DeliveryOut]
    total: int
    limit: int
    offset: int


class TestResult(BaseModel):
    ok: bool
    status_code: int | None
    error: str | None


class EventPage(BaseModel):
    items: list[dict[str, Any]]
    #: Pass as ``before`` for older events; null at the end.
    next_before: int | None


# --------------------------------------------------------------------------- #
#  Endpoints
# --------------------------------------------------------------------------- #


@router.get("", response_model=list[WebhookOut])
async def list_webhooks(session: AsyncSession = Depends(get_session)) -> list[WebhookSubscription]:
    rows = await session.execute(select(WebhookSubscription).order_by(WebhookSubscription.created_at))
    return list(rows.scalars())


@router.post("", response_model=WebhookCreated, status_code=status.HTTP_201_CREATED)
async def create_webhook(
    payload: WebhookCreate, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Add an endpoint. The answer holds its signing secret, which is not shown again."""
    # One at a time, or parallel requests would each count nine.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(tenant_key("webhooks"), 0)))
    )
    count = (await session.execute(select(func.count(WebhookSubscription.id)))).scalar_one()
    if count >= webhooks.MAX_PER_WORKSPACE:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You can have {webhooks.MAX_PER_WORKSPACE} webhooks. Delete one first."
        )
    secret = f"whsec_{secrets.token_urlsafe(32)}"
    row = WebhookSubscription(
        url=payload.url,
        description=payload.description,
        event_types=payload.event_types,
        secret_ciphertext=encrypt(secret),
        secret_hint=mask(secret),
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return {**WebhookOut.model_validate(row).model_dump(), "secret": secret}


@router.get("/event-types", response_model=list[str])
async def list_event_types() -> list[str]:
    """What there is to subscribe to."""
    return subscribable()


@router.get("/{webhook_id}", response_model=WebhookOut)
async def get_webhook(webhook_id: str, session: AsyncSession = Depends(get_session)) -> WebhookSubscription:
    return await require_scoped(session, WebhookSubscription, webhook_id)


@router.patch("/{webhook_id}", response_model=WebhookOut)
async def update_webhook(
    webhook_id: str, payload: WebhookUpdate, session: AsyncSession = Depends(get_session)
) -> WebhookSubscription:
    row = await require_scoped(session, WebhookSubscription, webhook_id, for_update=True)
    for name, value in payload.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(row, name, value)
    if payload.is_active:
        row.consecutive_failures = row.consecutive_slow = 0
        row.disabled_at = row.disabled_reason = row.trouble_since = None
    await session.flush()
    await session.refresh(row)
    return row


@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_webhook(webhook_id: str, session: AsyncSession = Depends(get_session)) -> None:
    """Deletes its deliveries as well. The events stay."""
    await session.delete(await require_scoped(session, WebhookSubscription, webhook_id))


@router.post("/{webhook_id}/test", response_model=TestResult)
async def test_webhook(
    webhook_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> webhooks.Result:
    """Send one signed ``webhook.test`` event now. It is not stored or retried."""
    row = await require_scoped(session, WebhookSubscription, webhook_id)
    now = system_clock.now()
    if not await ratelimit.hit(
        session, f"webhook_test:{scope.workspace_id}", limit=webhooks.TESTS_PER_HOUR,
        window_s=ratelimit.HOUR_S, now=now,
    ):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many tests. Please try again in an hour.")
    try:
        url, secret = row.url, decrypt(row.secret_ciphertext)
    except VaultError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The signing secret cannot be read. Delete the webhook and add it again."
        ) from exc
    await session.commit()  # hold no connection while a stranger's server thinks
    uid = str(uuid.uuid4())
    body = webhooks.build_body(
        event_uid=uid, type="webhook.test", occurred_at=now, subject_type="webhook",
        subject_id=webhook_id, data={"message": "This is a test from Voxa."},
    )
    return await webhooks.send(
        url, secret, body, event_uid=uid, event_type="webhook.test", attempt=1, delivery="test", now=now
    )


# --------------------------------------------------------------------------- #
#  Deliveries
# --------------------------------------------------------------------------- #


def _delivery(row: WebhookDelivery, event: Event) -> dict[str, Any]:
    return {
        "id": row.id, "event_uid": event.event_uid, "event_type": event.type, "status": row.status,
        "attempts": row.attempts, "next_attempt_at": row.next_attempt_at,
        "last_status_code": row.last_status_code, "last_error": row.last_error,
        "delivered_at": row.delivered_at, "created_at": row.created_at,
    }


@router.get("/{webhook_id}/deliveries", response_model=DeliveryPage)
async def list_deliveries(
    webhook_id: str,
    delivery_status: str | None = Query(None, alias="status", pattern="^(pending|delivered|dead)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    await require_scoped(session, WebhookSubscription, webhook_id)
    filters = [WebhookDelivery.subscription_id == webhook_id]
    if delivery_status:
        filters.append(WebhookDelivery.status == delivery_status)
    total = (await session.execute(select(func.count(WebhookDelivery.id)).where(*filters))).scalar_one()
    rows = await session.execute(
        select(WebhookDelivery, Event)
        .join(Event, Event.id == WebhookDelivery.event_id)
        .where(*filters)
        .order_by(WebhookDelivery.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return {"items": [_delivery(*row) for row in rows], "total": total, "limit": limit, "offset": offset}


@router.post("/deliveries/{delivery_id}/redeliver", response_model=DeliveryOut)
async def redeliver(delivery_id: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Send a finished delivery once more. The event id stays the same."""
    if not delivery_id.isdecimal() or int(delivery_id) > _BIGINT:
        raise NotFound(f"webhookdelivery {delivery_id} not found")
    row = await require_scoped(session, WebhookDelivery, int(delivery_id), for_update=True)
    try:
        await webhooks.redeliver(session, row, now=system_clock.now())
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await session.flush()
    event = (await session.execute(select(Event).where(Event.id == row.event_id))).scalar_one()
    return _delivery(row, event)


# --------------------------------------------------------------------------- #
#  Events
# --------------------------------------------------------------------------- #


async def _events(
    session: AsyncSession, *filters: Any, before: int | None, after: int | None, limit: int
) -> dict[str, Any]:
    query = select(Event).where(*filters)
    if before is not None:
        query = query.where(Event.id < before)
    if after is not None:
        query = query.where(await _since(session, after))
    rows = (await session.execute(query.order_by(Event.id.desc()).limit(limit))).scalars().all()
    return {
        "items": [event_view(row) for row in rows],
        "next_before": rows[-1].id if len(rows) == limit else None,
    }


class DeadEvent(BaseModel):
    """Without its payload: that is the tenant's."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    workspace_id: str | None
    type: str
    occurred_at: datetime
    dead_at: datetime
    #: The kind of error, never its message.
    dispatch_error: str | None


class Replayed(BaseModel):
    #: False: it was not dead, so nothing changed.
    replayed: bool


@admin_router.get("/dead", response_model=list[DeadEvent])
async def list_dead_events() -> Sequence[Event]:
    """Events that could not be dispatched and were given up, newest first."""
    return await dispatcher.dead_events()


@admin_router.post("/{event_id}/replay", response_model=Replayed)
async def replay_event(
    event_id: int = Path(ge=1, le=_BIGINT), session: AsyncSession = Depends(get_session)
) -> Replayed:
    """Dispatch a dead event after all. Doing it twice sends nothing twice."""
    if (await session.execute(select(Event.id).where(Event.id == event_id))).first() is None:
        raise NotFound(f"event {event_id} not found")
    return Replayed(replayed=await dispatcher.replay([event_id]) == 1)


async def _since(session: AsyncSession, after: int) -> ColumnElement[bool]:
    """What a reader who has seen event ``after`` may have missed.

    An event gets its id when it is written and can be read only once that
    transaction commits, so a lower id may appear later. Whatever was still
    hidden then was written by a transaction no older than ``tx_floor``.
    """
    newer = Event.id > after
    seen = (
        await session.execute(select(Event.tx, Event.tx_floor).where(Event.id == after))
    ).one_or_none()
    if seen is None:  # deleted by now
        return newer
    return or_(newer, and_(Event.tx >= seen.tx_floor, Event.tx != seen.tx))


@events_router.get("", response_model=EventPage)
async def list_events(
    event_type: str | None = Query(None, alias="type", description="A type, or a family such as call.*"),
    subject_id: str | None = None,
    before: int | None = Query(None, ge=0, le=_BIGINT),
    after: int | None = Query(
        None, ge=0, le=_BIGINT, description="The last event you have. May repeat some; tell them by event_uid"
    ),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Newest first: everything that happened in the workspace."""
    filters = []
    if event_type and event_type.endswith(".*"):
        family = event_type[:-2]
        filters.append(Event.type.in_([t.value for t in EventType if t.family == family]))
    elif event_type:
        filters.append(Event.type == event_type)
    if subject_id:
        filters.append(Event.subject_id == subject_id)
    return await _events(session, *filters, before=before, after=after, limit=limit)


@admin_router.get("", response_model=EventPage)
async def list_system_events(
    before: int | None = Query(None, ge=0, le=_BIGINT),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """``system.*`` events, such as jobs that were given up. No workspace's own events."""
    return await _events(session, Event.workspace_id.is_(None), before=before, after=None, limit=limit)

