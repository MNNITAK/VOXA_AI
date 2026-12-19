"""May this tool run now? (ARCHITECTURE §7.3 steps 1, 2 and 6)

:func:`decide` is a pure function of facts the executor loaded itself. Nothing
the model or a provider says is an input.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum

from control_plane.connectors.base import ConnectorTool, PolicyMode, RiskTier
from control_plane.db.models import Call, ConnectorAccount, ToolPolicy, UserProfile
from core.config.enums import CallDirection, Principal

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


def mode_for(tool: ConnectorTool, connector_id: str, policies: Iterable[ToolPolicy]) -> PolicyMode:
    """The user's setting for this tool, else for its connector, else the tier's default."""
    by_name = {p.tool_name: p for p in policies if p.connector_id == connector_id}
    policy = by_name.get(tool.name) or by_name.get("*")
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


def principal_denial(tool: ConnectorTool, account: ConnectorAccount, call: Call) -> str | None:
    """Why whoever is on this call may not use the tool at all, or None."""
    is_user = call.principal == Principal.USER
    if is_user and not call.principal_user_id:
        return "principal_unknown"
    owner = is_user and call.principal_user_id == account.user_id
    if tool.personal and not owner:
        return "not_owner"
    if tool.tier is RiskTier.MONEY and not owner:
        return "money_needs_owner"
    return None


def decide(
    tool: ConnectorTool,
    account: ConnectorAccount,
    call: Call,
    profile: UserProfile | None,
    mode: PolicyMode,
    *,
    tainted: bool,
) -> Decision:
    """``tainted``: text written by others already reached the model in this call."""
    if (denial := principal_denial(tool, account, call)) is not None:
        return Decision(Verdict.DENY, denial)
    if mode is PolicyMode.NEVER:
        return Decision(Verdict.DENY, "policy_never")

    has_pin = bool(profile and profile.pin_hash)
    if call.pin_verified_at is None:
        # Caller ID can be forged, so an inbound "user" proves it with the PIN
        # before anything, reads included. No profile means the safe default.
        inbound_user = call.principal == Principal.USER and call.direction == CallDirection.INBOUND
        if inbound_user and (profile is None or profile.require_pin_inbound):
            return Decision(Verdict.PIN, "pin_inbound") if has_pin else Decision(Verdict.DENY, "pin_not_set")
        if tool.tier is RiskTier.MONEY and has_pin:
            return Decision(Verdict.PIN, "pin_money")

    if tool.tier is RiskTier.MONEY:
        return Decision(Verdict.CONFIRM, "money")
    if mode is PolicyMode.CONFIRM:
        return Decision(Verdict.CONFIRM, "policy_confirm")
    if tainted and tool.tier.requires_readback:
        return Decision(Verdict.CONFIRM, "external_content_in_call")
    return Decision(Verdict.ALLOW, "policy_auto")
