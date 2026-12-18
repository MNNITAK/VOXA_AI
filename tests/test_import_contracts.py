"""Each import-linter contract in pyproject.toml breaks when its rule is broken (§1.3).

A contract that names the wrong package passes forever, so every one is run
against a copy of the source with one offending import added. That the real
source passes is CI's ``lint-imports`` step.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("importlinter", reason="import-linter is a CI tool, not an app dependency")

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("core", "control_plane", "worker", "scripts")


@pytest.fixture
def source_copy(tmp_path: Path) -> Path:
    for package in PACKAGES:
        shutil.copytree(
            ROOT / package, tmp_path / package, ignore=shutil.ignore_patterns("__pycache__", "*.onnx")
        )
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    return tmp_path


def _broken(root: Path) -> set[str]:
    result = subprocess.run(
        [sys.executable, "-c", "from importlinter.cli import lint_imports_command as c; c()", "--no-cache"],
        cwd=root,
        env={"PYTHONPATH": str(root), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    broken = set(re.findall(r"^(.+) BROKEN$", result.stdout, re.MULTILINE))
    assert (result.returncode != 0) == bool(broken), result.stdout + result.stderr
    assert "Contracts" in result.stdout, result.stdout + result.stderr
    return broken


def test_the_source_keeps_every_contract(source_copy: Path) -> None:
    assert _broken(source_copy) == set()


LAYERS = "api -> domain packages -> leaf modules -> db.models"


def test_db_may_install_the_tenancy_guard(source_copy: Path) -> None:
    with (source_copy / "control_plane/db/session.py").open("a") as handle:
        handle.write("\nimport control_plane.tenancy.guard\n")
    assert _broken(source_copy) == set()


@pytest.mark.parametrize(
    ("file", "line", "contract"),
    [
        ("core/engine/text.py", "import control_plane.crypto", "core imports neither the control plane nor the worker"),
        ("core/engine/text.py", "import bench.engine_latency", "core imports neither the control plane nor the worker"),
        ("worker/reporter.py", "import tests.fakes", "worker imports only core"),
        (
            "control_plane/services/users.py",
            "import worker.reporter",
            "the control plane imports no worker, script, benchmark or test code",
        ),
        ("control_plane/db/session.py", "import control_plane.services.users", "db imports no domain package"),
        (
            "control_plane/services/users.py",
            "from openai import AsyncOpenAI",
            "the control plane never imports a provider adapter or SDK directly",
        ),
        ("worker/reporter.py", "import control_plane.db.session", "worker imports only core"),
        (
            "control_plane/services/vad.py",
            "import control_plane.api.schemas",
            "nothing but the app entry point imports control_plane.api",
        ),
        (
            "control_plane/not_planned/__init__.py",
            "import control_plane.api.schemas",
            "nothing but the app entry point imports control_plane.api",
        ),
        ("control_plane/not_planned/__init__.py", "", LAYERS),
        ("control_plane/metering/ledger.py", "import control_plane.services.users", LAYERS),
        ("control_plane/compliance/audit.py", "import control_plane.compliance.gate", LAYERS),
        ("control_plane/db/models/vad.py", "import control_plane.tenancy.scope", LAYERS),
        # A package that does not exist yet is checked as soon as it does.
        ("control_plane/jobs/__init__.py", "import control_plane.services.users", LAYERS),
        (
            "control_plane/scheduler/__init__.py",
            "",
            "scheduler -> briefs, compliance, jobs, services.telephony, never back",
        ),
        (
            "control_plane/services/telephony.py",
            "import control_plane.compliance.audit",
            "services.telephony imports only compliance.permit from the control plane",
        ),
        (
            "control_plane/services/users.py",
            "import core.providers.llm.groq",
            "the control plane never imports a provider adapter or SDK directly",
        ),
    ],
)
def test_a_violation_breaks_the_contract(source_copy: Path, file: str, line: str, contract: str) -> None:
    path = source_copy / file
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as handle:
        handle.write(f"\n{line}\n")
    if file == "control_plane/scheduler/__init__.py":
        with (source_copy / "control_plane/briefs/compile.py").open("a") as handle:
            handle.write("\nimport control_plane.scheduler\n")
    assert contract in _broken(source_copy)
