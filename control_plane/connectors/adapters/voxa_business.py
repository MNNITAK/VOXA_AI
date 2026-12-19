"""Tools of a business agent that need no outside service (ARCHITECTURE §7.4, §11.2). B1's file.

Appointments are in ``gcal``, payment links in ``razorpay``: both need an account.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.db.models import Call, Task
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.knowledge.search import search
from control_plane.tenancy.queries import get_scoped

_QUESTION = {"type": "string", "minLength": 1, "maxLength": 500}
#: Passages per answer. More would be cut off by the executor.
PASSAGES = 3
#: Promises one call can make. A model that loops must not bury the owner in tasks.
CALLBACKS_PER_CALL = 5

TITLE = "Call back: "
#: Ours, so it is not marked as data from outside.
NO_ANSWER = (
    "The documents of the business do not answer this. Do not guess and do not give a similar fact instead. "
    "Tell the caller that you will confirm it and call back, and if they agree, note the call back."
)
NOTED = "Noted for the team. Tell the caller that somebody will call back with the answer. Promise no time."
NO_NUMBER = " There is no phone number on this call: ask for theirs, then note the call back again with it."


class SearchKnowledge(ConnectorTool):
    """Without a good passage the answer is to offer :class:`RequestCallback`, never a guess."""

    name = "knowledge.search"
    description = (
        "Look up facts about the business in its own documents: fees, prices, dates, timings, rules, services. "
        "Use it whenever the caller asks for such a fact that is not already in your instructions. "
        "Answer only from the result, and say amounts, dates and times exactly as it has them. "
        "If the result does not hold the answer to this very question, do not guess: offer a call back."
    )
    tier = RiskTier.READ
    personal = False
    parameters = {
        "type": "object",
        "properties": {
            "question": {**_QUESTION, "description": "What the caller wants to know, in their own language."},
            "question_in_english": {**_QUESTION, "description": "The same question in English, numbers as digits."},
        },
        "required": ["question"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        async with session_scope() as session:
            call = await get_scoped(session, Call, ctx.call_id) if ctx.call_id else None
        english = args.get("question_in_english")
        found = await search(
            args["question"], agent_id=call.agent_id if call else None, limit=PASSAGES,
            also=[english] if english else (),
        )
        if not found.grounded:
            return ToolResult(ok=False, content=NO_ANSWER, error="no_answer")
        parts = []
        for passage in found.passages:
            where = " - ".join(filter(None, (passage.source_title, passage.heading)))
            parts.append(f"[{where}]\n{passage.text}")
        return ToolResult(ok=True, content="\n\n".join(parts))


class RequestCallback(ConnectorTool):
    """Emits ``callback.requested`` and makes a task for the owner. Calls nobody."""

    name = "callback.request"
    description = (
        "Note that the business must get back to this caller with an answer you do not have. "
        "Use it after the caller agrees to a call back."
    )
    tier = RiskTier.DRAFT
    personal = False
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            "question": {**_QUESTION, "description": "What they want to know, with every detail they gave."},
            "phone_number": {
                "type": "string", "maxLength": 20, "description": "Only if they gave another number to call."
            },
        },
        "required": ["question"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        question = " ".join(args["question"].split())
        given = re.sub(r"[^\d+]", "", args.get("phone_number") or "")
        phone = given if len(given) >= 8 else ctx.counterpart_phone
        async with session_scope() as session:
            # The lock makes two requests of one call wait for each other.
            call = await get_scoped(session, Call, ctx.call_id, for_update=True) if ctx.call_id else None
            if call is None or ctx.user_id is None:
                return ToolResult(ok=False, content="This cannot be noted here.", error="no_call")
            title = f"{TITLE}{question}"[:500]
            notes = f"Phone: {phone}" if phone else "The caller gave no phone number."
            tasks = await session.execute(
                select(Task).where(Task.workspace_id == ctx.workspace_id, Task.call_id == call.id)
            )
            made = [task for task in tasks.scalars() if task.title.startswith(TITLE)]
            same = next((task for task in made if task.title == title), None)
            if same is not None:
                if phone:
                    same.notes = notes
            elif len(made) < CALLBACKS_PER_CALL:
                task = Task(
                    workspace_id=ctx.workspace_id, user_id=ctx.user_id, title=title, notes=notes,
                    source="call", call_id=call.id,
                )
                session.add(task)
                await session.flush()
                await emit(
                    session, EventType.TASK_CREATED, subject_type="task", subject_id=task.id,
                    payload={"task_id": task.id, "title": title, "due_at": None},
                )
                await emit(
                    session, EventType.CALLBACK_REQUESTED, subject_type="call", subject_id=call.id,
                    payload={
                        "question": question, "call_id": call.id, "contact_id": call.contact_id, "task_id": task.id,
                    },
                )
        return ToolResult(ok=True, content=NOTED if phone else NOTED + NO_NUMBER)


class VoxaBusiness(Connector):
    id = "voxa_business"
    name = "Voxa business tools"
    auth_kind = "none"
    internal = True

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [SearchKnowledge(), RequestCallback()]
