"""The worker's client for the control plane's ``/internal/v1`` API.

LiveKit tells the worker only ``{call_id, call_token}`` (ARCHITECTURE A8).
Everything else - the plan, the provider keys, who answers an inbound call - is
fetched here while the phone rings, so each request gets a short timeout and a
couple of quick retries rather than a long wait.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from core.briefs.plan import CallPlan

logger = logging.getLogger(__name__)

TIMEOUT_S = 5.0
#: Waits before the second and third attempts.
RETRY_DELAYS_S = (0.25, 0.75)
#: For running a connector tool. Above the control plane's own limit for one (12 s).
TOOL_TIMEOUT_S = 14.0
#: For requests that only read or write our own database.
QUICK_TIMEOUT_S = 5.0
#: How long fetched provider keys are reused. Short, so a rotated key is picked
#: up; only helps when one worker process runs several jobs.
CREDENTIALS_TTL_S = 60.0


class ControlPlaneError(Exception):
    """The control plane refused a request or could not be reached."""

    def __init__(self, message: str, *, status: int | None = None, sent: bool = True) -> None:
        super().__init__(message)
        #: False when the request certainly never left.
        self.sent = sent
        #: HTTP status of the refusal; ``None`` when there was no answer.
        self.status = status


class ControlPlaneClient:
    _credentials: tuple[float, str, dict[str, str]] | None = None
    #: What is stored with the keys and is not secret, such as Azure's endpoint. Set with them.
    provider_options: dict[str, dict[str, Any]] = {}

    def __init__(
        self,
        base_url: str,
        service_token: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._headers = {"X-Service-Token": service_token} if service_token else {}
        self._transport = transport

    async def fetch_plan(self, call_id: str, call_token: str) -> CallPlan:
        body = await self._request("GET", f"/calls/{call_id}/plan", call_token=call_token)
        return CallPlan.from_wire(body)

    async def fetch_credentials(self) -> dict[str, str]:
        """Provider id → key."""
        cached = ControlPlaneClient._credentials
        if cached and cached[1] == self.base_url and time.monotonic() - cached[0] < CREDENTIALS_TTL_S:
            return cached[2]
        body = await self._request("GET", "/credentials")
        credentials = body["credentials"]
        ControlPlaneClient.provider_options = body.get("options") or {}
        ControlPlaneClient._credentials = (time.monotonic(), self.base_url, credentials)
        return credentials

    async def resolve_inbound(
        self, *, dialled: str, caller: str | None, room_name: str, sip_call_id: str | None
    ) -> tuple[CallPlan, str]:
        """Who answers: the plan and its call token.

        Not retried: each attempt that reaches the control plane creates a call.
        """
        body = await self._request(
            "POST",
            "/numbers/inbound/resolve",
            json={
                "dialled": dialled,
                "caller": caller,
                "room_name": room_name,
                "sip_call_id": sip_call_id,
            },
            retry=False,
        )
        return CallPlan.from_wire(body["plan"]), body["call_token"]

    async def report_ended(self, call_id: str, call_token: str, result: dict[str, Any]) -> None:
        await self._request(
            "POST", f"/calls/{call_id}/ended", call_token=call_token, json=result, retry=False
        )

    async def post_private(
        self, path: str, call_token: str, body: dict[str, Any], *, timeout_s: float = QUICK_TIMEOUT_S
    ) -> dict[str, Any]:
        """A request whose content must not reach a log line: tool arguments, PIN digits.

        Errors carry only the status. Not retried: it may have been done.
        """
        try:
            # httpx limits each phase; this limits the whole request.
            async with (
                asyncio.timeout(timeout_s),
                httpx.AsyncClient(timeout=timeout_s, transport=self._transport) as client,
            ):
                response = await client.post(
                    f"{self.base_url}/internal/v1{path}",
                    headers={**self._headers, "X-Call-Token": call_token},
                    json=body,
                )
        except (httpx.HTTPError, TimeoutError) as exc:
            never_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            raise ControlPlaneError(f"unreachable: {type(exc).__name__}", sent=not never_sent) from None
        if response.status_code >= 400:
            raise ControlPlaneError(f"HTTP {response.status_code}", status=response.status_code)
        return response.json()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        call_token: str | None = None,
        json: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> Any:
        headers = {**self._headers, **({"X-Call-Token": call_token} if call_token else {})}
        delays = RETRY_DELAYS_S if retry else ()
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
            for delay in (*delays, None):
                status: int | None = None
                try:
                    response = await client.request(
                        method, f"{self.base_url}/internal/v1{path}", headers=headers, json=json
                    )
                except httpx.HTTPError as exc:
                    problem = f"unreachable: {exc!r}"
                else:
                    if response.status_code < 400:
                        return response.json()
                    status = response.status_code
                    problem = f"HTTP {response.status_code} {response.text[:300]}"
                    if response.status_code < 500:
                        # Refused on purpose; asking again gets the same answer.
                        delay = None
                if delay is None:
                    raise ControlPlaneError(f"{method} {path}: {problem}", status=status)
                logger.warning("control plane %s %s: %s; retrying", method, path, problem)
                await asyncio.sleep(delay)
