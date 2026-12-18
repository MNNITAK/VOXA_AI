"""Single-use tickets for the live-monitor WebSocket (ARCHITECTURE §2.1 S2).

A browser cannot set headers on a WebSocket handshake, so the credential has to
travel in the URL, where proxies and access logs see it. A ticket is safe there:
it works once, for 60 seconds, for one workspace.

Held in memory, like the :class:`~control_plane.services.monitor.MonitorHub` it
guards. Both assume one API process (§16.1); running more means moving both.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from core.utils.clock import Clock, system_clock

TICKET_TTL_S = 60.0

#: Unused tickets kept per workspace. Past this the oldest is dropped, so a
#: signed-in client cannot grow the store without bound.
MAX_PER_WORKSPACE = 32


@dataclass(frozen=True)
class Ticket:
    workspace_id: str
    user_id: str | None
    is_platform_admin: bool
    expires_at: float


class TicketStore:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock
        self._tickets: dict[str, Ticket] = {}

    def issue(
        self, workspace_id: str, *, user_id: str | None = None, is_platform_admin: bool = False
    ) -> str:
        now = self._clock.monotonic()
        self._tickets = {k: t for k, t in self._tickets.items() if t.expires_at > now}

        mine = [k for k, t in self._tickets.items() if t.workspace_id == workspace_id]
        for key in mine[: max(0, len(mine) - MAX_PER_WORKSPACE + 1)]:
            del self._tickets[key]

        raw = secrets.token_urlsafe(32)
        self._tickets[raw] = Ticket(
            workspace_id=workspace_id,
            user_id=user_id,
            is_platform_admin=is_platform_admin,
            expires_at=now + TICKET_TTL_S,
        )
        return raw

    def consume(self, raw: str | None) -> Ticket | None:
        """The ticket, removed from the store, or ``None`` if unknown, used or expired."""
        ticket = self._tickets.pop(raw or "", None)
        if ticket is None or ticket.expires_at <= self._clock.monotonic():
            return None
        return ticket


tickets = TicketStore()
