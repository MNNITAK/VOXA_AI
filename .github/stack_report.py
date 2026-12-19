"""Run a CI shell script; if it fails, say where in one annotation.

    python3 .github/stack_report.py deploy/ci_stack.sh

Annotations can be read without signing in to GitHub, the log cannot. They are
public, so the command is shown as it is written in the script, with nothing
filled in, and anything in the output that may be a secret is masked.

The script prints ``######## <phase>`` and, from an ERR trap, ``######## failed
at line <n>``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

MARK = "######## "
FAILED = re.compile(MARK + r"failed at line (\d+)")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
TELLING = re.compile(r"ERROR|FAIL|DOWN|\b[Ee]rror\b|Traceback|unhealthy|exited \(")
#: Compose's progress lines say nothing about a failure.
PROGRESS = re.compile(
    r"\s*(Container|Network|Volume|Image) \S+ +(Creat|Start|Runn|Wait|Stopp|Remov|Recreat|Healthy)\w*\s*"
)
SECRETS = (
    (re.compile(r"://[^\s/@]+@"), "://***@"),
    (re.compile(r"\b([A-Z][A-Z0-9_]{2,}=)\S+"), r"\1***"),
    (re.compile(r"(?i)\b(\w*(?:key|token|secret|password)\w*[\"']?\s*[=:]\s*)\S+"), r"\1***"),
    # Generated secrets are 43 characters long, JWT parts at least this long.
    (re.compile(r"[A-Za-z0-9_-]{24,}"), "***"),
)


def mask(line: str, values: list[str] = []) -> str:  # noqa: B006 - never changed
    for value in values:
        line = line.replace(value, "***")
    for pattern, replacement in SECRETS:
        line = pattern.sub(replacement, line)
    return line


def env_values(*files: Path) -> list[str]:
    """Values worth hiding; short ones are words like ``fake`` or ``localhost``."""
    values = set()
    for file in files:
        if file.is_file():
            pairs = (line.split("=", 1) for line in file.read_text().splitlines() if "=" in line)
            values |= {value.strip() for _, value in pairs if len(value.strip()) >= 12}
    return sorted(values, key=len, reverse=True)


def source(script: Path, number: int) -> str:
    """The command around a line, joined over trailing backslashes."""
    lines = script.read_text().splitlines()
    first = last = number - 1
    while first > 0 and lines[first - 1].endswith("\\"):
        first -= 1
    while last < len(lines) - 1 and lines[last].endswith("\\"):
        last += 1
    return " ".join(line.rstrip("\\").strip() for line in lines[first : last + 1])


def report(script: Path, output: list[str], status: int, values: list[str]) -> str:
    phase, command, tail = "before the first phase", f"unknown (exit code {status})", []
    for line in output:
        if match := FAILED.fullmatch(line):
            command = f"line {match[1]}: {source(script, int(match[1]))}"
        elif line.startswith(MARK):
            phase, tail = line.removeprefix(MARK), []
        elif line.strip() and not PROGRESS.fullmatch(line):
            tail.append(line)
    telling = [line for line in tail[:-12] if TELLING.search(line)][-8:]
    shown = [mask(line, values)[:300] for line in telling + tail[-12:]]
    return "\n".join([f"Phase: {phase}", f"Failed: {command[:400]}", *shown])


def annotation(message: str) -> str:
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::error::{escaped}"


def main() -> int:
    script = Path(sys.argv[1])
    process = subprocess.Popen(
        ["bash", str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    )
    output = []
    for line in process.stdout:
        print(line, end="", flush=True)
        output.append(ANSI.sub("", line.rstrip("\r\n")))
    status = process.wait()
    if status:
        home = Path.home() / "voxa-first-upgrade" / "old" / ".env"
        values = env_values(Path(".env"), Path(".env.backup"), home)
        print(annotation(report(script, output, status, values)), flush=True)
    return status if status >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
