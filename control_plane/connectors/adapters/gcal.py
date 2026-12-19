"""Google Calendar: what is on, and adding to it (ARCHITECTURE §7.4, W2-8). F4c's file.

https://developers.google.com/workspace/calendar/api/v3/reference/events
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from control_plane.connectors.adapters.google import GoogleConnector, auth, check
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import json_object
from core.config.enums import Principal

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
#: Longest stretch to look at, and how much of it fits an answer.
MAX_RANGE = timedelta(days=31)
MAX_LISTED = 25
MAX_PAGES = 4
MAX_LENGTH = timedelta(days=14)
INDIA = timedelta(hours=5, minutes=30)

_TIME = {
    "type": "string",
    "pattern": r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?(Z|[+-]\d\d:\d\d)",
    "description": "ISO 8601 with the UTC offset, e.g. 2026-06-05T17:00:00+05:30.",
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


def _time(value: dict[str, Any], calendar_zone: ZoneInfo) -> datetime | None:
    if value.get("dateTime"):
        return _at(value["dateTime"])
    try:
        # An all-day event runs from midnight to midnight where the calendar is.
        return datetime.combine(date.fromisoformat(value["date"]), time(), calendar_zone)
    except (KeyError, TypeError, ValueError):
        return None


async def _events(ctx: ConnectorContext, start: datetime, end: datetime) -> list[_Event] | None:
    """In order of their start. None if there are too many to look at."""
    params = {
        "timeMin": start.isoformat(), "timeMax": end.isoformat(),
        "singleEvents": "true", "orderBy": "startTime", "maxResults": "250",
    }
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
    """For booking with somebody else on the line: says when, never what."""

    name = "calendar.free_busy"
    description = "Find out whether the account owner is free between two times."
    tier = RiskTier.READ
    personal = False
    third_party_opt_in = True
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
    personal = False
    third_party_opt_in = True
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
        stranger = ctx.principal is not Principal.USER
        if stranger:
            # Two people who ask for "Appointment" at five are not one event.
            same.append(ctx.call_id or "")
        event_id = _event_id(*same)
        if stranger:
            ctx.acting = False  # only looking: a failure here has added nothing
            events = await _events(ctx, start, end)
            ctx.acting = True
            if events is None or any(e.busy and e.id != event_id and e.start < end and e.end > start for e in events):
                return ToolResult(
                    ok=False, error="busy", content="The account owner is not free then. Offer another time."
                )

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


class GoogleCalendar(GoogleConnector):
    id = "gcal"
    name = "Google Calendar"
    description = "Your calendar: what is on, when you are free, and new appointments."
    scopes = ("https://www.googleapis.com/auth/calendar.events",)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [ListEvents(), FreeBusy(), CreateEvent()]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        check(await ctx.http.get(EVENTS, params={"maxResults": "1"}, headers=auth(ctx)))
        return ToolResult(ok=True, content="Google Calendar is connected.")
