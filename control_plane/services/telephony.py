"""Telephony dispatch.

Places outbound calls by asking LiveKit to (a) dispatch an agent worker into a
room and (b) bridge a SIP participant into that same room. The engine then does
everything else.

Order matters and is a common source of "the caller answered and heard silence":
the agent job is dispatched **first** so a worker is already in the room when
the callee picks up. Creating the SIP participant first races the worker's
startup, and the caller hears dead air until it wins.

``livekit-api`` is imported lazily so the control plane still starts - and the
dashboard still works - on a machine where it is not installed.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from control_plane.compliance.permit import AttemptJournal, DialPermit, verify_permit
from core.briefs.plan import CallPlan
from core.config.prompt import AGENT_NAME as _AGENT_NAME
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: Re-exported: the worker registers under this name (defined in core, §1.2).
AGENT_NAME = _AGENT_NAME

_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


class TelephonyError(Exception):
    """Dispatch failed."""


@dataclass
class DispatchResult:
    room_name: str
    call_id: str
    sip_call_id: str | None = None
    dispatch_id: str | None = None


def normalise_number(raw: str) -> str:
    """Coerce user input into E.164, or explain why it cannot be.

    Operators paste numbers with spaces, dashes and brackets; a demo that
    rejects "+91 98765 43210" looks broken.
    """
    cleaned = re.sub(r"[\s\-().]", "", (raw or "").strip())
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        raise TelephonyError(
            f"'{raw}' is missing a country code. Use E.164 format, e.g. +14155551234."
        )
    if not _E164.fullmatch(cleaned):
        raise TelephonyError(f"'{raw}' is not a valid E.164 phone number.")
    return cleaned


def build_room_name(phone_number: str, call_id: str) -> str:
    """Room names must be stable, unique and safe for a URL path."""
    digits = re.sub(r"\D", "", phone_number)[-10:] or "web"
    return f"call-{digits}-{call_id[:8]}"


class TelephonyClient:
    """Thin wrapper over the LiveKit SIP and agent-dispatch APIs."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._api: Any = None

    @property
    def configured(self) -> bool:
        return self.settings.livekit_configured and bool(self.settings.sip_trunk_id)

    def _client(self) -> Any:
        if self._api is None:
            try:
                from livekit import api
            except ImportError as exc:  # pragma: no cover - dependency guard
                raise TelephonyError(
                    "livekit-api is not installed. Run: pip install livekit-api"
                ) from exc
            if not self.settings.livekit_configured:
                raise TelephonyError(
                    "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY "
                    "and LIVEKIT_API_SECRET."
                )
            self._api = api.LiveKitAPI(
                url=self.settings.livekit_url,
                api_key=self.settings.livekit_api_key,
                api_secret=self.settings.livekit_api_secret,
            )
        return self._api

    async def place_call(
        self,
        *,
        phone_number: str,
        call_id: str,
        agent_config: dict[str, Any],
        variables: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        credentials: dict[str, str] | None = None,
    ) -> DispatchResult:
        """Dispatch a worker and bridge the callee into its room.

        Legacy dial path, kept for ``launch()`` until the journalled dialer
        (W0-3/F2) replaces it; new code calls the module-level
        :func:`place_call`.
        """
        from livekit import api

        if self.settings.fake_telephony:
            # Never a real call from tests or a fake-backend environment (§1.1 rule 7).
            raise TelephonyError("telephony backend is fake: refusing to place a real call")
        if not self.settings.sip_trunk_id:
            raise TelephonyError("SIP_TRUNK_ID is not set - outbound calls cannot be placed.")

        number = normalise_number(phone_number)
        room_name = build_room_name(number, call_id)

        # Everything the worker needs to run the call without a database round
        # trip on the critical path.
        job_metadata = json.dumps(
            {
                "call_id": call_id,
                "phone_number": number,
                "direction": "outbound",
                "agent_config": agent_config,
                "variables": variables or {},
                "metadata": metadata or {},
                "credentials": credentials or {},
            }
        )

        client = self._client()
        dispatch_id: str | None = None

        try:
            # 1. Worker first, so it is in the room before the callee answers.
            dispatch = await client.agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name=AGENT_NAME, room=room_name, metadata=job_metadata
                )
            )
            dispatch_id = getattr(dispatch, "id", None)
            logger.info("call %s: dispatched agent to room %s", call_id, room_name)

            # 2. Now dial. `wait_until_answered=False` returns immediately so
            #    the API is not blocked for the length of the ring.
            sip = await client.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    sip_trunk_id=self.settings.sip_trunk_id,
                    sip_call_to=number,
                    room_name=room_name,
                    participant_identity=f"caller-{call_id[:8]}",
                    participant_name="Caller",
                    wait_until_answered=False,
                )
            )
            logger.info("call %s: dialing %s", call_id, number)

        except TelephonyError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("call %s: dispatch failed", call_id)
            raise TelephonyError(f"could not place call: {exc}") from exc

        return DispatchResult(
            room_name=room_name,
            call_id=call_id,
            sip_call_id=getattr(sip, "sip_call_id", None),
            dispatch_id=dispatch_id,
        )

    # -- inbound -----------------------------------------------------------
    #
    # Outbound and inbound are near-mirror images with one crucial difference:
    # outbound, *we* know the call is coming and hand the worker everything it
    # needs up front. Inbound, the carrier tells LiveKit and LiveKit tells us,
    # so the worker starts knowing only which number was dialled and has to ask
    # the control plane who should answer. That lookup lives in
    # ``control_plane.services.inbound``.

    async def create_inbound_trunk(
        self,
        *,
        name: str,
        numbers: list[str],
        allowed_addresses: list[str] | None = None,
        auth_username: str | None = None,
        auth_password: str | None = None,
    ) -> str:
        """Create the trunk the carrier delivers calls to. Returns its id."""
        from livekit.protocol.sip import CreateSIPInboundTrunkRequest, SIPInboundTrunkInfo

        trunk = SIPInboundTrunkInfo(
            name=name,
            numbers=numbers,
            # Restricting to the carrier's signalling IPs is the difference
            # between a trunk only they can use and one anyone on the internet
            # can dial through at your expense.
            allowed_addresses=allowed_addresses or [],
        )
        if auth_username:
            trunk.auth_username = auth_username
        if auth_password:
            trunk.auth_password = auth_password

        created = await self._client().sip.create_sip_inbound_trunk(
            CreateSIPInboundTrunkRequest(trunk=trunk)
        )
        logger.info("created inbound trunk %s for %s", created.sip_trunk_id, ", ".join(numbers))
        return created.sip_trunk_id

    async def create_dispatch_rule(
        self, *, trunk_ids: list[str], room_prefix: str = "inbound", name: str = "Inbound"
    ) -> str:
        """Route inbound calls into their own room, with our worker in it.

        ``SIPDispatchRuleIndividual`` gives every caller a private room, which
        is what a receptionist needs - the alternative puts two simultaneous
        callers into the same conversation.

        The rule carries a ``RoomAgentDispatch`` for our agent name because the
        worker registers with an explicit ``agent_name``; without it LiveKit
        creates the room and nobody joins, and the caller hears silence.
        """
        from livekit.protocol.agent_dispatch import RoomAgentDispatch
        from livekit.protocol.room import RoomConfiguration
        from livekit.protocol.sip import (
            CreateSIPDispatchRuleRequest,
            SIPDispatchRule,
            SIPDispatchRuleIndividual,
        )

        rule = await self._client().sip.create_sip_dispatch_rule(
            CreateSIPDispatchRuleRequest(
                name=name,
                trunk_ids=trunk_ids,
                rule=SIPDispatchRule(
                    dispatch_rule_individual=SIPDispatchRuleIndividual(room_prefix=room_prefix)
                ),
                room_config=RoomConfiguration(
                    agents=[RoomAgentDispatch(agent_name=AGENT_NAME)]
                ),
            )
        )
        logger.info("created dispatch rule %s -> agent %s", rule.sip_dispatch_rule_id, AGENT_NAME)
        return rule.sip_dispatch_rule_id

    async def list_inbound(self) -> dict[str, list[dict[str, Any]]]:
        """Inbound trunks and dispatch rules, for the setup checklist."""
        from livekit import api

        client = self._client()
        trunks = await client.sip.list_sip_inbound_trunk(api.ListSIPInboundTrunkRequest())
        rules = await client.sip.list_sip_dispatch_rule(api.ListSIPDispatchRuleRequest())
        return {
            "trunks": [
                {"id": t.sip_trunk_id, "name": t.name, "numbers": list(t.numbers)}
                for t in trunks.items
            ],
            "rules": [
                {
                    "id": r.sip_dispatch_rule_id,
                    "name": r.name,
                    "trunk_ids": list(r.trunk_ids),
                }
                for r in rules.items
            ],
        }

    async def hangup(self, room_name: str) -> None:
        """Force a call to end by deleting its room."""
        from livekit import api

        try:
            await self._client().room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not delete room %s: %s", room_name, exc)

    async def create_web_room(self, call_id: str) -> DispatchResult:
        """Provision a room for a browser test call (no PSTN leg)."""
        from livekit import api

        room_name = f"web-{call_id[:8]}"
        client = self._client()
        await client.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=300))
        return DispatchResult(room_name=room_name, call_id=call_id)

    async def dispatch_agent(
        self,
        *,
        room_name: str,
        call_id: str,
        agent_config: dict[str, Any],
        variables: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        credentials: dict[str, str] | None = None,
    ) -> DispatchResult:
        """Put a worker into an existing room, with no telephony leg.

        This is step 1 of :meth:`place_call` on its own. A browser call has no
        SIP participant to bridge - the person is already in the room over
        WebRTC - so the dispatch is the entire job.

        **The ordering is deliberately the reverse of a phone call.** On PSTN
        the worker must be dispatched first, before the callee answers, or they
        pick up to dead air. In the browser the person joins first and this is
        called afterwards: the agent greets the moment it connects, and a
        greeting delivered to an empty room is simply lost - the prospect clicks
        "talk" and hears silence.

        No ``phone_number`` goes into the payload. The worker keys off
        ``agent_config`` being present to know the job was pushed to it, so a
        web dispatch takes the same path as an outbound call and never waits for
        a SIP participant that is not coming.
        """
        from livekit import api

        job_metadata = json.dumps(
            {
                "call_id": call_id,
                "direction": "web",
                "agent_config": agent_config,
                "variables": variables or {},
                "metadata": {**(metadata or {}), "channel": "web"},
                "credentials": credentials or {},
            }
        )

        try:
            dispatch = await self._client().agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name=AGENT_NAME, room=room_name, metadata=job_metadata
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("web call %s: dispatch failed", call_id)
            raise TelephonyError(f"could not start the agent: {exc}") from exc

        logger.info("web call %s: dispatched agent to room %s", call_id, room_name)
        return DispatchResult(
            room_name=room_name, call_id=call_id, dispatch_id=getattr(dispatch, "id", None)
        )

    async def access_token(self, room_name: str, identity: str) -> str:
        """Mint a browser join token for the web test-call widget."""
        from livekit import api

        if not self.settings.livekit_configured:
            raise TelephonyError("LiveKit is not configured.")

        return (
            api.AccessToken(self.settings.livekit_api_key, self.settings.livekit_api_secret)
            .with_identity(identity)
            .with_name("Web Tester")
            .with_grants(
                api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=True)
            )
            .to_jwt()
        )

    async def aclose(self) -> None:
        if self._api is not None:
            with_close = getattr(self._api, "aclose", None)
            if with_close:
                await with_close()
            self._api = None


telephony = TelephonyClient()


# --------------------------------------------------------------------------- #
#  Frozen contract: the journalled dial (ARCHITECTURE §5.2, §15.1)
# --------------------------------------------------------------------------- #


class DialBackend(Protocol):
    """Something that can execute the five journal steps of §5.2.

    ``LiveKitDialBackend`` (W0-3/F2) talks to LiveKit; ``FakeTelephony``
    (W0-5, ``control_plane/sim``) drives the same journal with scripted
    outcomes and crash points.
    """

    async def place_call(
        self, permit: DialPermit, plan: CallPlan, journal: AttemptJournal
    ) -> DispatchResult: ...


class LiveKitDialBackend:
    """Real dials. The step implementation belongs to W0-3/F2 (``telephony.py`` internals).

    Steps, each journalled before/after (never retry step 5):
    consume permit → ``create_dispatch`` → ``still_wanted`` → mark
    ``sip_requested`` → ``create_sip_participant(wait_until_answered=True,
    ringing_timeout=30s)`` → record outcome (486/600 busy; 408/480/487/timeout
    no_answer; else failed) and delete the room on non-answer.
    """

    async def place_call(
        self, permit: DialPermit, plan: CallPlan, journal: AttemptJournal
    ) -> DispatchResult:
        raise NotImplementedError("the journalled LiveKit dial lands in W0-3 / F2")


_backends: dict[str, DialBackend] = {"livekit": LiveKitDialBackend()}


def register_dial_backend(name: str, backend: DialBackend) -> None:
    """Install a backend, e.g. ``register_dial_backend("fake", FakeTelephony())``."""
    _backends[name] = backend


def get_dial_backend() -> DialBackend:
    """The backend selected by ``TELEPHONY_BACKEND``; always ``fake`` under pytest."""
    name = "fake" if get_settings().fake_telephony else get_settings().telephony_backend.lower()
    try:
        return _backends[name]
    except KeyError:
        raise TelephonyError(f"no dial backend registered for {name!r}") from None


async def place_call(
    permit: DialPermit,
    plan: CallPlan,
    journal: AttemptJournal,
    *,
    clock: Clock = system_clock,
) -> DispatchResult:
    """Place one journalled PSTN dial. **Frozen signature** (W0-1).

    The only caller is the dialer (``scheduler``) and ``sim/`` (§6.8 AST test).
    The permit is verified here (signature, expiry ≤ 120 s, bound to this
    call and phone) before the backend runs the journal steps; single use is
    the journal's atomic consume. Raises
    :class:`~control_plane.compliance.permit.PermitInvalid` without touching
    the network when the permit does not hold.

    ``clock`` must be the one the gate issued the permit with (``DialRequest.now``);
    the sim harness passes its ``FakeClock`` to both.
    """
    verify_permit(permit, call_id=plan.call_id, phone=plan.phone, now=clock.now())
    return await get_dial_backend().place_call(permit, plan, journal)


def new_call_id() -> str:
    return str(uuid.uuid4())
