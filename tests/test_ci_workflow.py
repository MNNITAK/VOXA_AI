"""Required CI jobs cannot look green by accident (ARCHITECTURE §14)."""

from __future__ import annotations

import os
import subprocess
import sys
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


def test_failed_tests_are_named_in_annotations(tmp_path: Path) -> None:
    """The log needs a GitHub sign-in; annotations do not."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_x.py").write_text(
        "def test_good(): pass\n"
        "def test_bad():\n    print('FAILED decoy')\n    assert 1 == 2, 'why\\nlocal details'\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pytest").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m pytest "$@"\n')
    (bin_dir / "pytest").chmod(0o755)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CI": "true"}
        command = ["bash", str(ROOT / ".github/pytest.sh"), *args]
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)

    result = run()
    assert result.returncode == 1
    found = [line for line in result.stdout.splitlines() if line.startswith("::")]
    assert found == ["::error::test_x.py::test_bad - AssertionError: why"]
    result = run("-k", "good")
    assert result.returncode == 0 and "::error::" not in result.stdout


def test_every_pytest_step_annotates() -> None:
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        assert "run: pytest" not in workflow.read_text(), workflow.name
