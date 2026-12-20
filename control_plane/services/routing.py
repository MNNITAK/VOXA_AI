"""Who answers an inbound call (ARCHITECTURE §10).

A caller ID can be forged. Here it chooses who answers and nothing else: a caller
it names as one of our users still has to enter that user's PIN (§7.3), and until
then the call knows nothing about the user.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Agent, PhoneNumber, UserPhone, UserProfile
from control_plane.tenancy import system_scope
from core.config.enums import RoutingStrategy, UnknownCallerPolicy
from core.config.schemas import AgentConfig
from core.engine.tools.builtins import allow_calls, end_call, pin

#: An unverified call on the shared number: how long, and how many a day from one
#: number (§6.7). The platform pays for it.
UNVERIFIED_S = 120
UNVERIFIED_PER_DAY = 5


class InboundRejected(Exception):
    """No agent can answer this call. Commit all the same: why is on record."""


class UnknownCaller(InboundRejected):
    """The number only answers people we know, as it was set up to."""


@dataclass(frozen=True)
class Route:
    """``agent``: the number's own agent. ``personal``: the caller's assistant, after
    their PIN. ``info``: the platform's agent for people we do not know."""

    kind: Literal["agent", "personal", "info"]
    workspace_id: str
    agent_id: str | None = None
    #: The user the caller ID names. Their tools stay closed until the PIN.
    user_id: str | None = None

    @property
    def on_platform(self) -> bool:
        """Nobody has proved anything yet, so it is short and the platform's cost."""
        return self.kind != "agent"


async def choose(session: AsyncSession, number: PhoneNumber, caller: str | None, now: datetime) -> Route:
    """The route for ``caller``, in E.164 or None when withheld or unreadable."""
    await session.flush()
    # Whose phone this is, is not known before it is found.
    with system_scope("inbound.route"):
        if number.routing_strategy != RoutingStrategy.BY_CALLER_ID:
            if not number.agent_id:
                raise InboundRejected(
                    f"{number.e164} has no agent assigned. Assign one under Numbers - "
                    "answering with an arbitrary agent would be worse than not answering."
                )
            user_id = await _owner(session, number.workspace_id, caller, now)
            return Route("agent", number.workspace_id, number.agent_id, user_id)
        if found := await _assistant_of(session, caller, now):
            return found
    if number.unknown_caller_policy == UnknownCallerPolicy.INFO_AGENT:
        return Route("info", number.workspace_id)
    raise UnknownCaller(f"{number.e164} only answers people whose number is verified.")


def _verified(caller: str, now: datetime) -> tuple:
    """Not while a takeover of the number is cooling off: then it is nobody's."""
    return (
        UserPhone.e164 == caller,
        UserPhone.verified_at.is_not(None),
        or_(UserPhone.pending_claim_until.is_(None), UserPhone.pending_claim_until <= now),
    )


async def _assistant_of(session: AsyncSession, caller: str | None, now: datetime) -> Route | None:
    if not caller:
        return None
    row = (
        await session.execute(
            select(UserPhone.workspace_id, UserPhone.user_id, Agent.id)
            .join(
                UserProfile,
                (UserProfile.user_id == UserPhone.user_id) & (UserProfile.workspace_id == UserPhone.workspace_id),
            )
            .join(
                Agent,
                (Agent.id == UserProfile.personal_agent_id) & (Agent.workspace_id == UserPhone.workspace_id),
            )
            .where(*_verified(caller, now), Agent.is_active)
        )
    ).one_or_none()
    return Route("personal", row[0], row[2], row[1]) if row else None


async def _owner(session: AsyncSession, workspace_id: str, caller: str | None, now: datetime) -> str | None:
    """The workspace's user, if the caller ID is theirs and a PIN protects them.

    Without a PIN to ask for, they are a caller like any other.
    """
    if not caller:
        return None
    return (
        await session.execute(
            select(UserPhone.user_id)
            .join(
                UserProfile,
                (UserProfile.user_id == UserPhone.user_id) & (UserProfile.workspace_id == UserPhone.workspace_id),
            )
            .where(
                *_verified(caller, now), UserPhone.workspace_id == workspace_id,
                UserProfile.pin_hash.is_not(None), UserProfile.require_pin_inbound,
            )
        )
    ).scalar_one_or_none()


# --------------------------------------------------------------------------- #
#  The platform's own agents
# --------------------------------------------------------------------------- #

PIN_GREETING = {
    "hi": "Namaste, yeh Voxa assistant hai. Apna PIN keypad par daaliye, phir hash dabaiye.",
    "en": "Hello, this is the Voxa assistant. Please enter your PIN on the keypad, then press hash.",
}

#: How it sounds and listens. Nothing here says whose assistant it is.
_SOUND = (
    "stt", "tts", "llm", "voice", "language", "barge_in", "turn_detection", "personality", "speaking_style",
    "response_length", "temperature", "max_tokens",
)


def before_pin(agent: AgentConfig) -> AgentConfig:
    """The personal assistant as a stranger may meet it (§7.3 step 5).

    It keeps the voice and the providers, so that the real one can take over in the
    same call, and leaves out everything the user wrote.
    """
    english = agent.language.output_language.startswith("en")
    return AgentConfig(
        name="Voxa assistant",
        goal="Find out who is calling. You help them once they have entered their PIN on the phone keypad.",
        conversation_instructions=(
            "You do not know who is calling, and you have no information about anybody. Never guess a name. "
            "If they ask for anything, say that you need their PIN first. "
            f"If they want to enter it, call {pin.NAME}. Never let them say the PIN aloud. "
            "If they have no PIN or forgot it, say they can set one in the Voxa dashboard, or ask for a call from "
            "there. Then say goodbye."
        ),
        first_message=PIN_GREETING["en" if english else "hi"],
        tools=[end_call.CONFIG, pin.CONFIG],
        max_call_duration_s=UNVERIFIED_S,
        **{name: getattr(agent, name) for name in _SOUND},
    )


def info_agent() -> AgentConfig:
    """Answers people we do not know. It can look nothing up and promises nothing."""
    return AgentConfig(
        name="Voxa",
        description="Answers unknown callers on the shared number.",
        goal="Tell the caller briefly what Voxa is and how to sign up.",
        system_prompt=(
            "Voxa is a voice assistant that makes and takes phone calls for its users: reminders, wake-up calls, and "
            "calls to their customers. It is free to use and works with Indian (+91) phone numbers. People sign up on "
            "the Voxa website with a Google account and verify their phone number there; after that this number reaches their own assistant."
        ),
        conversation_instructions=(
            "You know nothing about the caller, and nothing about any user of Voxa or why somebody may have called "
            "them. Do not take messages and do not promise a call back. If you cannot help, say so.\n"
            "If the caller says they stopped calls from Voxa and want them again, "
            f"call {allow_calls.NAME}. Never suggest it yourself."
        ),
        first_message="Namaste, yeh Voxa hai, ek AI assistant. Main aapki kya madad kar sakta hoon?",
        tools=[end_call.CONFIG, allow_calls.CONFIG],
        max_call_duration_s=UNVERIFIED_S,
    )


__all__ = [
    "PIN_GREETING", "UNVERIFIED_PER_DAY", "UNVERIFIED_S", "InboundRejected", "Route", "UnknownCaller", "before_pin",
    "choose", "info_agent",
]
