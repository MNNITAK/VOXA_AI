"""Tool execution types shared by the registry and every builtin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from core.utils.clock import Clock, system_clock

if TYPE_CHECKING:
    from core.config.schemas import ToolConfig


@dataclass
class ToolResult:
    """Outcome of one tool invocation."""

    tool_call_id: str
    name: str
    #: String handed back to the model as the tool result.
    content: str
    ok: bool = True
    duration_ms: float = 0.0
    error: str | None = None
    #: Instructs the engine to hang up after speaking the next response.
    ends_call: bool = False
    #: Instructs the engine to stop the session immediately (transfer done).
    transfers_call: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


class CallControl(Protocol):
    """Telephony actions the engine cannot perform on its own.

    Implemented by the transport layer (see ``worker/``), which owns the SIP
    participant and the room.
    """

    async def transfer(self, destination: str) -> bool:
        """``destination`` is a label (``builtins.transfer.LABELS``). False when it was not done."""
        ...

    async def hangup(self) -> None: ...


#: ``(arguments, context) -> result string``
ToolHandler = Callable[[dict[str, Any], "ToolExecutionContext"], Awaitable[str]]

#: ``(tool config, arguments, context) -> result string`` for ``kind="connector"`` tools.
ConnectorDispatcher = Callable[
    ["ToolConfig", dict[str, Any], "ToolExecutionContext"], Awaitable[str]
]


@dataclass
class ToolExecutionContext:
    """Everything a tool handler may need about the current call."""

    call_id: str
    phone_number: str | None = None
    agent_name: str = ""
    variables: dict[str, str] = field(default_factory=dict)
    call_control: CallControl | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    #: Only its presence matters here: the control plane resolves the number.
    transfer_number: str | None = None
    clock: Clock = system_clock
