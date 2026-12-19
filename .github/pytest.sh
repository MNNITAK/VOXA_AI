#!/usr/bin/env bash
# pytest, plus one annotation per failed test: its name and the first line of the
# failure. Annotations can be read without signing in to GitHub, the log cannot.
set -uo pipefail
log="$(mktemp)"
pytest -q -rfE "$@" | tee "$log"
status=$?
# Only after the summary header: a test may print such a line itself.
sed -n '/^=* short test summary info =*$/,$p' "$log" | sed -nE 's/^(FAILED|ERROR) /::error::/p' | cut -c1-400
exit "$status"
