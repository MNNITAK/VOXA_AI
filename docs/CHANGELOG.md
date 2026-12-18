# Changelog

Newest first.

## Unreleased

### Fixed
- Engine: "Are you still there?" no longer fires right after the greeting or a
  long agent reply. Caller silence is now measured from when the agent stopped
  being audible, not from session creation (ring time) or the caller's last
  word (B5).
- Calls: contacts whose captured fields hold numbers or booleans no longer
  crash `launch()` or the worker; prompt variables are stringified and `None`
  values dropped (B6).
- Prompt: the agent is told it is an AI assistant, must never pretend to be
  human, and confirms it is an AI when asked. The identity line is
  direction-aware ("calling on behalf of" outbound, "answering calls" inbound,
  neutral otherwise); dispatch payloads now carry `direction` (B8).

### Added
- ci: GitHub Actions workflow (`.github/workflows/ci.yml`) on pushes to
  main, integration and `feat/**`, `feature/**`, `fix/**`, `chore/**`, and on
  PRs to main/integration. Jobs: pytest on Python 3.12 (SQLite), ruff,
  dashboard lint + build on Node 22, and a gitleaks history scan. No secrets
  are required.
- chore(lint): lenient ruff config in `pyproject.toml` (E9 + pyflakes, F401
  ignored for now).
- ci: `.gitleaks.toml` keeps every default rule and only allowlists the known
  fake credentials under `tests/`.
- Known gaps: dashboard lint is non-blocking (two
  `react-hooks/set-state-in-effect` errors in
  `dashboard/components/agents/AgentEditor.tsx`); no Postgres test run because
  `tests/test_api.py` and `tests/test_vad_api.py` hard-set `DATABASE_URL` to
  SQLite.
