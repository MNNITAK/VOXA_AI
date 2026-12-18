# Workstream status

Live table maintained by the orchestrator. States: planned, in progress, in review,
merged (to `integration`), blocked.

| Workstream | Branch | State | Notes / blockers |
|---|---|---|---|
| Phase 0 docs | `chore/phase0-planning` | merged | PRODUCT_LAYERS, CURRENT_STATE, PHASE0_FINDINGS, BETA_SCOPE, HUMAN_TODO |
| Architecture | integration (docs) | merged | Revision 3 resolves all 23 review findings (§18) |
| CI (part of W0-6) | `chore/ci` | merged | pytest, ruff, dashboard build, gitleaks; Postgres job pending |
| Engine fixes B5/B6/B8 (part of W0-4, W0-3) | `fix/engine-turn-prompt` | merged | reviewer APPROVE; follow-ups: hold idle clock until answered, non-overridable honesty rule |
| Test temp dir | `chore/test-tmpdir` | merged | parallel suites no longer collide |
| W0-1 contracts | `chore/w0-contracts` | merged | 328 tests on Postgres; re-review approved; follow-ups N1-N6 assigned to W0-4 and W0-6 |
| W0-2 secure access | `fix/w0-secure-access` | in review | fixes done, 408 tests; re-review running; must not deploy without W0-T |
| W0-T tenancy | `feat/w0-tenancy` | planned | after W0-1, W0-2 |
| W0-3 call lifecycle | `fix/w0-call-lifecycle` | planned | after W0-T |
| W0-4 engine follow-ups | `fix/w0-engine-followups` | in progress | E1-E5, flaky reprompt test, contract follow-ups N2/N4/N5 |
| W0-5 sim harness (F9) | `feat/f9-sim-harness` | changes required | must model ringing like the worker; merges after W0-4; its 4 engine bugs confirmed real |
| W0-6 CI and deploy follow-ups | `chore/w0-ci-postgres` | in review | 390 tests; image smoke to be proven on GitHub (local Docker cannot start containers) |
| F1 public access | `feat/f1-public-access` | blocked | needs domain + Clerk keys (HUMAN_TODO) |
| Vobiz inbound | — | blocked | needs Vobiz call log (HUMAN_TODO) |
