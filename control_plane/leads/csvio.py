"""Leads from and to a spreadsheet (§11.2 B3)."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Contact, Lead, Workspace
from control_plane.leads import followup, service
from control_plane.leads.schemas import ImportOut, ScoringPolicy
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import LeadStage
from core.utils.clock import system_clock

MAX_BYTES = 5 * 1024 * 1024
COLUMNS = (
    "phone", "name", "stage", "tags", "notes", "score", "temperature", "why", "next_action", "source",
    "interactions", "last_interaction_at", "created_at",
)
_ALIASES = {
    "phone": ("phone", "phone_number", "mobile", "number", "phone number", "mobile number", "contact"),
    "name": ("name", "full name", "customer", "customer name"),
    "stage": ("stage", "status"),
    "tags": ("tags", "tag"),
    "notes": ("notes", "note", "remarks"),
}
#: How a cell starts that a spreadsheet would run.
_FORMULA = re.compile(r"\s*[=+\-@\t\r]")
_NUMBER = re.compile(r"[+-]?\d+(\.\d+)?")
_CHUNK = 500


class BadFile(ValueError):
    """Nothing in the file can be used."""


def _safe(value: Any) -> str:
    text = "" if value is None else str(value)
    return f"'{text}" if _FORMULA.match(text) and not _NUMBER.fullmatch(text) else text


def _unsafe(text: str) -> str:
    """Undo :func:`_safe`, so that an export can be imported again."""
    return text[1:] if text.startswith("'") and _FORMULA.match(text[1:]) else text


def write(rows: Iterable[tuple[Lead, Contact]], *, header: bool) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    if header:
        out.write("\ufeff")  # or Excel garbles Hindi
        writer.writerow(COLUMNS)
    for lead, contact in rows:
        seen = lead.last_interaction_at
        writer.writerow(
            _safe(value)
            for value in (
                contact.phone_number, contact.name, lead.stage, "; ".join(lead.tags or []), lead.notes,
                lead.score, lead.temperature, lead.why, lead.next_action, lead.source, lead.interactions,
                seen.isoformat() if seen else None, lead.created_at.isoformat(),
            )
        )
    return out.getvalue()


async def export(session: AsyncSession, *, demo: bool) -> list[str]:
    """Every lead, in pieces. Complete before anything is sent: no half files."""
    parts: list[str] = []
    after = ""
    while True:
        query = select(Lead, Contact).join(Contact, Contact.id == Lead.contact_id)
        query = query.where(Lead.is_demo.is_(demo), Lead.id > after).order_by(Lead.id).limit(_CHUNK)
        found = [(lead, contact) for lead, contact in await session.execute(query)]
        parts.append(write(found, header=not parts))
        if len(found) < _CHUNK:
            return parts
        after = found[-1][0].id
        session.expunge_all()


def _phone(raw: str) -> str:
    """E.164. ``1.2E+11`` would pass for a number after its punctuation is gone."""
    if re.search(r"\d[eE]\+?\d", raw):
        raise ValueError("the spreadsheet shortened this number; format the column as text")
    try:
        return normalise_number(raw)
    except TelephonyError as exc:
        raise ValueError(str(exc)) from None


def read(raw: bytes, *, max_rows: int) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """``({phone: row}, rejected)``. The last row of a number wins."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    if "\0" in text:
        raise BadFile("this is not a CSV file")
    reader = csv.DictReader(io.StringIO(text))
    try:
        headers = {(name or "").strip().lower(): name for name in reader.fieldnames or []}
        columns = {
            field: next((headers[alias] for alias in aliases if alias in headers), None)
            for field, aliases in _ALIASES.items()
        }
        if columns["phone"] is None:
            raise BadFile("no phone column found; the first row must name the columns, one of them phone")

        rows: dict[str, dict[str, Any]] = {}
        rejected: list[dict[str, Any]] = []
        for count, row in enumerate(reader, start=1):
            if count > max_rows:
                raise BadFile(f"too many rows; the limit is {max_rows}")
            cells = {
                field: _unsafe((row.get(column) or "").strip()) if column else ""
                for field, column in columns.items()
            }
            if not any(cells.values()):
                continue
            try:
                rows[_phone(cells["phone"])] = _parsed(cells)
            except ValueError as exc:
                # The line of the file, as the spreadsheet numbers it.
                rejected.append({"row": count + 1, "error": str(exc)})
    except csv.Error as exc:
        raise BadFile(f"the CSV cannot be read: {exc}") from None
    return rows, rejected


def _parsed(cells: dict[str, str]) -> dict[str, Any]:
    stage = cells["stage"].lower()
    if stage and stage not in set(LeadStage):
        raise ValueError(f"unknown stage '{cells['stage'][:40]}'; use one of {', '.join(LeadStage)}")
    tags = [t.strip()[:64] for t in re.split(r"[;,|]", cells["tags"])]
    return {
        "name": cells["name"][:255],
        "stage": LeadStage(stage) if stage else None,
        "tags": [t for t in dict.fromkeys(tags) if t],
        "notes": cells["notes"][:10_000],
    }


async def store(
    session: AsyncSession, rows: dict[str, dict[str, Any]], rejected: list[dict[str, Any]], policy: ScoringPolicy
) -> tuple[ImportOut, list[str]]:
    """Create or update the leads. Empty cells change nothing. Also returns those that
    were moved to another stage: ``followup.sweep()`` them after the commit."""
    workspace_id, now = require_tenant_scope().workspace_id, system_clock.now()
    workspace = await session.get(Workspace, workspace_id)
    new: set[str] = set()
    contacts: dict[str, Contact] = {}
    phones = sorted(rows)
    for start in range(0, len(phones), _CHUNK):
        chunk = phones[start : start + _CHUNK]
        await session.execute(
            pg_insert(Contact)
            .values(
                [
                    {"workspace_id": workspace_id, "phone_number": p, "name": rows[p]["name"] or None,
                     "source": "import"}
                    for p in chunk
                ]
            )
            .on_conflict_do_nothing()
        )
        found = (await session.execute(select(Contact).where(Contact.phone_number.in_(chunk)))).scalars().all()
        contacts |= {contact.id: contact for contact in found}
        made = await session.execute(
            pg_insert(Lead)
            .values(
                [
                    {"workspace_id": workspace_id, "contact_id": contact.id, "source": "import",
                     "assigned_user_id": workspace.owner_user_id if workspace else None}
                    for contact in found
                ]
            )
            .on_conflict_do_nothing(constraint="uq_lead_contact")
            .returning(Lead.id)
        )
        new |= set(made.scalars())

    # All at once and by id, the order in which changed weights lock them too.
    leads = (
        await session.execute(
            select(Lead)
            .where(Lead.contact_id.in_(contacts), Lead.is_demo.is_(False))
            .order_by(Lead.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    moved = []
    for lead in leads:
        contact = contacts[lead.contact_id]
        row = rows[contact.phone_number]
        if row["name"] and not contact.name:
            contact.name = row["name"]
        if row["tags"]:
            lead.tags = list(dict.fromkeys([*(lead.tags or []), *row["tags"]]))[:20]
        if row["notes"]:
            lead.notes = row["notes"]
        if row["stage"] and service.set_stage(lead, row["stage"], now=now):
            await service.stage_changed(session, lead, policy, announce=False)
            await followup.review(session, lead, now=now)
            moved.append(lead.id)
    created = len(new)
    return ImportOut(created=created, updated=len(leads) - created, rejected=rejected), moved
