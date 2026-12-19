"""Spotify playback on the user's own devices. Needs Premium and a device that is on.

Uses the PKCE flow, which takes no client secret.
https://developer.spotify.com/documentation/web-api
"""

from __future__ import annotations

from typing import Any

import httpx

from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import check, json_object
from control_plane.connectors.oauth2 import OAuth2Connector
from core.config.settings import get_settings

API = "https://api.spotify.com/v1"

_TRACK = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 120, "description": "Song, optionally with the artist."}
    },
    "required": ["query"],
}


def _auth(ctx: ConnectorContext) -> dict[str, str]:
    return {"Authorization": f"Bearer {ctx.credentials['access_token']}"}


def _refusal(response: httpx.Response) -> ToolResult | None:
    """The ordinary reasons Spotify says no, in words the caller can act on."""
    if response.status_code == 404:
        return ToolResult(
            ok=False, error="no_active_device",
            content="No Spotify device is active. Ask them to open Spotify and play something for a moment first.",
        )
    if response.status_code == 403:
        return ToolResult(
            ok=False, error="forbidden", content="Spotify refused. Controlling playback needs Spotify Premium."
        )
    if response.status_code == 429:
        return ToolResult(ok=False, error="rate_limited", content="Spotify is busy. Try again in a minute.")
    check(response)
    return None


async def _find(ctx: ConnectorContext, query: str) -> tuple[str, str] | ToolResult:
    ctx.acting = False  # only looking: a failure here has played nothing
    response = await ctx.http.get(
        f"{API}/search", params={"q": query, "type": "track", "limit": 1}, headers=_auth(ctx)
    )
    if response.status_code in (403, 429) and (refused := _refusal(response)):
        return refused
    items = (json_object(check(response)).get("tracks") or {}).get("items") or []
    if not items:
        return ToolResult(ok=False, error="not_found", content="Spotify has no song like that.")
    track = items[0]
    artists = ", ".join(a.get("name", "") for a in track.get("artists") or [])
    ctx.acting = True
    return track["uri"], f"{track.get('name', 'the song')} by {artists}"


class Play(ConnectorTool):
    name = "spotify.play"
    description = "Play a song on the account owner's Spotify."
    tier = RiskTier.WRITE
    parameters = _TRACK

    def readback(self, args: dict[str, Any]) -> str:
        return f"I will play {args['query']} on your Spotify."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        found = await _find(ctx, args["query"])
        if isinstance(found, ToolResult):
            return found
        uri, title = found
        response = await ctx.http.put(f"{API}/me/player/play", json={"uris": [uri]}, headers=_auth(ctx))
        return _refusal(response) or ToolResult(ok=True, content=f"Playing {title}.")


class Queue(ConnectorTool):
    name = "spotify.queue"
    description = "Add a song to the queue on the account owner's Spotify."
    tier = RiskTier.WRITE
    parameters = _TRACK

    def readback(self, args: dict[str, Any]) -> str:
        return f"I will add {args['query']} to your Spotify queue."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        found = await _find(ctx, args["query"])
        if isinstance(found, ToolResult):
            return found
        uri, title = found
        response = await ctx.http.post(f"{API}/me/player/queue", params={"uri": uri}, headers=_auth(ctx))
        return _refusal(response) or ToolResult(ok=True, content=f"Added {title} to the queue.")


class Pause(ConnectorTool):
    name = "spotify.pause"
    description = "Pause the account owner's Spotify."
    tier = RiskTier.WRITE
    returns_content = False

    def readback(self, args: dict[str, Any]) -> str:
        return "I will pause your Spotify."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        response = await ctx.http.put(f"{API}/me/player/pause", headers=_auth(ctx))
        return _refusal(response) or ToolResult(ok=True, content="Spotify is paused.")


class Spotify(OAuth2Connector):
    id = "spotify"
    name = "Spotify"
    #: Off by default: Spotify's terms restrict commercial streaming integrations.
    flag = "connector_spotify"
    description = "Play, queue and pause music on your Spotify. Needs Spotify Premium."
    scopes = ("user-modify-playback-state", "user-read-playback-state")
    authorize_url = "https://accounts.spotify.com/authorize"
    token_url = "https://accounts.spotify.com/api/token"

    def client_id(self) -> str | None:
        return get_settings().spotify_client_id

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [Play(), Queue(), Pause()]

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        response = await ctx.http.get(f"{API}/me/player/devices", headers=_auth(ctx))
        if refused := _refusal(response):
            return refused
        active = json_object(response).get("devices") or []
        return ToolResult(ok=True, content="Spotify is connected." + ("" if active else " No device is on right now."))
