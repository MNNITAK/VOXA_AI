"""Connector tools for what the user left the assistant to do (ARCHITECTURE §11.1 P4).

The second way in to :mod:`~control_plane.connectors.executor`, next to a live
call. It takes an item of a started list instead of a call and its token. The
accounts, the user's settings, the argument checks, the limits and the audit are
the same. What differs is that nobody can be asked, so:

* only tools that say so (``ConnectorTool.deferrable``) exist here;
* looking something up runs by itself;
* anything else runs only if the user said yes to exactly this tool with exactly
  these arguments, once. Otherwise it comes back as ``confirm`` and is not done.

Nothing that was read on the way is an input to that decision.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors import accounts, audit, policy
from control_plane.connectors.base import AgentSetup, RiskTier
from control_plane.connectors.confirmations import args_hash
from control_plane.connectors.executor import (
    DENIALS, Origin, Outcome, limits_of, perform, reconnect_text,
)
from control_plane.connectors.schema import InvalidArguments, validate
from control_plane.db.models import DeferredBatch, DeferredTaskRun, ToolPolicy, Workspace
from control_plane.db.session import session_scope
from control_plane.metering import brakes
from control_plane.security import ratelimit
from control_plane.tenancy import require_tenant_scope
from core.config.enums import Principal
from core.config.schemas import CallerActionsConfig
from core.config.settings import get_settings
from core.nlp.cards import mask_value
from core.utils.clock import Clock, system_clock

Stop = Literal["stopped", "paused", "spending_cap", "over"]


class Halted(Exception):
    """Nothing more of this list may run; :attr:`why` says what stopped it."""

    def __init__(self, why: Stop) -> None:
        super().__init__(why)
        self.why = why


def action_hash(tool: str, args: dict[str, Any]) -> str:
    return args_hash({"tool": tool, "args": args})


@dataclass(frozen=True)
class Action:
    """An action that could run as it stands."""

    tool: str
    args: dict[str, Any]
    #: It only looks something up.
    reads: bool
    #: Who, what and when, complete: what the user says yes to.
    readback: str


async def tools(session: AsyncSession, user_id: str) -> dict[str, accounts.BoundTool]:
    """What ``user_id`` may have done later, by name."""
    policies = await _policies(session)
    timezone = await session.scalar(
        select(Workspace.timezone).where(Workspace.id == require_tenant_scope().workspace_id)
    )
    found = {}
    for name, bound in accounts.tools_of(await accounts.list_accounts(session)).items():
        mode = policy.mode_for(bound.tool, bound.connector.id, policies)
        decided = policy.decide_deferred(bound.tool, bound.account, user_id, mode, allowed=False)
        tool = bound.tool.for_agent(_setup(timezone))
        if decided.verdict is not policy.Verdict.DENY and tool is not None:
            found[name] = replace(bound, tool=tool)
    return found


def _setup(timezone: str | None) -> AgentSetup:
    return AgentSetup(
        owner=True, allowed=frozenset(), actions=CallerActionsConfig(),
        timezone=timezone or get_settings().default_timezone,
        workspace_id=require_tenant_scope().workspace_id, agent_id=None, phone=None,
    )


async def _policies(session: AsyncSession) -> list[ToolPolicy]:
    query = select(ToolPolicy).where(ToolPolicy.workspace_id == require_tenant_scope().workspace_id)
    return list((await session.execute(query)).scalars())


def check(bound: accounts.BoundTool, args: dict[str, Any], clock: Clock = system_clock) -> Action:
    """Raises :class:`InvalidArguments` with a sentence for the model."""
    tool = bound.tool
    validate(tool.parameters, args)
    if (problem := tool.problem(args, clock.now())) is not None:
        raise InvalidArguments(problem)
    said = tool.readback(args) or (
        f"{bound.connector.name}: {tool.description} {json.dumps(args, ensure_ascii=False)}"
    )
    return Action(tool.name, args, tool.tier is RiskTier.READ, said.strip())


async def execute(
    run_id: str, tool_name: str, args: dict[str, Any], *, wrap: bool = True, clock: Clock = system_clock
) -> Outcome:
    """Run one tool for the item ``run_id``, in its workspace's scope.

    ``confirm`` means that it was not done and needs the user's yes to
    ``readback``. Raises :class:`Halted` when the list must stop.
    """
    args = mask_value(args)
    async with session_scope() as session:
        decided = await _decide(session, run_id, tool_name, args, clock)
    if isinstance(decided, Outcome):
        return decided
    origin, bound, action_id = decided
    return await perform(origin, bound, args, action_id, clock, wrap=wrap)


async def _decide(
    session: AsyncSession, run_id: str, tool_name: str, args: dict[str, Any], clock: Clock
) -> Outcome | tuple[Origin, accounts.BoundTool, str | None]:
    """Everything that can refuse it, in one transaction, with the item locked."""
    now = clock.now()
    # Locked against the stop button: what was stopped before this commit does not run.
    of_run = select(DeferredTaskRun.batch_id).where(DeferredTaskRun.id == run_id).scalar_subquery()
    batch = (
        await session.execute(
            select(DeferredBatch).where(DeferredBatch.id == of_run).with_for_update(read=True)
        )
    ).scalar_one()
    run = (
        await session.execute(select(DeferredTaskRun).where(DeferredTaskRun.id == run_id).with_for_update())
    ).scalar_one()
    if batch.stop_requested_at is not None:
        raise Halted("stopped")
    if batch.status != "running" or run.status != "running":
        raise Halted("over")
    if await brakes.dialing_paused(session):
        raise Halted("paused")

    bound = accounts.tools_of(await accounts.list_accounts(session)).get(tool_name)
    origin = Origin(batch.workspace_id, batch.user_id, Principal.USER, run_id=run.id)

    def note(decision: str, reason: str) -> None:
        audit.record(
            session, workspace_id=batch.workspace_id,
            connector_id=bound.connector.id if bound else "unknown", tool_name=tool_name,
            tier=bound.tool.tier if bound else "unknown", decision=decision, reason=reason,
            user_id=batch.user_id, run_id=run.id, principal=Principal.USER, args=args,
        )

    def deny(reason: str, text: str, status: Literal["denied", "failed"] = "denied") -> Outcome:
        note("denied", reason)
        return Outcome(status, text)

    if bound is None:
        return deny("unknown_tool", "That service is not connected.")
    allowed = (
        run.allowed_at is not None and run.spent_at is None and run.action is not None
        and action_hash(run.action["tool"], run.action["args"]) == action_hash(tool_name, args)
    )
    mode = policy.mode_for(bound.tool, bound.connector.id, await _policies(session))
    decision = policy.decide_deferred(bound.tool, bound.account, batch.user_id, mode, allowed=allowed)
    if decision.verdict is policy.Verdict.DENY:
        return deny(decision.reason, DENIALS.get(decision.reason, "This cannot be done overnight."))

    timezone = await session.scalar(select(Workspace.timezone).where(Workspace.id == batch.workspace_id))
    tool = bound.tool.for_agent(_setup(timezone))
    if tool is None:
        return deny("agent_not_allowed", "This cannot be done overnight.")
    bound = replace(bound, tool=tool)
    try:
        action = check(bound, args, clock)
    except InvalidArguments as exc:
        return deny("invalid_arguments", f"It could not be done as it was asked: {exc}", "failed")
    if bound.account.status == accounts.ERROR:
        return deny("needs_reconnect", reconnect_text(bound), "failed")
    if not bound.connector.configured(bound.account):
        return deny("not_configured", f"{bound.connector.name} is not set up on this platform yet.", "failed")
    if decision.verdict is policy.Verdict.CONFIRM:
        note("confirm_requested", decision.reason)
        return Outcome("confirm", "Not done. The user will be asked.", readback=action.readback)

    for limit in limits_of(origin, tool, args):
        if not await ratelimit.hit(session, limit.key, limit=limit.count, window_s=limit.window_s, now=now):
            return deny(limit.reason, limit.text, "failed")
    if allowed:
        run.spent_at = now  # in the commit that comes before the provider
    note("allowed", decision.reason)
    return origin, bound, run.id if allowed else None
