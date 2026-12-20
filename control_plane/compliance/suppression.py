"""Who must not be called: opt-outs, the platform list and the DND register (ARCHITECTURE §6.3).

A phrase on a call proves little ("don't call now, I'm busy"), so only a clear
yes to a direct question stops the whole platform. Everything else stops the
workspace that called, which its user can undo.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import completion, lifecycle
from control_plane.compliance.audit import record_decision
from control_plane.compliance.gate import ReasonCode
from control_plane.compliance.signals import notify
from control_plane.db.models import Call, CallBrief, ComplianceAudit, ConsentRecord, Contact, DncEntry, DndRegistry, PlatformDnc
from control_plane.db.locks import lock_lines
from control_plane.db.session import session_scope
from control_plane.events.types import EventType
from control_plane.leads import followup
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.queries import get_scoped, require_scoped
from control_plane.tenancy.scope import system_scope, with_scope
from core.briefs.contract import TERMINAL_BRIEF_STATUSES, BriefStatus
from core.config.enums import CallDirection, CallStatus, FinalSource
from core.nlp import affirm, optout

logger = logging.getLogger(__name__)

#: ``calls.ended_reason`` and ``call_briefs.failure_reason`` of what an opt-out stopped.
OPTED_OUT = "opted_out"
_E164 = re.compile(r"\+[1-9][0-9]{6,14}")


class NoNumber(ValueError):
    """The call has no phone number to keep from being called."""


async def opt_out(call_id: str, *, confirmed: bool, question: str, reply: str, now: datetime) -> bool:
    """Record what the person on this call wants. True when the whole platform stops calling.

    ``reply`` is what they said right after ``question``. It is judged here: the
    model saying ``confirmed`` is not enough. Runs in the call's scope.
    """
    sure = confirmed and optout.is_question(question) and optout.agrees(reply)
    return await _opt_out(call_id, sure=sure, method="spoken", question=question, reply=reply, now=now)


async def opt_out_by_key(call_id: str, *, key: str, now: datetime) -> None:
    """The call said which key ends all calls, and the person pressed it."""
    offered = f"press {key} to stop all calls to this number"
    await _opt_out(call_id, sure=True, method="keypad", question=offered, reply=key, now=now)


async def _opt_out(call_id: str, *, sure: bool, method: str, question: str, reply: str, now: datetime) -> bool:
    async with session_scope() as session:
        # A dial being decided at this moment is either before this or sees it.
        await lock_lines(session)
        call = await require_scoped(session, Call, call_id, for_update=True)
        phone = call.phone_number or ""
        if call.direction == CallDirection.WEB or not _E164.fullmatch(phone):
            raise NoNumber("this call has no phone number")
        if await _withdrawn_on(session, call_id):
            return True
        if sure:
            await _withdraw(session, call, question, reply, method, now)
        else:
            await _stop_workspace(session, call, now)
        own_brief = call.brief_id
    if not sure:
        await followup.consent_changed(phone, now=now)
        return False
    logger.warning("call %s: opt-out confirmed, nobody calls this number again", call_id)
    # Committed above: whatever happens now, the gate refuses the number.
    await cancel_everywhere(phone, now=now, keep_brief_id=own_brief)
    return True


async def _withdraw(
    session: AsyncSession, call: Call, question: str, reply: str, method: str, now: datetime
) -> None:
    session.add(
        ConsentRecord(
            workspace_id=call.workspace_id, phone=call.phone_number, contact_id=call.contact_id, kind="marketing",
            status="withdrawn", method=method, recorded_at=now,
            evidence={"call_id": call.id, "question": question[:500], "reply": reply[:500]},
        )
    )
    await block_platform(
        session, call.phone_number, source=CONFIRMED, now=now, call_id=call.id, workspace_id=call.workspace_id
    )
    await _audit_opt_out(session, call, now, why="confirmed: nobody on the platform calls this number")
    await notify(
        session, EventType.OPT_OUT_RECORDED, subject_type="call", subject_id=call.id,
        payload={"call_id": call.id, "phone_number": call.phone_number},
    )


async def settle_transcript(call_id: str, *, now: datetime) -> None:
    """Act on what a stored conversation says, if the call did not already.

    The model may never have called the tool, or the call was cut off before the
    question. Runs in the call's scope; repeating it changes nothing.
    """
    async with session_scope() as session:
        call = await get_scoped(session, Call, call_id)
        if call is None or call.direction == CallDirection.WEB or not _E164.fullmatch(call.phone_number or ""):
            return
        turns = [(str(t.get("speaker")), str(t.get("text") or "")) for t in call.transcript or []]
    heard = optout.read(turns)
    if heard.verdict in ("confirmed", "unconfirmed"):
        await opt_out(
            call_id, confirmed=heard.verdict == "confirmed", question=heard.question, reply=heard.reply, now=now
        )


async def _withdrawn_on(session: AsyncSession, call_id: str) -> bool:
    found = await session.execute(
        select(ConsentRecord.id).where(
            ConsentRecord.kind == "marketing",
            ConsentRecord.status == "withdrawn",
            ConsentRecord.evidence["call_id"].astext == call_id,
        )
    )
    return found.scalar_one_or_none() is not None


async def _audit_opt_out(session: AsyncSession, call: Call, now: datetime, *, why: str) -> None:
    await record_decision(
        session, workspace_id=call.workspace_id, kind="opt_out", verdict="block", phone=(call.phone_number or "")[:32],
        purpose=None, reasons=[ReasonCode.ON_DNC], exempt=False,
        checks=[{"check": "opt_out", "result": "block", "why": why}],
        actor="system:opt_out", call_id=call.id, occurred_at=now,
    )


async def _stop_workspace(session: AsyncSession, call: Call, now: datetime) -> None:
    done = await session.execute(
        select(ComplianceAudit.id).where(ComplianceAudit.call_id == call.id, ComplianceAudit.kind == "opt_out")
    )
    if done.first() is not None:
        return  # a late report of an old call must not undo a consent given since
    await _audit_opt_out(session, call, now, why="not confirmed: this workspace does not call the number")
    added = await add_dnc(
        session, workspace_id=call.workspace_id, phone=call.phone_number or "", source="opt_out_unconfirmed",
        call_id=call.id, reason="asked on a call not to be called, without confirming it", now=now,
    )
    if added:
        await notify(
            session, EventType.OPT_OUT_UNCONFIRMED, subject_type="call", subject_id=call.id,
            payload={"call_id": call.id, "phone_number": call.phone_number},
        )


async def add_dnc(
    session: AsyncSession, *, workspace_id: str, phone: str, source: str, now: datetime,
    reason: str | None = None, call_id: str | None = None,
) -> bool:
    """Put a number on one workspace's list. False when it is there already."""
    stmt = (
        insert(DncEntry)
        .values(
            workspace_id=workspace_id, phone=phone, source=source, reason=reason, call_id=call_id,
            created_at=now, updated_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_dnc_workspace_phone")
        .returning(DncEntry.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def allow_again(
    session: AsyncSession, entry: DncEntry, *, method: str, evidence: str, actor: str, now: datetime
) -> None:
    """The person agreed to calls from this workspace after having opted out of them.

    The workspace answers for that: who said so, how and when is kept. Nothing here
    reopens a number that is closed to the whole platform.
    """
    phone = entry.phone
    session.add(
        ConsentRecord(
            workspace_id=entry.workspace_id, phone=phone, kind="marketing", status="granted", method=method,
            recorded_at=now,
            evidence={
                "note": evidence[:500], "by": actor, "opted_out_on_call": entry.call_id,
                "opted_out_at": entry.created_at.isoformat(),
            },
        )
    )
    await record_decision(
        session, workspace_id=entry.workspace_id, kind="opt_in", verdict="allow", phone=phone[:32], purpose=None,
        reasons=[], exempt=False, checks=[{"check": "consent", "result": "pass", "method": method}],
        actor=actor[:80], occurred_at=now,
    )
    await session.delete(entry)


# --------------------------------------------------------------------------- #
#  The platform's list
# --------------------------------------------------------------------------- #


#: Said on a call, and confirmed there.
CONFIRMED = "opt_out_confirmed"


async def block_platform(
    session: AsyncSession, phone: str, *, source: str, now: datetime, call_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    """Only an admin lifts what an admin or the register blocked, so an opt-out does not
    replace such an entry: the caller could take that back (:func:`consent_again`)."""
    values = {
        "source": source, "call_id": call_id, "workspace_id_origin": workspace_id, "created_at": now,
        "cleared_at": None, "cleared_reason": None,
    }
    replaceable = None
    if source == CONFIRMED:
        replaceable = or_(PlatformDnc.source == CONFIRMED, PlatformDnc.cleared_at.is_not(None))
    stmt = insert(PlatformDnc).values(phone=phone, **values)
    await session.flush()
    with system_scope("compliance.platform_dnc"):
        await session.execute(
            stmt.on_conflict_do_update(index_elements=["phone"], set_=values, where=replaceable)
        )


async def clear_platform(session: AsyncSession, phone: str, *, reason: str, now: datetime) -> bool:
    """False when the number was not on the list. The row stays, as a record."""
    await session.flush()
    with system_scope("compliance.platform_dnc"):
        row = (
            await session.execute(
                select(PlatformDnc).where(PlatformDnc.phone == phone, PlatformDnc.cleared_at.is_(None))
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        row.cleared_at, row.cleared_reason = now, reason[:500]
        await session.flush()
    return True


async def consent_again(call_id: str, *, question: str, reply: str, now: datetime) -> bool:
    """The number's owner called us, was asked, and wants calls again (§6.3 step 6).

    Caller ID can be forged. So this lifts only what was said on a call, never an admin's
    block, and the workspace they opted out of stays closed (:func:`allow_again` opens it).
    """
    if not question.strip() or affirm.classify(reply) is not affirm.Answer.YES:
        return False
    async with session_scope() as session:
        await lock_lines(session)
        call = await require_scoped(session, Call, call_id, for_update=True)
        phone = call.phone_number or ""
        if call.direction != CallDirection.INBOUND or not _E164.fullmatch(phone):
            raise NoNumber("only somebody who calls us can take an opt-out back")
        session.add(
            ConsentRecord(
                workspace_id=call.workspace_id, phone=phone, contact_id=call.contact_id, kind="marketing",
                status="granted", method="spoken", recorded_at=now,
                evidence={"call_id": call.id, "question": question[:500], "reply": reply[:500]},
            )
        )
        await session.flush()
        with system_scope("compliance.platform_dnc"):
            listed = await session.get(PlatformDnc, phone, populate_existing=True)
        if listed is None or listed.cleared_at is not None or listed.source != CONFIRMED:
            return True
        await clear_platform(session, phone, reason=f"asked for calls again on call {call.id}", now=now)
        if listed.workspace_id_origin:
            with with_scope(listed.workspace_id_origin):
                await add_dnc(
                    session, workspace_id=listed.workspace_id_origin, phone=phone, source=CONFIRMED,
                    call_id=listed.call_id, reason="opted out on a call of this workspace", now=now,
                )
    return True


async def _stop_leads(phone: str, *, now: datetime) -> None:
    """Whoever this number is a lead of learns it at once, not with the next refused call."""
    with system_scope("compliance.opt_out_leads"):
        async with session_scope() as session:
            found = await session.execute(select(Contact.workspace_id).where(Contact.phone_number == phone).distinct())
            workspaces = list(found.scalars())
    for workspace_id in workspaces:
        with with_scope(workspace_id):
            await followup.consent_changed(phone, now=now)


async def cancel_everywhere(phone: str, *, now: datetime, keep_brief_id: str | None = None) -> int:
    """Cancel every planned call to ``phone``, whoever planned it. Returns how many.

    ``keep_brief_id``: the call this was said on goes on, and ends by itself.
    """
    with system_scope("compliance.opt_out"):
        async with session_scope() as session:
            found = (
                await session.execute(
                    select(CallBrief.id, CallBrief.workspace_id).where(
                        CallBrief.target_phone == phone,
                        CallBrief.status.not_in([str(status) for status in TERMINAL_BRIEF_STATUSES]),
                    )
                )
            ).all()
    cancelled = 0
    for brief_id, workspace_id in found:
        if brief_id == keep_brief_id:
            continue
        try:
            with with_scope(workspace_id):
                cancelled += await _cancel(brief_id, phone, now)
        except Exception:  # noqa: BLE001 - the gate refuses it anyway
            logger.exception("brief %s was not cancelled after an opt-out", brief_id)
    await _stop_leads(phone, now=now)
    return cancelled


async def _cancel(brief_id: str, phone: str, now: datetime) -> bool:
    async with session_scope() as session:
        live = (
            await session.execute(
                select(Call.id).where(Call.brief_id == brief_id, Call.final_source == FinalSource.NONE)
            )
        ).scalars().all()
        calls = [(await lifecycle.lock_call(session, call_id))[0] for call_id in live]
        brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
        if brief is None or BriefStatus(brief.status) in TERMINAL_BRIEF_STATUSES:
            return False
        brief.status, brief.cancelled_at, brief.completed_at = BriefStatus.CANCELLED, now, now
        brief.failure_reason = OPTED_OUT.upper()
        await session.flush()
        await completion.closed(session, brief, now=now)
        for call in calls:
            # One the dialer has taken sees the cancelled brief and stops by itself.
            if call is not None and call.attempt_id is None:
                await lifecycle.finalise(
                    session, call.id, source=FinalSource.RECONCILED, status=CallStatus.CANCELED,
                    ended_reason=OPTED_OUT, now=now,
                )
        await record_decision(
            session, workspace_id=brief.workspace_id, kind="opt_out", verdict="block", phone=phone[:32],
            purpose=None, reasons=[ReasonCode.ON_DNC], exempt=False,
            checks=[{"check": "opt_out", "result": "block", "why": "the person asked for no more calls"}],
            actor="system:opt_out", brief_id=brief_id, occurred_at=now,
        )
    return True


# --------------------------------------------------------------------------- #
#  DND register (NCPR)
# --------------------------------------------------------------------------- #

IMPORT_BATCH = 2_000


@dataclass
class DndImport:
    imported: int = 0
    invalid: int = 0
    removed: int = 0


def _register_number(raw: str) -> str | None:
    """The register lists plain ten-digit Indian numbers."""
    digits = re.sub(r"[\s-]", "", raw)
    if re.fullmatch(r"[0-9]{10}", digits):
        digits = f"+91{digits}"
    elif re.fullmatch(r"91[0-9]{10}", digits):
        digits = f"+{digits}"
    try:
        return normalise_number(digits)
    except TelephonyError:
        return None


async def import_dnd(
    session: AsyncSession, lines: AsyncIterator[str], *, source: str, replace: bool, now: datetime
) -> DndImport:
    """Load ``phone[,preference]`` lines. Needs a system scope; one transaction.

    ``replace``: numbers of earlier NCPR files that are not in this one are
    removed. Not done when nothing valid came in, or an empty file would open
    the whole register.
    """
    done, batch = DndImport(), {}

    async def store() -> None:
        if not batch:
            return
        stmt = insert(DndRegistry).values(
            [{"phone": p, "preference": pref, "source": source, "imported_at": now} for p, pref in batch.items()]
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["phone"],
                set_={name: stmt.excluded[name] for name in ("preference", "source", "imported_at")},
            )
        )
        done.imported += len(batch)
        batch.clear()

    async for line in lines:
        raw, _, preference = line.strip().partition(",")
        if not raw or raw.lower() in ("phone", "number", "phone_number"):
            continue
        phone = _register_number(raw)
        if phone is None:
            done.invalid += 1
            continue
        batch[phone] = preference.strip()[:64] or "fully_blocked"
        if len(batch) >= IMPORT_BATCH:
            await store()
    await store()
    if replace and done.imported:
        removed = await session.execute(
            delete(DndRegistry)
            .where(DndRegistry.source.startswith("ncpr_file:"), DndRegistry.imported_at < now)
            .execution_options(synchronize_session=False)
        )
        done.removed = removed.rowcount
    return done


__all__ = [
    "OPTED_OUT",
    "DndImport",
    "NoNumber",
    "add_dnc",
    "allow_again",
    "block_platform",
    "cancel_everywhere",
    "clear_platform",
    "consent_again",
    "import_dnd",
    "opt_out",
    "settle_transcript",
]
