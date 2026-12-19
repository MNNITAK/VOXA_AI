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
| W0-2 secure access | `fix/w0-secure-access` | merged | 408 tests, re-review approved; must not deploy without W0-T; F1 pins ENVIRONMENT=production in server compose |
| W0-T tenancy | `fix/w0-tenancy-followups` (includes `feat/w0-tenancy`) | merged | 827 tests; both reviews approved; small follow-ups (pin_attempts scope, IS DISTINCT FROM, error hints) before P1 |
| W0-3 call lifecycle | `fix/w0-call-lifecycle` | in progress | started on top of the tenancy branch |
| W0-4 engine follow-ups | `fix/w0-engine-followups` | changes required | blocker: speech recognition idles out during long rings; then needs one real call to confirm answer detection |
| W0-5 sim harness (F9) | `feat/f9-sim-harness` | merged | approved; W0-4 removes the engine-gap xfails and wires answer handling |
| W0-6 CI and deploy follow-ups | `chore/w0-ci-postgres` | merged | lint bans, import contracts, benchmark job always on; isolation job switches on with W0-T |
| F1 public access | `feat/f1-public-access` | changes required | earlier blockers fixed; 2 small data-loss paths left in the rollback scripts; deploy needs domain + Clerk keys |
| F4 connectors | `feat/f4-connector-framework` | changes required | 3 blockers in spoken confirmation (double send, refusals read as yes, unheard read-back); Calendar, Gmail and Contacts are wave 2 |
| F6 dashboard shell | `feat/f6-dashboard-shell` | changes required | 4 small fixes (landing claims, first run with W0-T, voices default, error states), then integrates W0-T |
| Vobiz inbound | — | blocked | needs Vobiz call log (HUMAN_TODO) |
