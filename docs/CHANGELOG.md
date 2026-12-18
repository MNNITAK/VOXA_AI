# Changelog

Newest first.

## Unreleased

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
