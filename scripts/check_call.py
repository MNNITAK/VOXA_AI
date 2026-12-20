"""Post-call diagnostic: did the turn-taking actually behave?

Reads a finished call out of the database (``DATABASE_URL``) and answers the questions you would
otherwise squint at a transcript to guess at - was the agent interrupted before
the caller could hear it, did a turn repeat words the previous turn already
carried, where did the latency go.

Nothing is written to the database while a call is in progress except the
initial row, so this only works once the call has hung up.

Run::

    python -m scripts.check_call                 # the most recent call
    python -m scripts.check_call --id 817a7415…
    python -m scripts.check_call --last 3        # the last three
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from control_plane.db.models import Call
from control_plane.db.session import dispose_db, session_scope
from control_plane.tenancy import system_scope
from core.engine.turn import BargeInGate

#: A turn that repeats this fraction of the previous turn's words is the
#: fragmentation signature: one utterance split across two commits, so the
#: second one asks again for something already answered.
REPEAT_OVERLAP = 0.6


def _load(raw):
    return json.loads(raw) if isinstance(raw, str) else (raw or [])


def _words(text: str) -> set[str]:
    return {w for w in text.lower().split() if len(w) > 2}


def report(row: dict[str, Any]) -> bool:
    """Print one call's verdict. Returns True if every check passed."""
    events = _load(row["events"])
    tr = _load(row["transcript"])
    entries = tr["transcript"] if isinstance(tr, dict) else tr

    print(f"\n{'=' * 72}")
    print(f"call {row['id']}  {row['direction']}  {row['status']}")
    print(
        f"started {str(row['started_at'])[:19]}  "
        f"{row['duration_s'] or 0:.0f}s  turns={row['turns'] or 0}  "
        f"avg_latency={row['avg_latency_ms'] or 0:.0f}ms"
    )
    print("=" * 72)

    ok = True

    # -- 1. provider failures ------------------------------------------------
    errors = [e for e in events if e["type"] in ("session.error", "provider.error")]
    if errors:
        ok = False
        print(f"\n  FAIL  {len(errors)} provider/session errors")
        seen = set()
        for e in errors:
            msg = str((e.get("data") or {}).get("error"))[:150]
            if msg not in seen:
                seen.add(msg)
                print(f"        {msg}")
    else:
        print("\n  ok    no provider errors")

    # -- 2. inaudible barge-ins ---------------------------------------------
    floor = BargeInGate.MIN_AUDIBLE_MS
    early = [
        e for e in events
        if e["type"] == "user.interrupted"
        and (e.get("data") or {}).get("played_ms", 0) < floor
    ]
    if early:
        ok = False
        print(f"\n  FAIL  {len(early)} barge-in(s) below the {floor:.0f}ms audible floor")
        for e in early:
            print(f"        played_ms={e['data']['played_ms']}  reason={e['data'].get('reason')}")
    else:
        total = sum(1 for e in events if e["type"] == "user.interrupted")
        print(f"  ok    {total} barge-in(s), none below the {floor:.0f}ms floor")

    # -- 3. replies the caller never heard -----------------------------------
    unheard = [
        e for e in entries
        if e.get("interrupted") and not e.get("text", "").strip()
    ]
    ghosts = sum(
        1 for m in entries
        if "before any audio was heard" in str(m.get("text", ""))
    )
    if unheard or ghosts:
        ok = False
        print(f"\n  FAIL  {len(unheard) + ghosts} reply/replies discarded before being heard")
    else:
        print("  ok    no replies discarded unheard")

    # -- 4. premature silence prompts ---------------------------------------
    prompts = [e for e in events if e["type"] == "call.silence_timeout"]
    if prompts and events:
        t0 = events[0]["timestamp"]
        first = prompts[0]["timestamp"] - t0
        if first < 12.0:
            ok = False
            print(f"\n  FAIL  silence prompt fired {first:.1f}s into the call")
        else:
            print(f"  ok    silence prompts start at {first:.1f}s")
    else:
        print("  ok    no silence prompts")

    # -- 5. the agent hearing itself ----------------------------------------
    echoes = [
        e for e in events
        if e["type"] == "provider.error"
        and (e.get("data") or {}).get("error") == "echo suppressed"
    ]
    if echoes:
        print()
        print(f"  note  {len(echoes)} echo transcript(s) suppressed")
        print("        The agent heard itself - normal on a phone line, which has")
        print("        no echo cancellation. These were dropped before they could")
        print("        become a caller turn. A browser call should show zero.")
        for e in echoes[:3]:
            print(f'        "{str((e.get("data") or {}).get("text"))[:60]}"')
    else:
        print("  ok    no echo transcripts suppressed")

    # -- 6. a turn repeating the previous turn's words -----------------------
    turns = [
        (e["timestamp"], (e.get("data") or {}).get("text", ""))
        for e in events if e["type"] == "turn.completed"
    ]
    repeats = []
    for (_, prev), (ts, cur) in zip(turns, turns[1:]):
        pw, cw = _words(prev), _words(cur)
        if pw and cw and len(pw & cw) / len(pw) >= REPEAT_OVERLAP:
            repeats.append((prev, cur))
    if repeats:
        ok = False
        print(f"\n  FAIL  {len(repeats)} turn(s) repeat the previous turn's words")
        for prev, cur in repeats:
            print(f'        "{prev[:52]}"\n     -> "{cur[:52]}"')
    else:
        print("  ok    no turn repeats the previous turn")

    # -- latency breakdown ---------------------------------------------------
    stages: dict[str, list[float]] = {}
    for e in events:
        if e["type"] == "metrics.latency":
            d = e.get("data") or {}
            stages.setdefault(d.get("stage", "?"), []).append(d.get("ms", 0.0))
    if stages:
        print("\n  latency:")
        for stage, samples in stages.items():
            print(
                f"        {stage:12} n={len(samples):2}  "
                f"median={sorted(samples)[len(samples) // 2]:7.0f}ms  "
                f"max={max(samples):7.0f}ms"
            )

    print("\n  --- transcript ---")
    t0 = entries[0]["timestamp"] if entries else 0
    for e in entries:
        flag = "[cut]" if e.get("interrupted") else "     "
        print(f"   +{e['timestamp'] - t0:6.1f}s {e['speaker']:6}{flag} {e['text'][:88]}")

    print(f"\n  VERDICT: {'PASS' if ok else 'problems above'}")
    return ok


async def fetch(call_id: str | None, last: int) -> list[dict[str, Any]]:
    """Newest first, whichever workspace: calls whose id starts with ``call_id``, else the ``last`` finished ones."""
    query = select(Call.__table__).order_by(Call.started_at.desc().nulls_last())
    if call_id:
        query = query.where(Call.id.startswith(call_id, autoescape=True))
    else:
        query = query.where(Call.started_at.is_not(None), Call.ended_at.is_not(None)).limit(last)
    with system_scope("scripts.check_call"):  # any workspace's call
        async with session_scope() as session:
            return [dict(row) for row in (await session.execute(query)).mappings()]


async def _fetch_once(call_id: str | None, last: int) -> list[dict[str, Any]]:
    try:
        return await fetch(call_id, last)
    finally:
        await dispose_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="Diagnose a finished call")
    parser.add_argument("--id", help="call id (prefix match)")
    parser.add_argument("--last", type=int, default=1, help="how many recent calls")
    args = parser.parse_args()

    rows = asyncio.run(_fetch_once(args.id, args.last))
    if not rows:
        raise SystemExit("no matching call found (a call in progress has no events yet)")

    for row in rows:
        report(row)


if __name__ == "__main__":
    main()
