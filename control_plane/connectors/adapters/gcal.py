"""Google Calendar: what is on, and adding to it (ARCHITECTURE §7.4, W2-8). F4c's file.

https://developers.google.com/workspace/calendar/api/v3/reference/events
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from control_plane.connectors.adapters.google import GoogleConnector, auth, check
from control_plane.connectors.base import (
    AgentSetup,
    ConnectorContext,
    ConnectorTool,
    Emit,
    Quota,
    RiskTier,
    ToolResult,
)
from control_plane.connectors.http import json_object
from core.config.schemas import CallerActionsConfig
from core.utils.phone import to_e164

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
#: Longest stretch to look at, and how much of it fits an answer.
MAX_RANGE = timedelta(days=31)
MAX_LISTED = 25
MAX_PAGES = 4
MAX_LENGTH = timedelta(days=14)
INDIA = timedelta(hours=5, minutes=30)
#: Marks an event with the call it was booked in. Only this app can read it.
BOOKED_IN = "voxa_call"
#: Appointments: the shortest notice, how far ahead, how far to look for a free time.
NOTICE = timedelta(minutes=30)
AHEAD = timedelta(days=60)
LOOK = timedelta(days=8)
MAX_OFFERED = 6
#: Times one slot can be cancelled and booked again.
MAX_REBOOKED = 6
BOOKINGS_PER_CALL = 3
#: Yet to come, for one caller's number with one agent.
BOOKINGS_PER_NUMBER = 2
FULL_DAY = "No more appointments can be booked by phone today. Offer to take a message instead."

_TIME = {
    "type": "string",
    "pattern": r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)",
    "description": "ISO 8601, date and time with the UTC offset, for the time the caller said.",
}


def _at(text: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else None


def _clock(at: datetime) -> str:
    return f"{at:%I:%M %p}".lstrip("0").lower()


def _day(at: date) -> str:
    return f"{at:%A} {at.day} {at:%B %Y}"


def _zone(at: datetime) -> str:
    offset = at.utcoffset()
    return "India time" if offset == INDIA else "UTC" if not offset else str(at.tzname())


def _span(start: datetime, end: datetime) -> str:
    """``end`` in the offset of ``start``, so that both are on one clock."""
    end = end.astimezone(start.tzinfo)
    until = _clock(end) if end.date() == start.date() else f"{_day(end)}, {_clock(end)}"
    return f"{_day(start)}, {_clock(start)} to {until}"


def _range_problem(args: dict[str, Any], longest: timedelta) -> str | None:
    start, end = _at(args["start"]), _at(args["end"])
    if start is None or end is None:
        return "That is not a real date and time."
    if end <= start:
        return "The end must be after the start."
    if end - start > longest:
        return f"The end can be at most {longest.days} days after the start."
    return None


@dataclass(frozen=True)
class _Event:
    id: str
    title: str
    start: datetime
    end: datetime
    all_day: bool
    #: Takes up time: not marked as free and not declined.
    busy: bool
    #: The call it was booked in, if it was.
    call: str | None


def _time(value: dict[str, Any], calendar_zone: ZoneInfo) -> datetime | None:
    if value.get("dateTime"):
        return _at(value["dateTime"])
    try:
        # An all-day event runs from midnight to midnight where the calendar is.
        return datetime.combine(date.fromisoformat(value["date"]), time(), calendar_zone)
    except (KeyError, TypeError, ValueError):
        return None


def _booked_in(event: dict[str, Any]) -> str | None:
    return ((event.get("extendedProperties") or {}).get("private") or {}).get(BOOKED_IN)


async def _events(
    ctx: ConnectorContext, start: datetime, end: datetime, *, marked: dict[str, str] | None = None
) -> list[_Event] | None:
    """In order of their start. None if there are too many to look at.

    ``marked``: only those this app has marked with all of these.
    """
    params = {
        "timeMin": start.isoformat(), "timeMax": end.isoformat(),
        "singleEvents": "true", "orderBy": "startTime", "maxResults": "250",
    }
    if marked:
        params["privateExtendedProperty"] = [f"{k}={v}" for k, v in marked.items()]
    found: list[_Event] = []
    for _ in range(MAX_PAGES):
        body = json_object(check(await ctx.http.get(EVENTS, params=params, headers=auth(ctx))))
        try:
            calendar_zone = ZoneInfo(body.get("timeZone") or "UTC")
        except (KeyError, ValueError):
            calendar_zone = ZoneInfo("UTC")
        for item in body.get("items") or ():
            if item.get("status") == "cancelled" or item.get("eventType") == "workingLocation":
                continue
            begins = _time(item.get("start") or {}, calendar_zone)
            ends = _time(item.get("end") or {}, calendar_zone)
            if begins is None or ends is None:
                continue
            declined = any(
                a.get("self") and a.get("responseStatus") == "declined" for a in item.get("attendees") or ()
            )
            found.append(
                _Event(
                    id=str(item.get("id")),
                    title=str(item.get("summary") or "(no title)"),
                    start=begins,
                    end=ends,
                    all_day="date" in (item.get("start") or {}),
                    busy=item.get("transparency") != "transparent" and not declined,
                    call=_booked_in(item),
                )
            )
        if not (page := body.get("nextPageToken")):
            return found
        params["pageToken"] = page
    return None


TOO_MANY = ToolResult(ok=False, error="too_many", content="There are too many events. Ask about fewer days.")


class ListEvents(ConnectorTool):
    name = "calendar.list_events"
    description = "List events in the account owner's Google Calendar between two times."
    tier = RiskTier.READ
    deferrable = True
    parameters = {
        "type": "object",
        "properties": {"start": _TIME, "end": _TIME},
        "required": ["start", "end"],
    }

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        return _range_problem(args, MAX_RANGE)

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        start, end = _at(args["start"]), _at(args["end"])
        events = await _events(ctx, start, end)
        if events is None:
            return TOO_MANY
        if not events:
            return ToolResult(ok=True, content="Nothing is in the calendar then.")
        lines = [
            f"{_day(e.start)}, all day: {e.title}"
            if e.all_day
            else f"{_span(e.start.astimezone(start.tzinfo), e.end)}: {e.title}"
            for e in events[:MAX_LISTED]
        ]
        if len(events) > MAX_LISTED:
            lines.append(f"({len(events) - MAX_LISTED} more not shown)")
        return ToolResult(ok=True, content=f"Times are in {_zone(start)}.\n" + "\n".join(lines))


class FreeBusy(ConnectorTool):
    """Says when, never what."""

    name = "calendar.free_busy"
    description = "Find out whether the account owner is free between two times."
    tier = RiskTier.READ
    deferrable = True
    returns_content = False
    parameters = ListEvents.parameters

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        return _range_problem(args, MAX_RANGE)

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        # events.list and not freebusy.query, which needs a wider permission.
        start, end = _at(args["start"]), _at(args["end"])
        events = await _events(ctx, start, end)
        if events is None:
            return TOO_MANY
        taken: list[list[datetime]] = []
        for event in sorted((e for e in events if e.busy), key=lambda e: e.start):
            begins, ends = max(event.start, start), min(event.end, end)
            if begins >= ends:
                continue
            if taken and begins <= taken[-1][1]:
                taken[-1][1] = max(taken[-1][1], ends)
            else:
                taken.append([begins, ends])
        asked = f"{_span(start, end)}, {_zone(start)}"
        if not taken:
            return ToolResult(ok=True, content=f"Free the whole time: {asked}.")
        if taken == [[start, end]]:
            return ToolResult(ok=True, content=f"Busy the whole time: {asked}.")
        busy = "; ".join(_span(b.astimezone(start.tzinfo), e) for b, e in taken[:MAX_LISTED])
        if len(taken) > MAX_LISTED:
            busy += "; and more later: ask about fewer days"
        return ToolResult(ok=True, content=f"Asked about {asked}. Busy: {busy}. Free otherwise.")


class CreateEvent(ConnectorTool):
    name = "calendar.create_event"
    description = "Add an event to the account owner's Google Calendar."
    tier = RiskTier.WRITE
    deferrable = True
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 200},
            "start": _TIME,
            "end": _TIME,
            "notes": {"type": "string", "maxLength": 1000},
        },
        "required": ["title", "start", "end"],
    }

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        if problem := _range_problem(args, MAX_LENGTH):
            return problem
        return "That time has already passed." if _at(args["end"]) <= now else None

    def readback(self, args: dict[str, Any]) -> str:
        start, end = _at(args["start"]), _at(args["end"])
        when = f"{_span(start, end)}, {_zone(start)}" if start and end else f"{args['start']} to {args['end']}"
        notes = f" Notes: {args['notes']}." if args.get("notes") else ""
        return f"I will add this to the calendar: {args['title']}, {when}.{notes}"

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        """The id is made from the event itself, and Google refuses a second event
        with the same one. So neither a retry nor a repeated request adds another."""
        start, end = _at(args["start"]), _at(args["end"])
        title = " ".join(args["title"].split()).casefold()
        same = [title, *(at.astimezone(timezone.utc).isoformat() for at in (start, end))]
        event_id = _event_id(*same)
        event = {
            "id": event_id,
            "summary": args["title"],
            "description": args.get("notes") or "",
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": end.isoformat()},
        }
        response = await ctx.http.post(EVENTS, json=event, headers=auth(ctx))
        if response.status_code == 409:
            there = json_object(check(await ctx.http.get(f"{EVENTS}/{event_id}", headers=auth(ctx))))
            if there.get("status") != "cancelled" and _at((there.get("start") or {}).get("dateTime") or "") == start:
                return ToolResult(ok=True, content="It is already in the calendar, so it was not added a second time.")
            # Deleted or moved since. Google never frees an id, so take one that
            # belongs to this request.
            event["id"] = _event_id(event_id, ctx.action_id or ctx.call_id or "")
            response = await ctx.http.post(EVENTS, json=event, headers=auth(ctx))
            if response.status_code == 409:
                return ToolResult(ok=True, content="It is already in the calendar, so it was not added a second time.")
        check(response)
        return ToolResult(ok=True, content="It is in the calendar now.")


def _event_id(*parts: str) -> str:
    """Google allows 5 to 1024 of the characters 0-9 and a-v; hex is among them."""
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


class _Appointment(ConnectorTool):
    """For an agent that books for callers. They are strangers: they learn which
    of the offered times are free and nothing else of the calendar."""

    personal = False
    third_party_opt_in = True
    returns_content = False
    actions: CallerActionsConfig
    zone: ZoneInfo
    setup: AgentSetup

    def for_agent(self, setup: AgentSetup) -> ConnectorTool | None:
        # Also for the owner trying the agent out, but not in their own assistant.
        if self.name not in setup.allowed:
            return None
        tool = copy.copy(self)
        tool.setup, tool.actions, tool.zone = setup, setup.actions, ZoneInfo(setup.timezone)
        return tool

    @property
    def length(self) -> timedelta:
        return timedelta(minutes=self.actions.booking_minutes)

    def starts(self, day: date) -> list[datetime]:
        """When an appointment can begin that day. Fixed times, so two never half overlap."""
        if day.weekday() not in self.actions.booking_days:
            return []
        at = datetime.combine(day, time.fromisoformat(self.actions.booking_opens), self.zone)
        closes = datetime.combine(day, time.fromisoformat(self.actions.booking_closes), self.zone)
        found = []
        while at + self.length <= closes:
            found.append(at)
            at += self.length
        return found

    def spoken(self, start: datetime) -> str:
        start = start.astimezone(self.zone)
        return f"{_span(start, start + self.length)}, {_zone(start)}"


class FindAppointment(_Appointment):
    name = "appointment.find_times"
    description = (
        "Find free appointment times at the business. Use it before you offer a time, and offer only times it "
        "gives, two or three at once. It says nothing about why other times are taken; do not guess."
    )
    tier = RiskTier.READ
    parameters = {
        "type": "object",
        "properties": {
            "day": {
                "type": "string", "pattern": r"\d{4}-\d\d-\d\d",
                "description": "The day the caller wants, as YYYY-MM-DD. Leave it out for the next free times.",
            },
            "not_before": {
                "type": "string", "pattern": r"([01]\d|2[0-3]):[0-5]\d",
                "description": "Earliest time of day, as HH:MM on a 24-hour clock.",
            },
        },
    }

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        today = now.astimezone(self.zone).date()
        try:
            day = date.fromisoformat(args["day"]) if args.get("day") else today
        except ValueError:
            return f"That is not a real date. Today is {_day(today)}."
        if day < today:
            return f"That day has passed. Today is {_day(today)}."
        if day > today + AHEAD:
            return f"Appointments can be made at most {AHEAD.days} days ahead. Today is {_day(today)}."
        return None

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        now = ctx.clock.now()
        today = now.astimezone(self.zone).date()
        first = date.fromisoformat(args["day"]) if args.get("day") else today
        earliest = time.fromisoformat(args.get("not_before") or "00:00")
        days = [first + timedelta(days=n) for n in range(LOOK.days)]
        starts = [
            s for day in days for s in self.starts(day) if s >= now + NOTICE and s.time() >= earliest
        ]
        free: list[datetime] = []
        if starts:
            events = await _events(ctx, starts[0], starts[-1] + self.length)
            if events is None:
                return TOO_MANY
            busy = [e for e in events if e.busy]
            free = [s for s in starts if not any(e.start < s + self.length and e.end > s for e in busy)]
        intro = f"Today is {_day(today)}."
        if not free:
            return ToolResult(
                ok=True, content=f"{intro} Nothing is free from {_day(first)} to {_day(days[-1])}. Ask for a later day."
            )
        day = free[0].date()
        that_day = [s for s in free if s.date() == day]
        if args.get("day") and day != first:
            intro += f" Nothing is free on {_day(first)}. The next free day is {_day(day)}."
        step = -(-len(that_day) // MAX_OFFERED)
        lines = "\n".join(f"{self.spoken(s)} (start: {s.isoformat()})" for s in that_day[::step])
        more = " Other times that day are free too; ask for one with not_before." if step > 1 else ""
        return ToolResult(ok=True, content=f"{intro} Free:\n{lines}\n{more}".rstrip())


class BookAppointment(_Appointment):
    name = "appointment.book"
    description = (
        "Book one appointment at the business for the caller, at a start time that appointment.find_times gave. "
        "Ask for their name and what it is for first."
    )
    tier = RiskTier.WRITE
    call_quota = BOOKINGS_PER_CALL
    parameters = {
        "type": "object",
        "properties": {
            "start": _TIME,
            "caller_name": {"type": "string", "minLength": 1, "maxLength": 80},
            "purpose": {"type": "string", "minLength": 1, "maxLength": 120, "description": "In a few words."},
        },
        "required": ["start", "caller_name", "purpose"],
    }

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        start = _at(args["start"])
        if start is None:
            return "That is not a real date and time."
        if start < now:
            return "That time has already passed."
        if start > now + AHEAD + timedelta(days=1):
            return f"Appointments can be made at most {AHEAD.days} days ahead."
        if start not in self.starts(start.astimezone(self.zone).date()):
            return "That is not one of the appointment times. Use appointment.find_times and offer one it gives."
        return None

    def quotas(self, args: dict[str, Any]) -> tuple[Quota, ...]:
        key = f"bookings:{self.setup.workspace_id}:{self.setup.agent_id or 'none'}"
        return (Quota(key, self.actions.bookings_per_day, FULL_DAY),)

    def on_unknown(self, ctx: ConnectorContext, args: dict[str, Any]) -> Emit:
        start, name = _at(args["start"]), " ".join(args["caller_name"].split())
        return Emit(
            "notification.created",
            {
                "title": "Please check your calendar for an appointment",
                "body": f"Your agent tried to book {name}, {self.spoken(start)}, but Google gave no clear answer. "
                f"Look in your calendar, and call them back if it is missing: {ctx.counterpart_phone or 'no number'}.",
                "channels": ["telegram", "email", "dashboard"],
            },
            key=f"unknown:{start.astimezone(timezone.utc).isoformat()}",
        )

    def _marks(self, phone: str) -> dict[str, str]:
        """Whose an appointment is, for counting. Not the number itself."""
        whose = f"{self.setup.agent_id}:{to_e164(phone) or phone}"
        return {"voxa_for": hashlib.sha256(whose.encode()).hexdigest()[:40]}

    def readback(self, args: dict[str, Any]) -> str:
        start = _at(args["start"])
        when = self.spoken(start) if start else args["start"]
        return f"I will book an appointment for {args['caller_name']}, {when}, for {args['purpose']}."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        """The id is made from the time, and Google refuses a second event with the
        same one: of two callers who say yes to a time at once, one gets it."""
        start = _at(args["start"]).astimezone(self.zone)
        end = start + self.length
        name, purpose = (" ".join(args[k].split()) for k in ("caller_name", "purpose"))
        phone = ctx.counterpart_phone
        booked = Emit(
            "appointment.booked",
            {
                "start": start.isoformat(), "end": end.isoformat(),
                "caller_name": name, "purpose": purpose, "phone_number": phone,
            },
            key=start.astimezone(timezone.utc).isoformat(),
        )
        # Written again in case the first answer was lost; it is kept once.
        already = ToolResult(ok=True, content="That appointment is already booked for this caller.", event=booked)
        taken = ToolResult(
            ok=False, error="busy", content="That time has just been taken. Offer another one from appointment.find_times."
        )

        ctx.acting = False  # only looking: a failure here has booked nothing
        events = await _events(ctx, start, end)
        if events is None:
            return taken
        over = [e for e in events if e.busy and e.start < end and e.end > start]
        if any(e.call == ctx.call_id and e.start == start for e in over):
            return already
        if over:
            return taken
        marks = self._marks(phone) if phone else {}
        if phone:
            now = ctx.clock.now()
            theirs = await _events(ctx, now, now + AHEAD + timedelta(days=2), marked=marks)
            if theirs is None or len(theirs) >= BOOKINGS_PER_NUMBER:
                return ToolResult(
                    ok=False, error="too_many",
                    content="This number already has two appointments to come, which is the most. Nothing was booked.",
                )

        event = {
            "summary": f"{purpose} ({name})",
            "description": f"Booked on a call by your Voxa agent.\nName: {name}\nPhone: {phone or 'not known'}",
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": end.isoformat()},
            "extendedProperties": {"private": {BOOKED_IN: ctx.call_id or "", **marks}},
        }
        event_id = _event_id("appointment", start.astimezone(timezone.utc).isoformat())
        for _ in range(MAX_REBOOKED):
            ctx.acting = True
            response = await ctx.http.post(EVENTS, json={"id": event_id, **event}, headers=auth(ctx))
            if response.status_code != 409:
                check(response)
                return ToolResult(
                    ok=True, content=f"Booked: {self.spoken(start)}. The business can see it.", event=booked
                )
            ctx.acting = False
            there = json_object(check(await ctx.http.get(f"{EVENTS}/{event_id}", headers=auth(ctx))))
            if there.get("status") != "cancelled" and _at((there.get("start") or {}).get("dateTime") or "") == start:
                return already if _booked_in(there) == ctx.call_id else taken
            # That one was cancelled or moved. Google never frees an id; the next
            # in line is again the same for everybody who wants this time.
            event_id = _event_id(event_id)
        return taken


class GoogleCalendar(GoogleConnector):
    id = "gcal"
    name = "Google Calendar"
    description = "Your calendar: what is on, when you are free, and new appointments."
    scopes = ("https://www.googleapis.com/auth/calendar.events",)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [ListEvents(), FreeBusy(), CreateEvent(), FindAppointment(), BookAppointment()]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        check(await ctx.http.get(EVENTS, params={"maxResults": "1"}, headers=auth(ctx)))
        return ToolResult(ok=True, content="Google Calendar is connected.")
