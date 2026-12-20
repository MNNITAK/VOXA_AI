# Phase 0 findings — code vs CURRENT_STATE.md (18 Dec 2026)

Verified by four read-only explorers (control plane, worker/engine, CRM/routing,
dashboard/auth/deploy) against `main` @ 79ef884. File references are to that commit.

## A. Discrepancies with CURRENT_STATE.md

| # | Claim | Reality |
|---|---|---|
| D1 | ~70 endpoints | Correct: 70 HTTP routes + 2 WebSockets (+ `/health`, `/`). |
| D2 | API protected by X-API-Key | Global key only; **no-op if `API_KEY` unset**. `meta` (7) and `monitor` (3 HTTP + 2 WS) routers have no auth. `POST /monitor/ingest/event` is unauthenticated and can finalise any call. |
| D3 | Workspaces/auth: Partial | Scope/Clerk code exists (`api/deps.py` `resolve_scope`) but **no route uses it**. No query filters by `workspace_id`; agents/campaigns are never tagged. Credentials are global. No way to issue workspace keys. |
| D4 | Key vault: keys never returned | Not returned by REST, but **all decrypted provider keys are shipped in LiveKit job metadata** (`telephony.py:122-131`) and in the inbound-resolve response. |
| D5 | Campaigns: Partial | Worse: pause is not honoured by `/start`; `calling_window`, `scheduled_at`, workspace caps are stored, never enforced; retries never fire (see B2). |
| D6 | Scheduled calls | `launch(scheduled_at=)` stores a row; `due_scheduled_calls()` has **no caller**; overrides are not persisted, so a scheduler could not rebuild the call. |
| D7 | Batch with concurrency limit | Dials run sequentially; the semaphore is a no-op. |
| D8 | CRM follow-ups | `next_action` text saved; `next_action_at` never set automatically. |
| D9 | Call duration not recorded | **Wrong — duration is recorded** (82.86 s on the test call). Real issue: `answered_at` never set for outbound, so duration includes ring time. |
| D10 | Postgres in production | Code/compose default to SQLite; production VM uses Postgres via a server-only override. Schema is built by `create_all` + `_ensure_schema` at boot; the 5 Alembic revisions are not authoritative and have drift. |
| D11 | Private ports | True on the VM (override binds 127.0.0.1); stock `docker-compose.yml` publishes 8000/3000/5432 on 0.0.0.0. |
| D12 | STT backup missing | Deepgram is already in the default chain; only the key is missing. |
| D13 | README | Says "no migration tool" (Alembic exists). |

## B. Defects found (not in CURRENT_STATE)

| # | Severity | Defect |
|---|---|---|
| B1 | Critical (on public deploy) | Dashboard proxy injects the global operator key for **anonymous** visitors; `/api/ws-url` hands the key to any browser; Clerk middleware protects nothing. |
| B2 | High | Worker never reports `no_answer`/`busy`: unanswered calls end `completed`, so retry logic never triggers. |
| B3 | High | Double-dial paths: concurrent `/campaigns/{id}/start`; `/calls/retry-failed` re-dials on every invocation (all workspaces); retry of a campaign call double-counts; dial happens before the Call row commits. |
| B4 | High | `contacts.resolve` insert race does `session.rollback()` on the outer transaction, discarding earlier rows in batch/campaign requests. |
| B5 | High | "Are you still there?" root cause: `TurnDetector.idle_ms()` counts from detector construction and is never reset by agent speech; outbound sessions start while the phone rings. Affects any long agent turn, not only the greeting. |
| B6 | Medium | `variables: dict[str,str]` with validate_assignment: numeric/boolean captured fields fed back as variables crash the next `launch()` to that contact. |
| B7 | Medium | In-call `transfer_call` dials an LLM-chosen destination via SIP REFER — an uncontrolled outbound leg. |
| B8 | Medium | Prompt `VOICE_RULES` forbids mentioning being an AI — contradicts mandatory AI disclosure. Identity line says "answering calls" on outbound. |
| B9 | Medium | Naive datetimes accepted and treated as UTC (5h30 off for India); `Workspace.timezone` unused; `get_current_time` tool returns UTC. |
| B10 | Medium | `call_ended` report waits for up-to-35 s post-call analysis and has no ack; a lost message leaves the row `dialing` forever (no reconciler). |
| B11 | Low | Webhook tools unsigned, no SSRF guard; STT cost never recorded; `scripts/check_call.py` reads SQLite, not production DB. |

## C. Facts the architecture relies on

- Single PSTN choke point: `services/calls.py::launch` → `_dispatch` → `telephony.place_call` (only `create_sip_participant`). Callers: `POST /calls`, `/calls/batch`, `/campaigns/{id}/start`, `/calls/{id}/retry`, `/calls/retry-failed`, `scripts/make_test_agent.py`.
- Brief injection point: `build_system_prompt(cfg, extra_context=)` exists, unused (`core/config/prompt.py:155`).
- Tool system: `ToolConfig` (builtin|webhook), `ToolRegistry.execute`, `ToolResult.metadata` unused — room for confirm tokens. Tool results are dropped from `transcript_text()`.
- Post-call: `analyse_call` in worker → `call_ended` over monitor WS → `calls.finalise` → contact + campaign updates.
- Harness base: `tests/fakes.py` (fake STT/TTS/LLM), `scripts/simulate_call.py` (drives real `VoiceSession`, hardcoded analysis). Missing: fake telephony outcomes, injectable clock, personas, headless finalise.
- No latency benchmark exists. No CI. No event bus beyond in-memory `EventBus` + `MonitorHub`.
- Inbound self-test can reuse `telephony.list_inbound()`; `resolve_inbound` needs a dry-run flag.
- Users: one personal workspace per Clerk user exists (`clerk_org_id = "user:<id>"`); no phone, prefs, PIN, membership table.
