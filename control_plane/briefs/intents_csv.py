"""A list of intent calls from a spreadsheet (ARCHITECTURE §11.2 B6). Reads only; calls nobody."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from control_plane.briefs.intents import MAX_ENTRIES, IntentEntry, first_error

MAX_BYTES = 2 * 1024 * 1024

_ALIASES = {
    "phone": ("phone", "phone number", "mobile", "mobile number", "number"),
    "name": ("name", "full name", "customer", "customer name"),
    "preset": ("preset", "type", "call type"),
    "objective": ("purpose", "objective", "goal", "reason"),
    "details": ("details", "context", "notes"),
    "language": ("language", "lang"),
    "side": ("side", "buy or sell"),
    "target": ("target price", "target"),
    "limit": ("limit price", "limit", "walk away"),
    "may_agree": ("may agree",),
    "may_promise": ("may promise", "authority"),
    "never_say": ("never say",),
    "questions": ("questions",),
    "when": ("time", "run at", "when", "date time", "datetime"),
    "minutes": ("max minutes",),
}
_LISTS = ("may_promise", "never_say", "questions")
_PRESETS = {
    "bargain": "bargain", "negotiate": "bargain", "price": "bargain", "console": "console", "empathy": "console",
    "pickup": "pickup_ready", "pickup ready": "pickup_ready", "ready": "pickup_ready",
    "payment": "payment_reminder", "payment reminder": "payment_reminder", "survey": "survey", "feedback": "survey",
    "custom": "custom", "": "custom",
}
_LANGUAGES = {"hindi": "hi-IN", "hi": "hi-IN", "english": "en-IN", "en": "en-IN", "": None}
_SIDES = {"buy": "buyer", "buyer": "buyer", "buying": "buyer", "sell": "seller", "seller": "seller", "selling": "seller"}
_YES = {"yes", "y", "true", "1", "haan", "हाँ", "हां"}
#: Day first, as in India.
_TIMES = (
    "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%d/%m/%y %H:%M",
    "%d-%m-%y %H:%M", "%d/%m/%Y %I:%M %p", "%d-%m-%Y %I:%M %p", "%Y-%m-%d %I:%M %p",
)

TEMPLATE = (
    "phone,name,preset,purpose,details,language,side,target price,limit price,may agree,questions,time,order number\n"
    "9876543210,Meera,pickup ready,,The shop is open from 10 to 8.,hindi,,,,,,2030-01-15 11:00,A-1042\n"
    "9876543211,Ravi Traders,bargain,Buy 10 office chairs,Delivery to Pune.,english,buy,900,1000,no,,2030-01-15 11:30,\n"
    "9876543212,Anil,survey,,,hindi,,,,,How was the service?; Would you come again?,,\n"
)


class BadFile(ValueError):
    """Nothing in the file can be used."""


class ImportedRow(BaseModel):
    #: The line of the file, as the spreadsheet numbers it.
    row: int
    #: Null if the row cannot be used; ``error`` says why.
    entry: IntentEntry | None
    error: str | None = None


def _heading(name: str | None) -> str:
    return " ".join((name or "").lower().replace("_", " ").split())


def _time(text: str, zone: ZoneInfo) -> datetime | None:
    if not text:
        return None
    for pattern in _TIMES:
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=zone)
        except ValueError:
            continue
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"the time '{text[:40]}' cannot be read; write it as 2030-01-15 11:00") from None
    return at if at.tzinfo else at.replace(tzinfo=zone)


def _pick(table: dict[str, Any], text: str, what: str) -> Any:
    key = _heading(text)
    if key not in table:
        raise ValueError(f"unknown {what} '{text[:40]}'")
    return table[key]


def _language(text: str) -> str | None:
    return text if re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", text) else _pick(_LANGUAGES, text, "language")


def _price(cells: dict[str, str]) -> dict[str, Any] | None:
    if not (cells["side"] or cells["target"] or cells["limit"]):
        return None
    limit = cells["limit"] or cells["target"]
    amounts = [re.sub(r"[₹,\s]|^rs\.?", "", value, flags=re.I) for value in (cells["target"] or limit, limit)]
    return {"side": _pick(_SIDES, cells["side"], "side; write buy or sell, not"), "target": amounts[0], "limit": amounts[1]}


def _entry(cells: dict[str, str], facts: dict[str, str], zone: ZoneInfo) -> IntentEntry:
    if re.search(r"\d[eE]\+?\d", cells["phone"]):
        raise ValueError("the spreadsheet shortened this number; format the column as text")
    try:
        minutes = float(cells["minutes"] or 5)
    except ValueError:
        raise ValueError("max minutes must be a number") from None
    return IntentEntry(
        phone=cells["phone"], name=cells["name"] or None, preset=_pick(_PRESETS, cells["preset"], "preset"),
        objective=cells["objective"] or None, details=cells["details"] or None, facts=facts,
        language=_language(cells["language"]), price=_price(cells), may_agree=_heading(cells["may_agree"]) in _YES,
        run_at=_time(cells["when"], zone), max_duration_s=int(minutes * 60),
        **{name: re.split(r"[;\n]", cells[name]) for name in _LISTS},
    )


def read(raw: bytes, *, timezone: str) -> list[ImportedRow]:
    """Every row that is not empty. Columns we do not know become facts."""
    try:
        zone = ZoneInfo(timezone)
    except (KeyError, ValueError, OSError):
        raise BadFile("unknown time zone") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    if "\0" in text:
        raise BadFile("this is not a CSV file")
    try:
        return list(_rows(csv.DictReader(io.StringIO(text)), zone))
    except csv.Error as exc:
        raise BadFile(f"the CSV cannot be read: {exc}") from None


def _rows(reader: csv.DictReader, zone: ZoneInfo) -> Iterator[ImportedRow]:
    headers = {_heading(name): name for name in reader.fieldnames or [] if _heading(name)}
    columns = {field: next((headers[a] for a in names if a in headers), None) for field, names in _ALIASES.items()}
    if columns["phone"] is None:
        raise BadFile("no phone column found; the first row must name the columns, one of them phone")
    others = {h: name for h, name in headers.items() if name not in columns.values()}
    for count, row in enumerate(reader, start=1):
        if count > MAX_ENTRIES:
            raise BadFile(f"too many rows; the limit is {MAX_ENTRIES}")
        cells = {field: (row.get(column) or "").strip() if column else "" for field, column in columns.items()}
        # A spreadsheet export puts a quote before a leading +.
        cells["phone"] = cells["phone"].lstrip("'")
        facts = {h: value.strip() for h, name in others.items() if (value := row.get(name) or "").strip()}
        if not any(cells.values()) and not facts:
            continue
        try:
            yield ImportedRow(row=count + 1, entry=_entry(cells, facts, zone))
        except ValidationError as exc:
            yield ImportedRow(row=count + 1, entry=None, error=first_error(exc))
        except ValueError as exc:
            yield ImportedRow(row=count + 1, entry=None, error=str(exc))


__all__ = ["MAX_BYTES", "TEMPLATE", "BadFile", "ImportedRow", "read"]
