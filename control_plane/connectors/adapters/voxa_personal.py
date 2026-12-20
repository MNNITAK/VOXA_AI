"""The assistant's own tools: notes, tasks, reminders (ARCHITECTURE §7.4, §11.1 P3). P3's file.

They go through the same executor as any connector, so the principal, the PIN, the
read-back and the audit are the same too.

Times arrive in the caller's own words. Code reads them, says them back in full
(finding 19), and reads them again from the moment of that question, so a yes
after midnight still means the day that was said.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.base import CallFacts, Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.schema import InvalidArguments
from control_plane.db.models import Call, PendingConfirmation, UserProfile
from control_plane.db.session import session_scope
from control_plane.personal import notes, tasks
from control_plane.personal.schemas import NoteCreate, TaskCreate
from core.config.settings import get_settings
from core.config.tool_names import ToolNameMap
from core.nlp.affirm import repeats
from core.nlp.heard import heard_time, was_said
from core.nlp.timeparse import ParsedTime, parse_time, spoken, spoken_rule

if TYPE_CHECKING:
    # Imported where it is used: a reminder is a brief, and compiling a brief needs the connectors.
    from control_plane.personal import reminders

_TEXT = {"type": "string", "minLength": 1, "maxLength": 1000}
_TITLE = {**_TEXT, "maxLength": 200}
_WHEN = {
    "type": "string", "minLength": 1, "maxLength": 200,
    "description": "The caller's own words for the time, unchanged.",
}
_NOBODY = ToolResult(ok=False, content="This works only for the owner of the assistant.", error="no_user")


async def _facts(session: AsyncSession, ctx: ConnectorContext) -> CallFacts:
    """What the read-back was made from, with the moment it was made.

    Only for what its times mean. When it had been heard is the worker's to say
    (``waited_s``, ``confirmations.too_late``).
    """
    from control_plane.connectors.executor import call_facts

    if ctx.call_id is None:  # an overnight list
        zone = await session.scalar(select(UserProfile.timezone).where(UserProfile.user_id == ctx.user_id))
        return CallFacts(ctx.clock.now(), zone or get_settings().default_timezone, "en")
    call = (await session.execute(select(Call).where(Call.id == ctx.call_id))).scalar_one()
    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == ctx.user_id))
    ).scalar_one_or_none()
    now = ctx.clock.now()
    if ctx.action_id:
        asked = select(PendingConfirmation.created_at).where(PendingConfirmation.id == ctx.action_id)
        now = (await session.execute(asked)).scalar_one()
    return call_facts(call, now, profile)


def _parse(words: str, facts: CallFacts) -> ParsedTime | None:
    """A settled time, or words as they were sent before there were any."""
    at, _, rule = words.partition("|")
    try:
        return ParsedTime(datetime.fromisoformat(at).astimezone(ZoneInfo(facts.timezone)), rule or None)
    except ValueError:
        return parse_time(words, now=facts.now, timezone=facts.timezone)


def _settled(time: ParsedTime) -> str:
    """One moment, so that nothing is read a second time after the yes."""
    return f"{time.at.isoformat()}|{time.recurrence or ''}"


_WHAT_TIME = (
    "Nothing was set: the caller did not say this time, or said more than one. Ask them only: \"What time?\" "
    "Then call this again with the words of their answer."
)


def _heard(words: str, facts: CallFacts) -> ParsedTime | None:
    return heard_time(words, facts.heard, now=facts.now, timezone=facts.timezone)


def _say(time: ParsedTime, language: str) -> str:
    """``Friday, 18 December, 7:00 am``, and how often."""
    at = spoken(time.at, language=language)
    if not time.recurrence:
        return at
    often = spoken_rule(time.recurrence, language=language)
    return f"{often}, pehli baar {at}" if _hindi(language) else f"{often}, first on {at}"


def _hindi(language: str) -> bool:
    return language.lower().startswith("hi")


def _unclear(words: str, time: ParsedTime | None, facts: CallFacts) -> str | None:
    """What to ask when the caller has not said one clear time to come."""
    if time is None:
        if parse_time(words, now=facts.now, timezone=facts.timezone) is not None:
            return _WHAT_TIME
        return (
            "Nothing was set: the time was not understood, or two were said, or it has passed. Ask them only: \"What "
            "time?\" Then call this again with the words of their answer. It can repeat at most daily."
        )
    if time.ambiguous:
        return (
            f"Nothing was set: the time is not clear. It could mean {_say(time, facts.language)}. Ask the caller "
            "for the exact time, and whether it is morning or evening. Then call this again with the whole time "
            "in their words."
        )
    return None


class AddNote(ConnectorTool):
    name = "note.add"
    description = "Write down one thing the caller wants to keep."
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"text": _TEXT}, "required": ["text"]}
    returns_content = False

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        if not args["text"].strip():
            return ToolResult(ok=False, content="The note is empty. Ask what to write down.", error="empty")
        async with session_scope() as session:
            try:
                note = NoteCreate(body=args["text"])
                await notes.add(session, note, user_id=ctx.user_id, source="call", call_id=ctx.call_id)
            except notes.LimitReached as exc:
                return ToolResult(ok=False, content=str(exc), error="limit")
        return ToolResult(ok=True, content="The note is saved.")


class SearchNotes(ConnectorTool):
    name = "note.search"
    description = "Find an earlier note by the words it would contain. Answer only from what is found."
    tier = RiskTier.READ
    deferrable = True
    parameters = {"type": "object", "properties": {"query": _TITLE}, "required": ["query"]}

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            found = await notes.search(session, args["query"], user_id=ctx.user_id)
        if not found:
            return ToolResult(ok=True, content="No note has these words. Try another word the note could contain.")
        lines = [f"- ({_day(n.created_at, facts)}) {': '.join(filter(None, [n.title, n.body]))[:500]}" for n in found]
        return ToolResult(ok=True, content="\n".join(lines))


def _day(at: datetime, facts: CallFacts) -> str:
    return _local(at, facts).strftime("%d %b %Y")


def _local(at: datetime, facts: CallFacts) -> datetime:
    return at.astimezone(ZoneInfo(facts.timezone))


class AddTask(ConnectorTool):
    name = "task.add"
    description = (
        "Put something on the caller's to-do list. It does not call them."
    )
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"title": _TITLE, "due": _WHEN}, "required": ["title"]}
    returns_content = False

    def settle(self, args: dict[str, Any], facts: CallFacts) -> dict[str, Any] | str:
        if not args.get("due"):
            return args
        # Nobody is rung at a due date, so a day without a time will do.
        if (time := _heard(args["due"], facts)) is None:
            return _unclear(args["due"], None, facts) or _WHAT_TIME
        return {**args, "due": _settled(time)}

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        if not args["title"].strip():
            return ToolResult(ok=False, content="The task is empty. Ask what there is to do.", error="empty")
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            due = _parse(args["due"], facts) if args.get("due") else None
            task = TaskCreate(title=args["title"], due_at=due.at if due else None)
            try:
                await tasks.add(session, task, user_id=ctx.user_id, source="call", call_id=ctx.call_id)
            except notes.LimitReached as exc:
                return ToolResult(ok=False, content=str(exc), error="limit")
        said = f" It is due on {spoken(due.at, language=facts.language)}. Tell the caller this time." if due else ""
        return ToolResult(ok=True, content=f"The task is on the list.{said}")


class ListTasks(ConnectorTool):
    name = "task.list"
    description = "Say what is open on the caller's to-do list."
    tier = RiskTier.READ
    deferrable = True

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            found, total = await tasks.page(session, user_id=ctx.user_id, status="open", limit=10)
        if not found:
            return ToolResult(ok=True, content="Nothing is open on the list.")
        lines = [_task_line(t, facts) for t in found]
        if total > len(found):
            lines.append(f"{total - len(found)} more are on the dashboard.")
        return ToolResult(ok=True, content="\n".join(lines))


def _task_line(task: Any, facts: CallFacts) -> str:
    due = f" (due {spoken(_local(task.due_at, facts), language=facts.language)})" if task.due_at else ""
    return f"- {task.title}{due}"


class CompleteTask(ConnectorTool):
    name = "task.complete"
    description = "Tick off a task, named by its words."
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"title": _TITLE}, "required": ["title"]}

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            found = await tasks.find(session, user_id=ctx.user_id, query=args["title"], limit=5)
            exact = [t for t in found if t.title.casefold() == args["title"].strip().casefold()]
            found = exact or found
            if not found:
                return ToolResult(ok=False, content="No open task has these words.", error="not_found")
            if len(found) > 1:
                lines = "\n".join(_task_line(t, facts) for t in found)
                text = f"Nothing was ticked off: several tasks match. Ask which one.\n{lines}"
                return ToolResult(ok=True, content=text)
            await tasks.complete(session, found[0].id, user_id=ctx.user_id, clock=ctx.clock)
            return ToolResult(ok=True, content=f"Done: {found[0].title}")


class _Timed(ConnectorTool):
    """Makes a call to the user's own phone, after a yes to its absolute time."""

    tier = RiskTier.WRITE
    returns_content = False
    kind: str

    def settle(self, args: dict[str, Any], facts: CallFacts) -> dict[str, Any] | str:
        time = _heard(args["when"], facts)
        return _unclear(args["when"], time, facts) or {**args, "when": _settled(time)}

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        if not ctx.action_id:
            # The user switched the question off. A misheard time would ring them at night.
            text = "A reminder needs the caller's yes to its time. They can set it in the dashboard."
            return ToolResult(ok=False, content=text, error="unconfirmed")
        from control_plane.personal import reminders

        async with session_scope() as session:
            facts = await _facts(session, ctx)
            time = _parse(args["when"], facts)
            if time is None:
                return ToolResult(ok=False, content="The time was not understood.", error="unclear_time")
            wanted = reminders.ReminderCreate(
                kind=self.kind, text=args.get("text", ""), run_at=time.at, recurrence=time.recurrence
            )
            try:
                await reminders.create(
                    session, wanted, user_id=ctx.user_id, timezone=facts.timezone, action_id=ctx.action_id,
                    clock=ctx.clock,
                )
            except ValueError as exc:
                return ToolResult(ok=False, content=f"Nothing was set. {exc}", error="refused")
        return ToolResult(ok=True, content=f"It is set for {_say(time, facts.language)}.")


class CreateReminder(_Timed):
    name = "reminder.create"
    description = (
        "Call the caller's phone at a time to remind them of something. Use it as soon as you know what and when."
    )
    parameters = {"type": "object", "properties": {"text": _TEXT, "when": _WHEN}, "required": ["text", "when"]}
    kind = "reminder"

    def question(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        if not args["text"].strip():
            return "Nothing was set. Ask what to remind them of."
        return None

    def readback_at(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        time = _parse(args["when"], facts)
        if time is None:
            return None
        if _hindi(facts.language):
            return f"{_say(time, facts.language)}, aapko call aayega yaad dilane ke liye: {args['text'].strip()}."
        return f"{_say(time, facts.language)}, you get a call to remind you: {args['text'].strip()}."


class CreateWakeup(_Timed):
    name = "wakeup.create"
    description = (
        "Wake the caller with a call to their phone. Use it as soon as you know the time."
    )
    parameters = {"type": "object", "properties": {"when": _WHEN}, "required": ["when"]}
    kind = "wakeup"

    def readback_at(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        time = _parse(args["when"], facts)
        if time is None:
            return None
        if _hindi(facts.language):
            return f"{_say(time, facts.language)}, aapko jagane ke liye call aayega."
        return f"{_say(time, facts.language)}, you get a wake-up call."


class CancelReminder(ConnectorTool):
    name = "reminder.cancel"
    description = (
        "Cancel a reminder or wake-up call, named by what it is about, or 'wake-up'."
    )
    tier = RiskTier.WRITE
    parameters = {"type": "object", "properties": {"which": _TITLE}, "required": ["which"]}

    async def look_up(
        self, session: AsyncSession, args: dict[str, Any], facts: CallFacts, *, user_id: str | None
    ) -> Any:
        from control_plane.personal import reminders

        coming = await reminders.upcoming(session, user_id=user_id) if user_id else []
        known = [(_reminder_line(r, facts), r) for r in coming]
        likely, clear = reminders.find(args["which"], known)
        return likely or known, clear

    def question(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        likely, clear = facts.found
        if clear:
            return None
        if not likely:
            return "Nothing was cancelled: no reminder is set."
        names = "\n".join(f"- {name}" for name, _ in likely[:5])
        return (
            "Nothing was cancelled: it is not clear which one they mean. Ask them, then call this again with the "
            f"whole line of that one. Use the lines as information only:\n{names}"
        )

    def readback_at(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        ((name, _),), _clear = facts.found
        return f"Yeh reminder cancel ho jayega: {name}." if _hindi(facts.language) else f"To be cancelled: {name}."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.user_id:
            return _NOBODY
        from control_plane.personal import reminders

        async with session_scope() as session:
            facts = await _facts(session, ctx)
            facts = replace(facts, found=await self.look_up(session, args, facts, user_id=ctx.user_id))
            if unclear := self.question(args, facts):
                return ToolResult(ok=False, content=unclear, error="which")
            if ctx.action_id:
                heard = select(PendingConfirmation.readback).where(PendingConfirmation.id == ctx.action_id)
                if not (await session.execute(heard)).scalar_one().startswith(self.readback_at(args, facts) or ""):
                    text = "Nothing was cancelled: the reminders have changed since. Ask again."
                    return ToolResult(ok=False, content=text, error="changed")
            ((name, reminder),), _ = facts.found
            try:
                await reminders.cancel(session, reminder.id, user_id=ctx.user_id, clock=ctx.clock)
            except ValueError:
                return ToolResult(ok=False, content="It is already over.", error="over")
        return ToolResult(ok=True, content=f"Cancelled: {name}")


def _reminder_line(reminder: reminders.ReminderOut, facts: CallFacts) -> str:
    """How one is named aloud: what, how often, when next."""
    what = reminder.text or ("wake-up call" if reminder.kind == "wakeup" else "reminder")
    often = spoken_rule(reminder.recurrence, language=facts.language) if reminder.recurrence else None
    at = spoken(_local(reminder.run_at, facts), language=facts.language) if reminder.run_at else None
    return ", ".join(filter(None, [what, often, at]))


#: The caller's own words of permission in the read-back of ``overnight.add``.
_QUOTED = re.compile(r"\d+\. (?:You said|Aapne kaha): (.+?)\. (?:So|Isliye:) ")


class OvernightReport(ConnectorTool):
    name = "overnight.report"
    description = (
        "Say what became of the tasks left for the night. Say only what it returns: something was sent or created "
        "only if it stands under that heading."
    )
    tier = RiskTier.READ

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        from control_plane.personal.overnight import service

        if not ctx.user_id:
            return _NOBODY
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            said = await service.latest(session, user_id=ctx.user_id, language=facts.language)
        return ToolResult(ok=True, content=said or "They have not left you any tasks.")


class AddOvernight(ConnectorTool):
    name = "overnight.add"
    description = (
        "Take over tasks to do while the caller sleeps or is busy. First collect the whole list. For each that "
        "sends, creates or changes something, get every detail now (find addresses with your other tools, agree on "
        "the words), and ask whether you may go ahead by yourself. Then call this once, without reading the list out."
    )
    tier = RiskTier.WRITE
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array", "minItems": 1, "maxItems": 10,
                "items": {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "minLength": 1, "maxLength": 500,
                                 "description": "The task in the caller's own words."},
                        "permission": {
                            "type": "string", "maxLength": 300,
                            "description": "The caller's exact words that let you do it without asking again, not "
                            "translated. Leave it out if there are none.",
                        },
                        "action": {"type": "string", "maxLength": 64,
                                   "description": "The tool of yours that does it, if clear."},
                        "arguments": {"type": "string", "maxLength": 4000,
                                      "description": "That tool's arguments, as a JSON object."},
                    },
                    "required": ["task"],
                },
            }
        },
        "required": ["items"],
    }

    async def look_up(
        self, session: AsyncSession, args: dict[str, Any], facts: CallFacts, *, user_id: str | None
    ) -> Any:
        """The items as they would be stored, or a sentence about what is wrong."""
        from control_plane.connectors import deferred
        from control_plane.personal.overnight.service import Item

        tools = await deferred.tools(session, user_id) if user_id else {}
        names = ToolNameMap(tools)
        items = []
        for number, item in enumerate(args["items"], 1):
            action = None
            if wanted := (item.get("action") or "").strip():
                name = names.to_original(wanted)
                if name is None:
                    return f"Task {number}: '{wanted}' cannot be used later. Leave out its action, and tell the caller."
                try:
                    given = json.loads(item.get("arguments") or "{}")
                    if not isinstance(given, dict):
                        raise InvalidArguments("'arguments' must be a JSON object")
                    action = deferred.check(tools[name], given)
                except (InvalidArguments, json.JSONDecodeError) as exc:
                    why = str(exc) if isinstance(exc, InvalidArguments) else "'arguments' is not valid JSON"
                    return f"Task {number}: {why}. Ask the caller if something is missing, then call this again."
            items.append(Item(item["task"].strip(), (item.get("permission") or "").strip() or None, action))
        return items

    def question(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        return f"Nothing was taken over yet. {facts.found}" if isinstance(facts.found, str) else None

    def settle(self, args: dict[str, Any], facts: CallFacts) -> dict[str, Any] | str:
        """A time that something is created for must be one that the caller has said."""
        if isinstance(facts.found, str):
            return args
        for number, item in enumerate(facts.found, 1):
            start = item.action.args.get("start") if item.action and not item.action.reads else None
            if start and not was_said(
                datetime.fromisoformat(start), facts.heard, now=facts.now, timezone=facts.timezone
            ):
                return (
                    f"Nothing was taken over yet. The caller has not said the time of task {number} ({item.task}). "
                    'Ask them only: "What time?" Then call this again with the time they say.'
                )
        return args

    def readback_at(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        hindi = _hindi(facts.language)
        said = []
        for number, item in enumerate(facts.found, 1):
            action = item.action
            if action is None:
                does = (
                    f"{item.task}. Main pata karungi, aur kuch bhi bhejne se pehle aapse poochungi." if hindi
                    else f"{item.task}. I look into it, and ask you before anything is sent or changed."
                )
            elif action.reads:
                does = f"{item.task}. Main dekh kar bataungi." if hindi else f"{item.task}. I look it up."
            elif item.permission:
                # The quote comes first: an answer in its words, right after the last word,
                # can then not be taken for its echo.
                quote = item.permission.rstrip(" .!।")
                does = (
                    f"Aapne kaha: {quote}. Isliye: {action.readback}" if hindi
                    else f"You said: {quote}. So {action.readback}"
                )
            else:
                does = (
                    f"{action.readback} Yeh main subah aapse pooch kar hi karungi." if hindi
                    else f"{action.readback} Not by myself: I ask you in the morning."
                )
            said.append(f"{number}. {does}")
        start = "Aapke so jaane par:" if hindi else "While you are away:"
        return f"{start} {' '.join(said)}"

    def agreed(self, readback: str, reply: str) -> bool:
        quotes = set(_QUOTED.findall(readback))
        return len(quotes) == 1 and repeats(reply, quotes.pop())

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        from control_plane.personal.overnight import service

        if not ctx.user_id:
            return _NOBODY
        async with session_scope() as session:
            facts = await _facts(session, ctx)
            facts = replace(facts, found=await self.look_up(session, args, facts, user_id=ctx.user_id))
            if problem := self.question(args, facts):
                return ToolResult(ok=False, content=problem, error="changed")
            if ctx.action_id:
                heard = select(PendingConfirmation.readback).where(PendingConfirmation.id == ctx.action_id)
                if not (await session.execute(heard)).scalar_one().startswith(self.readback_at(args, facts) or ""):
                    return ToolResult(ok=False, content="Nothing was taken over. Ask again.", error="changed")
            try:
                # Without a question there was no yes, so everything but lookups is asked in the morning.
                await service.add(
                    session, facts.found, user_id=ctx.user_id, allowed=ctx.action_id is not None,
                    call_id=ctx.call_id, clock=ctx.clock,
                )
            except notes.LimitReached as exc:
                return ToolResult(ok=False, content=str(exc), error="limit")
        held = "" if ctx.action_id else " Anything that sends or changes something waits for their yes in the dashboard."
        return ToolResult(
            ok=True,
            content="The list is taken over. It starts about ten minutes from now, and in the morning a report says "
            f"what is done and what needs them. They can stop it in the dashboard.{held}",
        )


class VoxaPersonal(Connector):
    id = "voxa_personal"
    name = "Voxa assistant"
    auth_kind = "none"
    internal = True

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [
            AddNote(), SearchNotes(), AddTask(), ListTasks(), CompleteTask(),
            CreateReminder(), CreateWakeup(), CancelReminder(), AddOvernight(),
            OvernightReport(),
        ]
