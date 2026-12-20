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

import asyncio
import contextlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from control_plane.compliance.permit import AttemptJournal, DialPermit, verify_permit
from core.briefs.outcome import REQUEST_TERMINATED, RINGING_TIMEOUT_S, call_status_for
from core.briefs.plan import CallPlan
from core.config.enums import CallStatus
from core.config.prompt import AGENT_NAME as _AGENT_NAME
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock
from core.utils.phone import to_e164

logger = logging.getLogger(__name__)

#: Re-exported: the worker registers under this name (defined in core, §1.2).
AGENT_NAME = _AGENT_NAME


class TelephonyError(Exception):
    """Dispatch failed."""


class DialAborted(TelephonyError):
    """The permit was already used, the call cancelled, or the lease lost. Nothing was dialled."""


class DialUnresolved(TelephonyError):
    """The SIP request was sent and its answer lost. The phone may be ringing or answered.

    The attempt stays ``sip_requested``: the worker's report or the reconciler
    settles it, and it is never dialled again.
    """


@dataclass
class DispatchResult:
    room_name: str
    call_id: str
    sip_call_id: str | None = None
    dispatch_id: str | None = None


def normalise_number(raw: str) -> str:
    """Coerce user input into E.164 (:mod:`core.utils.phone`), or explain why it cannot be."""
    number = to_e164(raw)
    if number is None:
        raise TelephonyError(
            f"'{raw}' is not a phone number we can read. Give ten digits for an Indian number, "
            "or the country code for another one, e.g. +14155551234."
        )
    return number


def build_room_name(call_id: str) -> str:
    """Unguessable, and free of the callee's number (A8).

    Room names appear in LiveKit's dashboard, logs and webhooks. The call id is
    a random UUID, so its prefix carries no information about the call.
    """
    return f"call-{call_id[:12]}"


def job_metadata(call_id: str, call_token: str) -> str:
    """All that LiveKit is told about a call (A8).

    The worker exchanges this for the plan and the provider keys at
    ``/internal/v1``. Do not add fields: job metadata is readable by anyone with
    access to the LiveKit project.
    """
    return json.dumps({"call_id": call_id, "call_token": call_token})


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

    def dial_client(self) -> Any:
        """A LiveKit client for one dial; close it afterwards.

        ``failover=False`` matters. The SDK otherwise replays a request up to
        three times on LiveKit Cloud after a 5xx or a timeout, and replaying
        ``create_sip_participant`` rings the person again.
        """
        from livekit import api

        if not self.settings.livekit_configured:
            raise TelephonyError("LiveKit is not configured.")
        return api.LiveKitAPI(
            url=self.settings.livekit_url,
            api_key=self.settings.livekit_api_key,
            api_secret=self.settings.livekit_api_secret,
            failover=False,
        )

    async def room_exists(self, room_name: str) -> bool | None:
        """Whether LiveKit still has the room; ``None`` when it could not be asked."""
        if self.settings.fake_telephony or not self.settings.livekit_configured:
            return None
        from livekit import api

        try:
            found = await self._client().room.list_rooms(api.ListRoomsRequest(names=[room_name]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not look up room %s: %s", room_name, exc)
            return None
        return bool(found.rooms)

    # -- inbound -----------------------------------------------------------
    #
    # Outbound and inbound are near-mirror images with one crucial difference:
    # outbound, *we* know the call is coming and hand the worker a token for its
    # plan up front. Inbound, the carrier tells LiveKit and LiveKit tells us,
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
                {
                    "id": t.sip_trunk_id,
                    "name": t.name,
                    "numbers": list(t.numbers),
                    "allowed_addresses": list(t.allowed_addresses),
                    "auth": bool(t.auth_username),
                }
                for t in trunks.items
            ],
            "rules": [
                {
                    "id": r.sip_dispatch_rule_id,
                    "name": r.name,
                    "trunk_ids": list(r.trunk_ids),
                    "agents": [a.agent_name for a in r.room_config.agents],
                }
                for r in rules.items
            ],
        }

    async def allow_addresses(self, trunk_id: str, addresses: list[str]) -> list[str]:
        """Let only these addresses send calls to an inbound trunk. Returns what is set now."""
        from livekit.protocol.models import ListUpdate
        from livekit.protocol.sip import SIPInboundTrunkUpdate, UpdateSIPInboundTrunkRequest

        trunk = await self._client().sip.update_sip_inbound_trunk(
            UpdateSIPInboundTrunkRequest(
                sip_trunk_id=trunk_id,
                update=SIPInboundTrunkUpdate(allowed_addresses=ListUpdate(set=addresses)),
            )
        )
        return list(trunk.allowed_addresses)

    async def hangup(self, room_name: str) -> bool:
        """Force a call to end by deleting its room. Never raises.

        False: LiveKit did not do it, so the call may go on.
        """
        from livekit import api

        try:
            await self._client().room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "code", None) == api.TwirpErrorCode.NOT_FOUND:
                return True
            logger.warning("could not delete room %s: %s", room_name, exc)
            return False
        return True

    async def create_web_room(self, call_id: str) -> DispatchResult:
        """Provision a room for a browser test call (no PSTN leg)."""
        from livekit import api

        room_name = build_room_name(call_id)
        client = self._client()
        await client.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=300))
        return DispatchResult(room_name=room_name, call_id=call_id)

    async def dispatch_agent(
        self,
        *,
        room_name: str,
        call_id: str,
        call_token: str,
    ) -> DispatchResult:
        """Put a worker into an existing room, with no telephony leg.

        This is the first half of a phone dial on its own. A browser call has no
        SIP participant to bridge - the person is already in the room over
        WebRTC - so the dispatch is the entire job.

        **The ordering is deliberately the reverse of a phone call.** On PSTN
        the worker must be dispatched first, before the callee answers, or they
        pick up to dead air. In the browser the person joins first and this is
        called afterwards: the agent greets the moment it connects, and a
        greeting delivered to an empty room is simply lost - the prospect clicks
        "talk" and hears silence.
        """
        from livekit import api

        try:
            dispatch = await self._client().agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name=AGENT_NAME,
                    room=room_name,
                    metadata=job_metadata(call_id, call_token),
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


#: How often a ringing phone checks that the call is still wanted (§5.4).
CANCEL_POLL_S = 1.0
#: How long a cancelled SIP request may take to come back once its room is gone.
CANCEL_GRACE_S = 5.0


class LiveKitDialBackend:
    """Real dials: the five steps of §5.2, each journalled.

    A failure before step 4 means nothing was dialled, so it cleans up and
    abandons the attempt. From step 4 on the phone may have rung, so nothing is
    retried and a lost response is left unresolved rather than guessed at.
    """

    async def place_call(
        self, permit: DialPermit, plan: CallPlan, journal: AttemptJournal
    ) -> DispatchResult:
        settings = telephony.settings
        if settings.fake_telephony:
            # Never a real call from tests or a fake-backend environment (§1.1 rule 7).
            raise TelephonyError("telephony backend is fake: refusing to place a real call")
        trunk_id = plan.outbound_trunk_id or settings.sip_trunk_id
        if not trunk_id:
            raise TelephonyError("SIP_TRUNK_ID is not set - outbound calls cannot be placed.")
        if not plan.caller_id_e164:
            raise TelephonyError("the plan names no number to call from")
        if not plan.call_token:
            raise TelephonyError("the plan has no call token, so no worker could fetch it")
        client = telephony.dial_client()
        try:
            return await self._dial(client, trunk_id, permit, plan, journal)
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _dial(
        self, client: Any, trunk_id: str, permit: DialPermit, plan: CallPlan, journal: AttemptJournal
    ) -> DispatchResult:
        from livekit import api

        room = build_room_name(plan.call_id)
        if not await journal.consume_permit(permit):  # 1
            raise DialAborted(f"call {plan.call_id}: permit not consumable (replay, cancel or lost lease)")

        # Worker first, so it is in the room before the callee answers.
        try:
            dispatch = await client.agent_dispatch.create_dispatch(  # 2
                api.CreateAgentDispatchRequest(
                    agent_name=AGENT_NAME, room=room, metadata=job_metadata(plan.call_id, plan.call_token)
                )
            )
        except Exception as exc:  # noqa: BLE001
            # It may have been created all the same.
            await telephony.hangup(room)
            await journal.mark_abandoned("dispatch_failed")
            raise TelephonyError(f"could not dispatch the agent: {exc}") from exc

        result = DispatchResult(
            room_name=room, call_id=plan.call_id, dispatch_id=getattr(dispatch, "id", None)
        )
        try:
            await journal.record_dispatch(result.dispatch_id, room)
            wanted = await journal.still_wanted()  # 3
            if wanted:
                await journal.mark_sip_requested()  # 4
        except Exception:
            # A worker is waiting in a room nobody will be called into.
            await telephony.hangup(room)
            raise
        if not wanted:
            await telephony.hangup(room)
            await journal.mark_abandoned("cancelled")
            return result

        status, code, result.sip_call_id = await self._ring(client, trunk_id, plan, room, journal)  # 5
        answered = status == "answered"
        if not answered:
            await telephony.hangup(room)
        await journal.record_sip_outcome(
            answered=answered, sip_call_id=result.sip_call_id, call_status=status, sip_status_code=code
        )
        logger.info("call %s: dialled, %s (SIP %s)", plan.call_id, status, code)
        return result

    async def _ring(
        self, client: Any, trunk_id: str, plan: CallPlan, room: str, journal: AttemptJournal
    ) -> tuple[str, int | None, str | None]:
        """Send the one SIP request and wait for its result: ``(status, code, sip_call_id)``.

        Hangs up when the call stops being wanted while it rings. The code is
        then None, unless the callee's own answer was already on its way.
        """
        from google.protobuf.duration_pb2 import Duration
        from livekit import api

        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk_id,
            sip_call_to=plan.phone,
            # Named, or LiveKit picks any number of the trunk.
            sip_number=plan.caller_id_e164,
            room_name=room,
            participant_identity=f"caller-{plan.call_id[:8]}",
            participant_name="Caller",
            wait_until_answered=True,
            ringing_timeout=Duration(seconds=int(RINGING_TIMEOUT_S)),
            # A backstop for a worker that died without hanging up.
            max_call_duration=Duration(seconds=plan.max_duration_s + 60),
        )
        dial = asyncio.ensure_future(
            # The SDK's own margin over the ringing time is 2 s.
            client.sip.create_sip_participant(request, timeout=RINGING_TIMEOUT_S + 15)
        )
        cancelled = False
        try:
            while not (await asyncio.wait({dial}, timeout=CANCEL_POLL_S))[0]:
                try:
                    wanted = await journal.still_wanted()
                except Exception:  # noqa: BLE001 - a database blip must not drop the call
                    logger.warning("call %s: could not check for a cancel", plan.call_id, exc_info=True)
                    continue
                if not wanted:
                    logger.info("call %s: cancelled while ringing", plan.call_id)
                    cancelled = True
                    await telephony.hangup(room)
                    if not (await asyncio.wait({dial}, timeout=CANCEL_GRACE_S))[0]:
                        return CallStatus.NO_ANSWER, None, None
                    break
            return call_status_for(200), 200, dial.result().sip_call_id
        except api.TwirpError as exc:
            code = getattr(exc, "sip_status_code", None)
            if cancelled and code in (None, REQUEST_TERMINATED):
                return CallStatus.NO_ANSWER, None, None
            if code is not None:
                return call_status_for(code), code, None
            if exc.code == api.TwirpErrorCode.DEADLINE_EXCEEDED:
                return call_status_for(408), 408, None  # rang out
            if 400 <= exc.status < 500:
                logger.error("call %s: LiveKit refused the dial: %s", plan.call_id, exc)
                return CallStatus.FAILED, None, None
            raise DialUnresolved(f"call {plan.call_id}: LiveKit failed during the dial: {exc}") from exc
        except Exception as exc:
            if cancelled:
                return CallStatus.NO_ANSWER, None, None
            raise DialUnresolved(f"call {plan.call_id}: no answer from LiveKit: {exc!r}") from exc
        finally:
            if not dial.done():
                dial.cancel()
            # Nobody else will look at it.
            dial.add_done_callback(lambda task: task.cancelled() or task.exception())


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
    call, phone and caller ID) before the backend runs the journal steps; single use is
    the journal's atomic consume. Raises
    :class:`~control_plane.compliance.permit.PermitInvalid` without touching
    the network when the permit does not hold.

    ``clock`` must be the one the gate issued the permit with (``DialRequest.now``);
    the sim harness passes its ``FakeClock`` to both.
    """
    verify_permit(
        permit, call_id=plan.call_id, phone=plan.phone, caller_id=plan.caller_id_e164, now=clock.now()
    )
    return await get_dial_backend().place_call(permit, plan, journal)


def new_call_id() -> str:
    return str(uuid.uuid4())
