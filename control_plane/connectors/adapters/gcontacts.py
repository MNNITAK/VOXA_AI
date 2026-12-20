"""Google Contacts: from a name to a number or an address (ARCHITECTURE §7.4, W2-10). F4c's file.

https://developers.google.com/people/api/rest/v1/people/searchContacts
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.adapters.google import GoogleConnector, auth, check
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import json_object

SEARCH = "https://people.googleapis.com/v1/people:searchContacts"

#: More than this and the assistant asks for a surname instead of listing them.
MAX_CANDIDATES = 3


async def _search(ctx: ConnectorContext, query: str) -> list[dict[str, Any]]:
    """``[{"name", "phones", "emails"}]``. Google also matches addresses and companies."""
    params = {"query": query, "pageSize": "30", "readMask": "names,phoneNumbers,emailAddresses"}
    body = json_object(check(await ctx.http.get(SEARCH, params=params, headers=auth(ctx))))
    people: list[dict[str, Any]] = []
    for result in body.get("results") or ():
        person = result.get("person") or {}
        name = next((n["displayName"] for n in person.get("names") or () if n.get("displayName")), None)
        phones = [p.get("canonicalForm") or p.get("value") for p in person.get("phoneNumbers") or ()]
        emails = [e.get("value") for e in person.get("emailAddresses") or ()]
        found = {
            "name": name or "(no name)",
            "phones": list(dict.fromkeys(p for p in phones if p)),
            "emails": list(dict.fromkeys(e for e in emails if e)),
        }
        # The same person saved twice is not a question to ask.
        twin = next(
            (
                p for p in people
                if p["name"].casefold() == found["name"].casefold()
                and (set(p["phones"]) & set(found["phones"]) or set(p["emails"]) & set(found["emails"]))
            ),
            None,
        )
        if twin is None:
            people.append(found)
        else:
            for kind in ("phones", "emails"):
                twin[kind] = list(dict.fromkeys(twin[kind] + found[kind]))
    return people


def _named(people: list[dict[str, Any]], asked: str) -> list[dict[str, Any]]:
    """Those who bear the name. The rest were found by an address or a company."""
    words = asked.casefold().split()
    exact = [p for p in people if p["name"].casefold().split() == words]
    if exact and len(words) > 1:
        return exact  # a full name; "Rahul" alone may still be any Rahul
    return [
        p for p in people if all(any(part.startswith(w) for part in p["name"].casefold().split()) for w in words)
    ]


def _line(person: dict[str, Any]) -> str:
    return ", ".join([person["name"], *person["phones"], *person["emails"]])


class ResolveContact(ConnectorTool):
    """``data["candidates"]``: ``[{"name", "phones": [], "emails": []}]``, best first."""

    name = "contact.resolve"
    description = (
        "Look up a person in the account owner's contacts by name. With several matches, ask which one is meant. "
        "If nobody is found, try the name in the other script, Latin or Devanagari."
    )
    tier = RiskTier.READ
    deferrable = True
    parameters = {
        "type": "object",
        "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 100}},
        "required": ["name"],
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        people = await _search(ctx, args["name"])
        if not people:
            # Google searches a cache that an empty query fills.
            await _search(ctx, "")
            people = await _search(ctx, args["name"])
        found, people = people, _named(people, args["name"])
        if not people:
            content = "Nobody by that name is in the contacts."
            if 0 < len(found) <= MAX_CANDIDATES:
                # priya@example.com may be anybody's. No candidate, so nothing is sent by mistake.
                lines = "\n".join(_line(p) for p in found)
                content += (
                    " The name did not match, only an address or another detail did. Say so, and ask whether "
                    f"one of these is meant before you use any of them:\n{lines}"
                )
            return ToolResult(ok=True, data={"candidates": []}, content=content)
        if len(people) > MAX_CANDIDATES:
            return ToolResult(
                ok=True, data={"candidates": []},
                content=f"{len(people)} people match. Ask for the surname or the full name, then look again.",
            )
        if len(people) == 1:
            content = _line(people[0])
        else:
            lines = "\n".join(_line(p) for p in people)
            content = f"{len(people)} people match. Ask which one is meant before you use any of them:\n{lines}"
        return ToolResult(ok=True, data={"candidates": people}, content=content)


class GoogleContacts(GoogleConnector):
    id = "gcontacts"
    name = "Google Contacts"
    description = "Lets you say a name instead of a number or an address."
    scopes = ("https://www.googleapis.com/auth/contacts.readonly",)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [ResolveContact()]

    async def on_connected(self, ctx: ConnectorContext) -> dict[str, Any]:
        await _search(ctx, "")  # so that the first real search finds something
        return {}

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        await _search(ctx, "")
        return ToolResult(ok=True, content="Google Contacts is connected.")
