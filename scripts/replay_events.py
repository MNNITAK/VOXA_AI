"""Dispatch events again that were given up (``system.event_dead``).

    python -m scripts.replay_events             # list them
    python -m scripts.replay_events 123 124     # replay these
    python -m scripts.replay_events --all       # replay every dead event

Fix the cause first, or they end here again. Safe to run twice: an event that is
not dead is left alone, and nobody gets a webhook or message for it a second time.
"""

from __future__ import annotations

import argparse
import asyncio

from control_plane.db.session import dispose_db
from control_plane.events import dispatcher


async def run(event_ids: list[int], *, every: bool) -> int:
    if not event_ids and not every:
        dead = await dispatcher.dead_events()
        for e in dead:
            print(f"{e.id}  {e.dead_at:%Y-%m-%d %H:%M}  {e.type}  workspace {e.workspace_id}  {e.dispatch_error}")
        print(f"{len(dead)} dead events. Replay them by id, or with --all.")
        return 0
    count = await dispatcher.replay(None if every else event_ids)
    print(f"{count} events will be dispatched again.")
    return count


async def _main(args: argparse.Namespace) -> None:
    try:
        await run(args.event_ids, every=args.all)
    finally:
        await dispose_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="List or replay events that were given up")
    parser.add_argument("event_ids", nargs="*", type=int)
    parser.add_argument("--all", action="store_true")
    asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    main()
