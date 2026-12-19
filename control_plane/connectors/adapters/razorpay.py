"""Razorpay payment links. Razorpay sends the link; no card detail ever passes through a call.

Uses the platform's **test** keys unless the user connects their own.
https://razorpay.com/docs/api/payments/payment-links/create-standard/
"""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from control_plane.connectors.base import (
    AgentSetup,
    Connection,
    Connector,
    ConnectorContext,
    ConnectorTool,
    OAuthContext,
    ProviderUnauthorized,
    RiskTier,
    ToolResult,
)
from control_plane.connectors.http import ProviderError, check, json_object
from core.config.enums import Principal
from core.config.settings import get_settings

API = "https://api.razorpay.com/v1/payment_links/"
LINK_TTL = timedelta(days=3)
#: Links per day with the platform's keys, and with the user's own.
PLATFORM_QUOTA, OWN_QUOTA = 10, 100
#: For somebody other than the account's owner.
LINKS_PER_CALL = 2
CARD_NUMBER = re.compile(r"(?:\d[ -]?){12,18}\d")
#: Razorpay allows this many test-mode links per business, ever.
TEST_MODE_LINKS = 30
TEST_MODE_FULL = (
    "The shared Razorpay test account has used up its 30 payment links, so no more can be sent. "
    "The account owner can connect their own Razorpay keys in the dashboard."
)


def platform_keys() -> tuple[str, str] | None:
    """The shared keys. A live key is refused: money paid there would not reach the user."""
    settings = get_settings()
    key, secret = settings.platform_razorpay_key_id, settings.platform_razorpay_key_secret
    return (key, secret) if key and secret and key.startswith("rzp_test_") else None


def _shared_limit() -> tuple[str, int, str] | None:
    if (keys := platform_keys()) is None:
        return None
    # Per key, so that the owner switching to another test account starts afresh.
    key = hashlib.sha256(keys[0].encode()).hexdigest()[:16]
    return f"razorpay:test-links:{key}", TEST_MODE_LINKS, TEST_MODE_FULL


def _auth(credentials: dict[str, Any]) -> tuple[str, str]:
    if credentials.get("key_id"):
        return credentials["key_id"], credentials["key_secret"]
    if (keys := platform_keys()) is None:
        raise ProviderError(401)
    return keys


def _amount(args: dict[str, Any]) -> str:
    return f"{args['amount_rupees']:,.2f}".removesuffix(".00")


class CreatePaymentLink(ConnectorTool):
    name = "payment_link.create"
    description = (
        "Create a payment link and have it sent by SMS or email. Without a phone number or email it goes "
        "to the number on this call. The payment is made on the linked page only: never ask for, repeat or write "
        "down a card number, CVV, OTP or UPI PIN, and stop a caller who begins to say one."
    )
    tier = RiskTier.EXTERNAL_SEND
    personal = False
    third_party_opt_in = True
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            "amount_rupees": {"type": "number", "minimum": 1, "maximum": 100_000, "description": "Amount in INR."},
            "description": {
                "type": "string", "minLength": 1, "maxLength": 150, "description": "What the payment is for.",
            },
            "customer_name": {"type": "string", "minLength": 1, "maxLength": 80},
            "customer_phone": {
                "type": "string", "pattern": r"\+[0-9]{8,13}", "description": "With country code, e.g. +919812345678.",
            },
            "customer_email": {"type": "string", "pattern": r"[^@\s]+@[^@\s]+\.[^@\s]+", "maxLength": 120},
        },
        "required": ["amount_rupees", "description"],
    }

    def __init__(self, *, own_keys: bool = False, test_mode: bool = True) -> None:
        self.daily_quota = OWN_QUOTA if own_keys else PLATFORM_QUOTA
        self.shared_limit = None if own_keys else _shared_limit()
        self.test_mode = test_mode

    def for_agent(self, setup: AgentSetup) -> ConnectorTool | None:
        """Others get a link for themselves, up to the amount the owner allowed this agent."""
        limit = setup.actions.payment_limit_rupees
        if setup.owner and limit is None:
            return self
        if limit is None:
            return None
        tool = copy.copy(self)
        properties = dict(self.parameters["properties"])
        properties["amount_rupees"] = {
            **properties["amount_rupees"], "maximum": limit, "description": f"Amount in INR, at most {limit}.",
        }
        if not setup.owner:
            tool.call_quota = LINKS_PER_CALL
            del properties["customer_phone"], properties["customer_email"]
        tool.parameters = {**self.parameters, "properties": properties}
        return tool

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        if any(CARD_NUMBER.search(args.get(k) or "") for k in ("description", "customer_name")):
            return "Card numbers must never be taken on a call. Leave it out and tell the caller so."
        return None

    def readback(self, args: dict[str, Any]) -> str:
        to = [args[k] for k in ("customer_phone", "customer_email") if args.get(k)]
        name = f"{args['customer_name']}, " if args.get("customer_name") else ""
        return (
            f"I will send a {'test ' if self.test_mode else ''}payment link for {_amount(args)} rupees, for {args['description']}, "
            f"to {name}{' and '.join(to) or 'the number on this call'}."
        )

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        phone, email = args.get("customer_phone"), args.get("customer_email")
        if ctx.principal != Principal.USER and (email or (phone and phone != ctx.counterpart_phone)):
            # Somebody else on the line may only have a link sent to themselves.
            return ToolResult(
                ok=False, content="On this call the link can only go to the caller's own number.",
                error="recipient_not_allowed",
            )
        if not phone and not email:
            phone = ctx.counterpart_phone
            if not phone or not re.fullmatch(r"\+[0-9]{8,13}", phone):
                return ToolResult(ok=False, content="A phone number or email is needed.", error="no_recipient")

        customer = {"name": args.get("customer_name"), "contact": phone, "email": email}
        own_keys = bool(ctx.credentials.get("key_id"))
        response = await ctx.http.post(
            API,
            auth=_auth(ctx.credentials),
            json={
                "amount": round(args["amount_rupees"] * 100),  # paise
                "currency": "INR",
                "accept_partial": False,
                "description": args["description"],
                # Razorpay refuses a second link with the same one.
                "reference_id": ctx.action_id or uuid.uuid4().hex,
                "customer": {k: v for k, v in customer.items() if v},
                "notify": {"sms": bool(phone), "email": bool(email)},
                "reminder_enable": False,
                "expire_by": int((ctx.clock.now() + LINK_TTL).timestamp()),
                # How the paid webhook finds its way back.
                "notes": {"voxa_workspace": ctx.workspace_id, "voxa_call": ctx.call_id or ""},
            },
        )
        if response.status_code == 400:
            return ToolResult(ok=False, content="Razorpay did not accept those details.", error="http_400")
        link = json_object(_checked(response, own_keys))
        if not link.get("id"):
            raise ProviderError(response.status_code)
        sent = "The payment link was sent."
        if self.test_mode:
            sent += " It is a test link: no real money can be paid with it."
        return ToolResult(ok=True, content=sent, data={"id": link["id"]})


def _checked(response, own_keys: bool):  # noqa: ANN001, ANN202
    if response.status_code == 401 and not own_keys:
        raise ProviderError(401)  # the platform's keys, nothing the user could fix
    return check(response)


class RazorpayLinks(Connector):
    id = "razorpay_links"
    name = "Razorpay payment links"
    auth_kind = "platform"
    description = "Send UPI and card payment links during a call. Test mode unless you add your own keys."
    connect_schema = {
        "type": "object",
        "properties": {
            "key_id": {"type": "string", "pattern": r"rzp_(test|live)_[A-Za-z0-9]{6,40}", "description": "Your Key ID"},
            "key_secret": {"type": "string", "minLength": 8, "maxLength": 100, "description": "Your Key Secret"},
            "webhook_secret": {
                "type": "string", "minLength": 16, "maxLength": 200,
                "description": "Secret of your Razorpay webhook, to be told when a link is paid",
            },
        },
    }

    def configured(self, account=None) -> bool:  # noqa: ANN001
        own = bool(account is not None and (account.settings or {}).get("own_keys"))
        return own or platform_keys() is not None

    def tools(self, account=None):  # noqa: ANN001, ANN201
        settings = (account.settings if account is not None else None) or {}
        return [
            CreatePaymentLink(
                own_keys=bool(settings.get("own_keys")), test_mode=settings.get("mode") != "live"
            )
        ]

    async def connect(self, ctx: OAuthContext, fields: dict[str, Any]) -> Connection:
        if bool(fields.get("key_id")) != bool(fields.get("key_secret")):
            raise ValueError("Enter both the Key ID and the Key Secret, or neither.")
        if not fields.get("key_id"):
            if fields.get("webhook_secret"):
                raise ValueError("A webhook secret only works with your own keys.")
            if platform_keys() is None:
                raise ValueError("Enter your own Razorpay keys: this platform has none.")
            return Connection(settings={"own_keys": False, "mode": "test"})
        try:
            await self._probe(ctx.http, fields)
        except ProviderUnauthorized:
            raise ValueError("Razorpay did not accept these keys.") from None
        return Connection(
            credentials=dict(fields),
            settings={"own_keys": True, "mode": fields["key_id"].split("_")[1]},
        )

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        await self._probe(ctx.http, ctx.credentials)
        return ToolResult(ok=True, content="Razorpay is connected.")

    async def _probe(self, http, credentials: dict[str, Any]) -> None:  # noqa: ANN001
        _checked(await http.get(API, auth=_auth(credentials)), bool(credentials.get("key_id")))
