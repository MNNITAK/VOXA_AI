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
        "def test_good(): pass\ndef test_bad():\n    print('FAILED decoy')\n    assert 1 == 2, 'why\\nlocal details'\n"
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


@pytest.mark.parametrize(
    "failing, shown",
    [
        ('echo "boom 100%" >&2\nexpect "the API" \\\n  200 "$(echo 500)"', 'expect "the API" 200 "$(echo 500)"'),
        ('[ 1 = 2 ] || { echo "boom 100%"; false; }', '[ 1 = 2 ] || { echo "boom 100%"; false; }'),
        ('echo "boom 100%"\necho "$SECRET" | upgrade', 'echo "$SECRET" | upgrade'),
    ],
    ids=["check", "inline", "script"],
)
def test_a_failed_stack_run_says_where_in_one_annotation(tmp_path: Path, failing: str, shown: str) -> None:
    secret, short = "kX9" * 14 + "_", "pass-word-short"
    (tmp_path / ".env").write_text(f"MASTER_KEY={secret}\nPOSTGRES_PASSWORD={short}\n")
    helpers = [
        line
        for line in (ROOT / "deploy/ci_stack.sh").read_text().splitlines()
        if line.startswith(("step()", "expect()", "trap "))
    ]
    assert len(helpers) == 3
    (tmp_path / "stack.sh").write_text(
        "\n".join(["set -euo pipefail", f"SECRET={secret}", *helpers])
        + "\nupgrade() { bash -c 'exit 3'; }\nstep first\necho old news\nstep second\n"
        + f"echo 'ERROR: early cause'\nseq 1 20\necho 'SERVICE_TOKEN=abc {short} postgresql://u:pw@db {secret}'\n"
        + failing
        + "\necho not reached\n"
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / ".github/stack_report.py"), "stack.sh"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "not reached" not in result.stdout
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("::")]
    phase, failed, *rest = line.removeprefix("::error::").split("%0A")
    assert phase == "Phase: second"
    assert failed.endswith(": " + shown.replace("%", "%25"))
    assert "ERROR: early cause" in rest and "boom 100%25" in rest and "old news" not in rest
    assert "SERVICE_TOKEN=*** *** postgresql://***@db ***" in rest
    assert not any(hidden in line for hidden in (secret, short, "abc", "pw@"))


def test_the_stack_script_never_exits_past_its_own_report() -> None:
    body = (ROOT / "deploy/ci_stack.sh").read_text().split("trap '", 1)[1]
    assert "exit 1;" not in body and "\n  exit 1" not in body
    assert "fix/stack-**" in (ROOT / ".github/workflows/stack.yml").read_text()
