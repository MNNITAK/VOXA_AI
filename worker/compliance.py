"""What a live call must ask or tell the control plane: transfers, opt-outs, the disclosure (ARCHITECTURE §6).

Nothing is decided here. If the control plane cannot be reached, a transfer does
not happen, and an opt-out is read from the transcript when the call is stored.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from core.briefs.plan import CallPlan
from core.engine.events import Event, EventType
from core.engine.session import VoiceSession
from core.engine.tools.builtins import allow_calls, opt_out
from core.nlp import optout, reconsent
from worker.bridge import RETRY_DELAYS_S, ControlPlaneClient, ControlPlaneError
from worker.transport import LiveKitTransport

logger = logging.getLogger(__name__)



class OptOutDesk:
    """Handler of the ``opt_out`` builtin for one call."""

    def __init__(
        self, session: VoiceSession, client: ControlPlaneClient, call_id: str, call_token: str
    ) -> None:
        self._session, self._client = session, client
        self._call_id, self._call_token = call_id, call_token
        #: "unsure" or "clear": the request the agent has been told about.
        self._noted = ""
        self._recorded = False

    def _question(self) -> str:
        return optout.question_for(self._session.context.active_language)

    def on_turn(self, event: Event) -> None:
        """A phrase only makes the agent ask; it stores nothing. It asks once, and
        again if "not now" is followed by a clear request."""
        text = str(event.data.get("text") or "")
        heard = "clear" if optout.asks_clearly(text) else "unsure" if optout.asks_to_stop(text) else ""
        if not heard or self._noted in (heard, "clear"):
            return
        self._noted = heard
        self._session.add_system_note(
            "The caller may be asking not to be called again. Ask them, word for word: "
            f'"{self._question()}" Then call {opt_out.NAME}.'
        )

    async def handle(self, arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG002
        done = "It is recorded. Tell the caller that Voxa will not call this number again, then say goodbye."
        if self._recorded:
            return done
        heard = optout.read((str(e.speaker), e.text) for e in self._session.context.transcript)
        if heard.verdict == "refused":
            return "The caller does not want to stop all calls, so nothing was changed. Carry on."
        # A request that got an unclear answer, or a no, still stops this workspace.
        answered = bool(heard.reply)
        if heard.verdict != "confirmed" and not answered:
            return (
                f'Nothing is recorded yet. Ask the caller, word for word: "{self._question()}" '
                f"After they answer, call {opt_out.NAME} again."
            )
        try:
            answer = await self._client.post_private(
                "/optout",
                self._call_token,
                {
                    "call_id": self._call_id,
                    "confirmed": heard.verdict == "confirmed",
                    "question": heard.question[:1_000],
                    "reply": heard.reply[:2_000],
                },
            )
        except ControlPlaneError as exc:
            logger.error("call %s: opt-out not recorded yet: %s", self._call_id, exc)
            return "Tell the caller their request is noted and will be recorded when this call ends."
        self._recorded = answer.get("scope") == "platform"
        return done if self._recorded else "Tell the caller we will not call them again from this account."


class ConsentDesk:
    """Handler of the ``allow_calls`` builtin: the opposite request, by somebody who called us."""

    def __init__(
        self, session: VoiceSession, client: ControlPlaneClient, call_id: str, call_token: str
    ) -> None:
        self._session, self._client = session, client
        self._call_id, self._call_token = call_id, call_token

    async def handle(self, arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG002
        question, reply = reconsent.read((str(e.speaker), e.text) for e in self._session.context.transcript)
        if not reply:
            wanted = reconsent.question_for(self._session.context.active_language)
            return (
                f'Nothing is changed yet. Ask the caller, word for word: "{wanted}" '
                f"After they answer, call {allow_calls.NAME} again."
            )
        if not reconsent.agrees(question, reply):
            return "That was not a clear yes, so nothing was changed. Ask once more, or leave it."
        try:
            await self._client.post_private(
                "/reconsent",
                self._call_token,
                {"call_id": self._call_id, "question": question[:1_000], "reply": reply[:2_000]},
            )
        except ControlPlaneError as exc:
            logger.error("call %s: consent not recorded: %s", self._call_id, exc)
            return "It could not be recorded, so this number still gets no calls. Say so and apologise."
        return "It is recorded. Tell the caller that we noted they agree to calls from Voxa again."


async def _report_disclosure(client: ControlPlaneClient, call_id: str, call_token: str) -> None:
    for delay in (*RETRY_DELAYS_S, None):
        try:
            await client.post_private(f"/calls/{call_id}/disclosure-completed", call_token, {})
            return
        except ControlPlaneError as exc:
            if delay is None or (exc.status is not None and exc.status < 500):
                # The record then says "not delivered", which errs on the safe side.
                logger.error("call %s: disclosure not recorded: %s", call_id, exc)
                return
            await asyncio.sleep(delay)


def install(
    session: VoiceSession, transport: LiveKitTransport, client: ControlPlaneClient, plan: CallPlan, call_token: str
) -> None:
    """Wire one call. A browser call has no phone, so none of this applies to it."""
    if not plan.phone:
        return

    async def approve(label: str) -> dict[str, Any]:
        return await client.post_private(
            f"/calls/{plan.call_id}/transfer", call_token, {"destination": label}
        )

    async def failed(audit_id: int, error: str) -> None:
        try:
            await client.post_private(
                f"/calls/{plan.call_id}/transfer-failed", call_token, {"audit_id": audit_id, "error": error}
            )
        except ControlPlaneError as exc:
            logger.error("call %s: failed transfer %s not reported: %s", plan.call_id, audit_id, exc)

    transport.approve_transfer = approve
    transport.transfer_failed = failed

    desk = OptOutDesk(session, client, plan.call_id, call_token)
    session.tools.register(opt_out.NAME, desk.handle)
    session.events.subscribe(EventType.TURN_COMPLETED, desk.on_turn)
    session.tools.register(
        allow_calls.NAME, ConsentDesk(session, client, plan.call_id, call_token).handle
    )

    async def on_event(event: Event) -> None:
        if event.type == EventType.DISCLOSURE_COMPLETED:
            await _report_disclosure(client, plan.call_id, call_token)

    session.events.subscribe(None, on_event)
