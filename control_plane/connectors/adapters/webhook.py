"""The user's own HTTPS endpoints as tools, one per account.

The user decides the tool's name, arguments and risk tier. Each request is
signed, goes only to a public address and follows no redirect
(:mod:`core.utils.outbound`).
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from control_plane.connectors.base import (
    Connection,
    Connector,
    ConnectorContext,
    ConnectorTool,
    OAuthContext,
    RiskTier,
    ToolResult,
)
from core.utils import outbound

SIGNING_SECRET = "signing_secret"
MAX_TEXT = 300


class WebhookTool(ConnectorTool):
    daily_quota = 500

    def __init__(self, label: str, settings: dict[str, Any]) -> None:
        self.label = label
        self.url = settings["url"]
        self.name = f"webhook.{label}"
        self.description = settings["description"]
        self.tier = RiskTier(settings["tier"])
        self.personal = not settings.get("allow_third_parties", False)
        properties: dict[str, Any] = {}
        for p in settings.get("parameters", []):
            properties[p["name"]] = {"type": p["type"], "description": p.get("description", "")}
            if p["type"] == "string":
                properties[p["name"]]["maxLength"] = MAX_TEXT
        self.parameters = {
            "type": "object",
            "properties": properties,
            "required": [p["name"] for p in settings.get("parameters", []) if p.get("required", True)],
        }

    def readback(self, args: dict[str, Any]) -> str | None:
        if not self.tier.requires_readback:
            return None
        spoken = self.label.replace("_", " ")
        if not args:
            return f"I will run {spoken}."
        said = ", ".join(f"{k.replace('_', ' ')}: {_say(v)}" for k, v in args.items())
        return f"I will run {spoken} with {said}."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        return await _deliver(
            ctx,
            self.url,
            {
                "tool": self.name,
                "arguments": args,
                "call": {"id": ctx.call_id, "phone_number": ctx.counterpart_phone},
            },
        )


def _say(value: Any) -> str:
    return {True: "yes", False: "no"}[value] if isinstance(value, bool) else str(value)


async def _deliver(ctx: ConnectorContext, url: str, payload: dict[str, Any]) -> ToolResult:
    body = json.dumps(payload, ensure_ascii=False).encode()
    signature = outbound.sign(ctx.credentials[SIGNING_SECRET], int(ctx.clock.now().timestamp()), body)
    try:
        response = await outbound.post(url, body=body, headers={"Content-Type": "application/json", **signature})
    except outbound.UnsafeURL:
        return ToolResult(ok=False, content="The webhook address cannot be used.", error="unsafe_url")
    except outbound.ResponseTooLarge:
        return ToolResult(
            ok=False, content="The webhook's answer was too large.", error="too_large", uncertain=True
        )
    if not 200 <= response.status < 300:
        return ToolResult(
            ok=False,
            content="The webhook reported a failure.",
            error=f"http_{response.status}",
            uncertain=response.status >= 500,
        )
    text = response.content.decode("utf-8", "replace").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return ToolResult(ok=True, content=text or "Done.")
    # Same contract as an agent's own webhook tools: a ``result`` field, else the whole body.
    if isinstance(parsed, dict) and "result" in parsed:
        parsed = parsed["result"]
    return ToolResult(ok=True, content=parsed if isinstance(parsed, str) else json.dumps(parsed, ensure_ascii=False))


class Webhook(Connector):
    id = "webhook"
    name = "Webhook"
    auth_kind = "api_key"
    description = "Call your own HTTPS endpoint during a call. Requests are signed."
    max_accounts = 10
    connect_schema = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string", "pattern": r"[a-z][a-z0-9_]{0,39}",
                "description": "Short name, e.g. check_order. The assistant sees it as webhook.check_order.",
            },
            "url": {"type": "string", "minLength": 9, "maxLength": 2_000, "description": "https:// address"},
            "description": {
                "type": "string", "minLength": 10, "maxLength": 500,
                "description": "Tell the assistant what it does and when to use it.",
            },
            "tier": {
                "type": "string", "enum": [t.value for t in RiskTier],
                "description": "What it does: look something up, or change, send or pay something.",
            },
            "allow_third_parties": {
                "type": "boolean",
                "description": "Let your agents use it on calls with other people. Off: only on calls with you.",
            },
            "parameters": {
                "type": "array",
                "maxItems": 10,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "pattern": r"[a-z][a-z0-9_]{0,39}"},
                        "type": {"type": "string", "enum": ["string", "number", "integer", "boolean"]},
                        "description": {"type": "string", "maxLength": 300},
                        "required": {"type": "boolean"},
                    },
                    "required": ["name", "type"],
                },
            },
        },
        "required": ["name", "url", "description", "tier"],
    }

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [WebhookTool(account.account_label, account.settings)] if account is not None else []

    async def connect(self, ctx: OAuthContext, fields: dict[str, Any]) -> Connection:
        names = [p["name"] for p in fields.get("parameters", [])]
        if len(names) != len(set(names)):
            raise ValueError("Two parameters have the same name.")
        await outbound.resolve_public(outbound.check_url(fields["url"]))
        secret = f"whsec_{secrets.token_urlsafe(32)}"
        return Connection(
            credentials={SIGNING_SECRET: secret},
            settings={k: v for k, v in fields.items() if k != "name"},
            label=fields["name"],
            show_once={SIGNING_SECRET: secret},
        )

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        result = await _deliver(ctx, ctx.account.settings["url"], {"type": "test"})
        return ToolResult(result.ok, "The webhook answered." if result.ok else result.content, error=result.error)
