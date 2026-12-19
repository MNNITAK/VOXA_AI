"""Run scenarios from the shell: ``python -m core.sim [-v] [file.yaml ...]``."""

from __future__ import annotations

import argparse
import sys
import time

from core.sim.scenario import Scenario, load_all


def main() -> int:
    parser = argparse.ArgumentParser(description="Run simulated calls (no network, no real time)")
    parser.add_argument("files", nargs="*", help="scenario YAML files; default: all bundled ones")
    parser.add_argument("-v", "--verbose", action="store_true", help="print transcripts")
    args = parser.parse_args()

    failed = 0
    for scenario in [Scenario.load(f) for f in args.files] or load_all():
        began = time.perf_counter()
        result = scenario.run()
        took = time.perf_counter() - began
        problems = scenario.check(result)
        failed += bool(problems)
        print(
            f"{'FAIL' if problems else 'ok  '} {scenario.name}: {result.duration_s:.1f}s call "
            f"in {took:.2f}s, ended by {result.ended_by}, ${result.cost_usd:.4f}"
        )
        if args.verbose or problems:
            for speaker, text in result.transcript:
                print(f"       {speaker:>5}: {text}")
        for problem in problems:
            print(f"     ! {problem}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
