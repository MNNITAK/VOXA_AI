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
| W0-3 call lifecycle | `fix/w0-call-lifecycle` | merged | 1152 tests, review approved; one real call must confirm answer detection before release |
| W0-4 engine follow-ups | `fix/w0-engine-followups` | merged | 2216 tests; wave 0 complete; real STT lag and answer detection to be confirmed on the first real call |
| W0-5 sim harness (F9) | `feat/f9-sim-harness` | merged | approved; W0-4 removes the engine-gap xfails and wires answer handling |
| W0-6 CI and deploy follow-ups | `chore/w0-ci-postgres` | merged | lint bans, import contracts, benchmark job always on; isolation job switches on with W0-T |
| F1 public access | `feat/f1-public-access`, `fix/stack-ci-diagnostics` | merged | real-container upgrade and rollback green; domain, static address, Clerk production and DNS done; waits for Google client and owner approval to deploy |
| F4 connectors | `feat/f4-connector-framework` | merged | 1659 tests, GitHub green; live-call tests switch on when W0-4 merges; Calendar, Gmail and Contacts are wave 2 |
| F6 dashboard shell | `feat/f6-dashboard-shell` | merged | 841 tests and GitHub green; contact address for /legal needed from the owner |
| F2 scheduler | `feat/f2-scheduler` | merged | 2475 tests; edits of series, retries and reserved lines reviewed |
| F3 compliance gate | `feat/f3-compliance-gate` | merged | spending limits on every call; $0.03 a minute still to be checked against a Vobiz bill |
| F5 briefs and events | `feat/f5-briefs-events`, `fix/f5-followups` | merged | 1914 tests; fair job queue, dead-event replay and action caps done; no dashboard pages for briefs, webhooks or notices yet |
| F8 inbound routing | `feat/f8-inbound-routing` | merged | inbound reaches the live server since 2026-12-19; restrict the trunk to carrier IPs |
| B1 business knowledge | `feat/b1-knowledge` | merged | documents, web pages, fact sheet, sample brochure; search by meaning is optional (embedder profile) |
| B7 business actions | `feat/b7-actions` | merged | booking, owner notice, payment links, all off by default; later: Google Sheets, transfers |
| P1 personal core, P3 reminders | `feat/p1-personal-core`, `feat/p1-verification-call` | merged | notes, tasks, reminders, phone verification call, PIN; needs SHARED_DID and SERVICE_TOKEN on the server; one real verification call still to make |
| B2 agent builder | `feat/b2-builder` | merged | verdict quality still to be checked with a real model |
| B3 leads | `feat/b3-leads` | merged | B4 follow-ups in review |
| B4 lead follow-ups | `feat/b4-followup` | merged | second release; pages still to be checked in a browser |
| B5 owner dashboard, analytics, daily summary | `feat/b5-owner-dashboard` | merged | second release; pages still to be checked in a browser |
| B6 scheduled calls with a purpose | `feat/b6-intent-calls` | merged | second release; pages still to be checked in a browser |
| P4 overnight tasks | `feat/p4-overnight` | merged | second release; pages still to be checked in a browser |
| P5 wake-ups, snooze, Today page | `feat/p5-wakeups` | merged | second release; pages still to be checked in a browser |
| P6 daily rhythm | `feat/p6-daily-rhythm` | merged | second release; pages still to be checked in a browser |
| Vobiz inbound | — | works | calls reach the worker since 2026-12-19; outage guide in scripts/diagnose_inbound.md |
