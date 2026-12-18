"""``compile_call_plan``: brief → :class:`~core.briefs.plan.CallPlan` (ARCHITECTURE §4.4).

A **pure** function (no I/O): the dialer loads the rows inside
``with_scope(brief.workspace_id)`` and passes them in. Signature frozen in
W0-1; implemented by F2/F5. It must:

* clamp duration to ``min(brief, agent, MAX_CALL_SECONDS, trust-level limit)``;
* compose the disclosure ``first_message`` with ``first_message_interruptible=False``;
* add tools by kind/preset plus the user's connector tools;
* build the ``# This call (authoritative)`` block as ``extra_context``;
* fill ``metadata`` with ``{workspace_id, user_id, brief_id, attempt_id, kind,
  preset, purpose, principal, timezone, guards, transfer_policy}``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.briefs.contract import Purpose
from core.briefs.plan import CallPlan

if TYPE_CHECKING:
    from control_plane.db.models import (
        Agent,
        BriefAttempt,
        CallBrief,
        Contact,
        PhoneNumber,
        UserProfile,
        Workspace,
    )


def compile_call_plan(
    brief: CallBrief,
    attempt: BriefAttempt,
    agent: Agent,
    contact: Contact | None,
    profile: UserProfile | None,
    caller_id: PhoneNumber | None,
    *,
    workspace: Workspace,
    effective_purpose: Purpose,
    max_call_seconds: int,
) -> CallPlan:
    raise NotImplementedError("compile_call_plan is implemented by F2/F5")
