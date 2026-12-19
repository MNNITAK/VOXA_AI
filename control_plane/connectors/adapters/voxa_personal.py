"""The assistant's own tools: notes, tasks, reminders (ARCHITECTURE §7.4, §11.1 P3). P3's file.

They go through the same executor as any connector, so the principal, the PIN, the
read-back and the audit are the same too.
"""

from __future__ import annotations

from typing import Any

from control_plane.connectors.base import Connector, ConnectorContext, ConnectorTool, RiskTier, ToolResult

_TEXT = {"type": "string", "minLength": 1, "maxLength": 1000}
_WHEN = {
    "type": "string", "minLength": 1, "maxLength": 200,
    "description": "The time in the caller's own words, e.g. 'kal subah saat baje'. Do not convert it.",
}


class _Tool(ConnectorTool):
    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError

    def readback(self, args: dict[str, Any]) -> str | None:
        if self.tier.requires_readback:
            raise NotImplementedError
        return None


class AddNote(_Tool):
    name = "note.add"
    description = "Write down something the caller wants to keep."
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"text": _TEXT}, "required": ["text"]}


class SearchNotes(_Tool):
    name = "note.search"
    description = "Find what the caller asked to note down earlier."
    tier = RiskTier.READ
    parameters = {"type": "object", "properties": {"query": _TEXT}, "required": ["query"]}


class AddTask(_Tool):
    name = "task.add"
    description = "Put something on the caller's to-do list."
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"title": _TEXT, "due": _WHEN}, "required": ["title"]}


class ListTasks(_Tool):
    name = "task.list"
    description = "Say what is open on the caller's to-do list."
    tier = RiskTier.READ


class CompleteTask(_Tool):
    name = "task.complete"
    description = "Tick off a task on the caller's list."
    tier = RiskTier.DRAFT
    parameters = {"type": "object", "properties": {"title": _TEXT}, "required": ["title"]}


class CreateReminder(_Tool):
    """``readback`` says the absolute time (finding 19)."""

    name = "reminder.create"
    description = "Call the caller's own phone at a time and remind them of something."
    tier = RiskTier.WRITE
    parameters = {"type": "object", "properties": {"text": _TEXT, "when": _WHEN}, "required": ["text", "when"]}


class CreateWakeup(_Tool):
    name = "wakeup.create"
    description = "Wake the caller with a call to their own phone."
    tier = RiskTier.WRITE
    parameters = {"type": "object", "properties": {"when": _WHEN}, "required": ["when"]}


class CancelReminder(_Tool):
    name = "reminder.cancel"
    description = "Cancel a reminder or wake-up call that the caller set."
    tier = RiskTier.WRITE
    parameters = {"type": "object", "properties": {"which": _TEXT}, "required": ["which"]}


class VoxaPersonal(Connector):
    id = "voxa_personal"
    name = "Voxa assistant"
    auth_kind = "none"
    internal = True
    built = False

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [
            AddNote(), SearchNotes(), AddTask(), ListTasks(), CompleteTask(),
            CreateReminder(), CreateWakeup(), CancelReminder(),
        ]
