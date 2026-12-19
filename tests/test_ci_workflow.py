"""Required CI jobs cannot look green by accident (ARCHITECTURE §14)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


@pytest.mark.parametrize("job", ["isolation", "benchmark"])
def test_required_job_always_runs(job: str) -> None:
    """GitHub reports a skipped required check as passed."""
    assert not {"if", "needs"} & JOBS[job].keys()


def test_the_isolation_job_has_a_suite_to_run() -> None:
    assert list((ROOT / "tests/isolation").glob("test_*.py"))
