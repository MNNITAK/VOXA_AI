"""Dealing a limited number of places to workspaces in turn."""

from __future__ import annotations

import heapq
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime


def deal(
    waiting: Iterable[tuple[str, int, datetime]],
    *,
    limit: int,
    running: Mapping[str, int],
    served: Mapping[str, int],
    cap: Callable[[str], int | None] = lambda _workspace: None,
) -> dict[str, int]:
    """How many of its ``(workspace, how many, oldest)`` each workspace may start now.

    Places are dealt one by one: first to the workspace with the fewest running,
    then to the one whose last turn (``served``, a counter) is longest ago. How
    long a backlog is, or how old, buys nothing. ``cap`` is the most a workspace
    may have running.
    """
    queue = []
    for workspace, count, oldest in waiting:
        now_running, most = running.get(workspace, 0), cap(workspace)
        room = count if most is None else min(count, most - now_running)
        if room > 0:
            queue.append((now_running, served.get(workspace, 0), oldest, workspace, room))
    heapq.heapify(queue)
    turns: Counter[str] = Counter()
    while queue and turns.total() < limit:
        now_running, last, oldest, workspace, room = heapq.heappop(queue)
        turns[workspace] += 1
        if room > 1:
            heapq.heappush(queue, (now_running + 1, last, oldest, workspace, room - 1))
    return dict(turns)
