"""Optional CI jobs cannot look green by accident (ARCHITECTURE §14).

Goes away with the `detect` job, once W0-T and W0-5 have added their suites.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def _runs(job: str, *, detect: str, found: str) -> bool:
    """The job's `if`, evaluated for a workflow that was not cancelled."""
    expression = JOBS[job]["if"].removeprefix("${{").removesuffix("}}")
    for old, new in (
        ("!cancelled()", "True"),
        ("needs.detect.result", repr(detect)),
        (f"needs.detect.outputs.{job}", repr(found)),
        ("&&", "and"),
        ("||", "or"),
    ):
        assert old in expression
        expression = expression.replace(old, new)
    return eval(expression.strip())  # noqa: S307 - our own workflow file


@pytest.mark.parametrize("job", ["isolation", "benchmark"])
def test_optional_job_is_skipped_only_when_detection_worked(job: str) -> None:
    if "needs" not in JOBS[job]:
        assert "if" not in JOBS[job]
        return
    assert not _runs(job, detect="success", found="false")
    assert _runs(job, detect="success", found="true")
    # GitHub would report a skipped required check as passed.
    assert _runs(job, detect="failure", found="")


@pytest.mark.parametrize("present", [False, True])
def test_detection(tmp_path: Path, present: bool) -> None:
    if present:
        (tmp_path / "bench").mkdir()
        (tmp_path / "bench/engine_latency.py").touch()
    (tmp_path / "tests/isolation").mkdir(parents=True)
    (tmp_path / "tests/isolation" / ("test_matrix.py" if present else "registry.py")).touch()
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", JOBS["detect"]["steps"][1]["run"]],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=True,
    )
    value = str(present).lower()
    assert output.read_text().splitlines() == [f"isolation={value}", f"benchmark={value}"]
    assert result.stdout.count("::warning::") == (0 if present else 2)
