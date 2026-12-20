"""May this tool run now? (ARCHITECTURE §7.3 steps 1, 2 and 6)

:func:`decide` is a pure function of facts the executor loaded itself. Nothing
the model or a provider says is an input.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from control_plane.connectors.base import AgentSetup, ConnectorTool, PolicyMode, RiskTier
from control_plane.db.models import Call, ConnectorAccount, ToolPolicy, UserProfile
from core.config.enums import CallDirection, Principal
from core.config.schemas import AgentConfig
from core.config.settings import get_settings

TIER_ORDER = {tier: rank for rank, tier in enumerate(RiskTier)}


class Verdict(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    PIN = "pin"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    #: Stable code for the audit log.
    reason: str


def default_mode(tier: RiskTier) -> PolicyMode:
    return PolicyMode.CONFIRM if tier.requires_readback else PolicyMode.AUTO


#: ``connector_id`` of the workspace-wide defaults, one row per risk tier, named
#: by :func:`tier_rule`. Sign-up creates them (``services.bootstrap``).
EVERY_CONNECTOR = "*"


def tier_rule(tier: RiskTier) -> str:
    return f"tier:{tier.value}"


def mode_for(tool: ConnectorTool, connector_id: str, policies: Iterable[ToolPolicy]) -> PolicyMode:
    """The user's most specific setting: this tool, its connector, its risk tier, else our default."""
    rules = {(p.connector_id, p.tool_name): p for p in policies}
    policy = (
        rules.get((connector_id, tool.name))
        or rules.get((connector_id, "*"))
        or rules.get((EVERY_CONNECTOR, tier_rule(tool.tier)))
    )
    if policy is None:
        return default_mode(tool.tier)
    mode = PolicyMode(policy.mode)
    if mode is PolicyMode.AUTO and (
        tool.tier is RiskTier.MONEY or TIER_ORDER[RiskTier(policy.tier)] < TIER_ORDER[tool.tier]
    ):
        # Money is never automatic, and "auto" given to a lower tier does not
        # carry over when the tool's tier was raised since.
        return default_mode(tool.tier)
    return mode


def third_party_tools(agent_config: Mapping[str, Any]) -> frozenset[str]:
    """Tools the agent's owner lets it use while talking to other people."""
    return frozenset(agent_config.get("third_party_tools") or ())


def is_owner(account: ConnectorAccount, call: Call) -> bool:
    return call.principal == Principal.USER and call.principal_user_id == account.user_id


def for_agent(
    tool: ConnectorTool, account: ConnectorAccount, call: Call, config: AgentConfig, timezone: str | None
) -> ConnectorTool | None:
    """The tool within the limits its owner set for this agent. None: not set up."""
    return tool.for_agent(
        AgentSetup(
            owner=is_owner(account, call),
            allowed=frozenset(config.third_party_tools),
            actions=config.caller_actions,
            timezone=timezone or get_settings().default_timezone,
            workspace_id=call.workspace_id,
            agent_id=call.agent_id,
            phone=call.phone_number,
        )
    )


def principal_denial(
    tool: ConnectorTool, account: ConnectorAccount, call: Call, allowed: Collection[str]
) -> str | None:
    """Why whoever is on this call may not use the tool at all, or None."""
    if call.principal == Principal.USER and not call.principal_user_id:
        return "principal_unknown"
    owner = is_owner(account, call)
    if tool.personal and not owner:
        return "not_owner"
    if tool.tier is RiskTier.MONEY and not owner:
        return "money_needs_owner"
    if tool.third_party_opt_in and not owner and tool.name not in allowed:
        return "agent_not_allowed"
    return None


def decide_deferred(
    tool: ConnectorTool, account: ConnectorAccount, user_id: str, mode: PolicyMode, *, allowed: bool
) -> Decision:
    """For work that runs while nobody can be asked (§11.1 P4). Anything that
    would need a question there needs one now, so it is held.

    ``allowed``: the user said yes to exactly this action with these arguments.
    """
    if account.user_id != user_id:
        return Decision(Verdict.DENY, "not_owner")
    if not tool.deferrable or tool.tier is RiskTier.MONEY:
        return Decision(Verdict.DENY, "not_deferrable")
    if mode is PolicyMode.NEVER:
        return Decision(Verdict.DENY, "policy_never")
    if allowed:
        return Decision(Verdict.ALLOW, "allowed_by_user")
    if tool.tier is RiskTier.READ and mode is PolicyMode.AUTO:
        return Decision(Verdict.ALLOW, "policy_auto")
    return Decision(Verdict.CONFIRM, "needs_user")


def decide(
    tool: ConnectorTool,
    account: ConnectorAccount,
    call: Call,
    profile: UserProfile | None,
    mode: PolicyMode,
    *,
    tainted: bool,
    third_party_tools: Collection[str] = (),
) -> Decision:
    """``tainted``: text written by others already reached the model in this call."""
    if (denial := principal_denial(tool, account, call, third_party_tools)) is not None:
        return Decision(Verdict.DENY, denial)
    if mode is PolicyMode.NEVER:
        return Decision(Verdict.DENY, "policy_never")

    has_pin = bool(profile and profile.pin_hash)
    if call.pin_verified_at is None:
        # Caller ID can be forged, so an inbound "user" proves it with the PIN
        # before anything, reads included. No profile means the safe default.
        inbound_user = call.principal == Principal.USER and call.direction == CallDirection.INBOUND
        # On the shared number only a caller ID says who it is, so the user cannot switch this off.
        always = (call.call_metadata or {}).get("route") == "personal"
        if inbound_user and (always or profile is None or profile.require_pin_inbound):
            return Decision(Verdict.PIN, "pin_inbound") if has_pin else Decision(Verdict.DENY, "pin_not_set")
        if tool.tier is RiskTier.MONEY and has_pin:
            return Decision(Verdict.PIN, "pin_money")

    if tool.tier is RiskTier.MONEY:
        return Decision(Verdict.CONFIRM, "money")
    if mode is PolicyMode.CONFIRM:
        return Decision(Verdict.CONFIRM, "policy_confirm")
    if tool.tier.requires_readback and not is_owner(account, call):
        # "Without asking" is the owner's word about their own calls.
        return Decision(Verdict.CONFIRM, "not_owner_confirms")
    if tainted and tool.tier.requires_readback:
        return Decision(Verdict.CONFIRM, "external_content_in_call")
    return Decision(Verdict.ALLOW, "policy_auto")
