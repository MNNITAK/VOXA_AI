# Voxa AI — Architecture (Phase 1, public beta)

Status: binding design for all builders. Revision 3: it resolves the 23 review findings and applies the orchestrator decisions (see §18 and §19).

- **Scope:** every feature in [PRODUCT_LAYERS.md](PRODUCT_LAYERS.md), as amended by [BETA_SCOPE.md](BETA_SCOPE.md) and the 18 Dec scope correction below.
- **Ground truth:** [PHASE0_FINDINGS.md](PHASE0_FINDINGS.md). File references are to `main` @ 79ef884 unless marked *(integration)*.

**Scope correction (overrides BETA_SCOPE "single user")**
- Anyone can sign in with Google. Each user gets exactly one workspace (`clerk_org_id="user:<clerk_user_id>"`).
- Each workspace owns its own agents, numbers, calls, contacts and leads, briefs, notes, tasks and reminders, and connector integrations. Isolation between users is mandatory.
- Out of scope: organisations, teams, roles, invitations, billing, and developer API keys.
- Provider keys (Sarvam, Groq, LiveKit, Vobiz trunk) are platform-level and shared.
- The shared Vobiz DID:
  - inbound: routes by caller ID to the user who verified that phone;
  - outbound: carries **only** personal-self, verification and platform-admin calls (decision for finding 4).
- Cost guards apply per user and globally.

---

## 0. Decisions at a glance

| # | Decision |
|---|---|
| A1 | **Tenancy:** one workspace per user. Every tenant row carries `workspace_id NOT NULL` with **no Python default**. Personal rows also carry `user_id`. The scope lives in a contextvar, which is the single source of truth. An ORM guard fails closed. Platform-wide reads go only through `platform_read()`, which is allow-listed to `compliance/` and `costguard`. |
| A2 | **Auth:** Clerk with Google only and open sign-up. Auto-provisioning creates the workspace. Admins are ordinary users with `is_platform_admin`. JWT `azp` is checked. |
| A3 | **Trust:** workspaces are `sandbox`, `approved` or `suspended`. Third-party dialing requires **all** of: `approved`, a **registered per-workspace DID**, and the full gate. Sandbox users may web-call, call their own verified phones (including the business self-demo mode), and use inbound personal calls. |
| A4 | **Shared DID** is used only for `personal_self`, `verification` and platform-admin calls. Anything else fails gate check `CALLER_ID_NOT_REGISTERED`. |
| A5 | **Postgres 16 + pgvector only.** Alembic is authoritative. A one-shot `migrate` service runs migrations. The admin role is separate from the app DB role. |
| A6 | **Every PSTN dial is a Call Brief attempt.** One dialer: claim → gate (global, workspace and phone locks) → commit → journalled dial. **Never** re-dial an attempt that is "possibly dialed". |
| A7 | **One compliance choke point.** `can_dial()` issues a `DialPermit` bound to the attempt. `place_call()` consumes it atomically and exactly once. Transfers need their own server-side permit. |
| A8 | **Secrets and personal data stay off LiveKit.** Job metadata is `{call_id, call_token}` only. The worker fetches its plan and credentials from `/internal`. Room names contain no phone digits. |
| A9 | **One `scheduler` process** (dialer, jobs, outbox, reconciler) plus a separate **`embedder` process.** Every handler re-enters the scope of the row it processes. |
| A10 | **Post-call analysis runs in the control plane.** The worker reports at once with an ack. Finalise upgrades one way only (reconciled → reported). Usage is a per-source ledger. |
| A11 | **All control-plane LLM calls go through one metered client**, which enforces per-user and pooled global budgets before each call. |
| A12 | **Engine guarantees are enforced in code:** non-interruptible disclosure; price guard; confirm-on-call; DTMF-only PIN; confirmed opt-out; transfer permit. |
| A13 | **Infrastructure:** single domain behind Caddy; dashboard runs in the same compose stack. Upgrading the VM to e2-standard-4 is a precondition for opening sign-up. |

---

## 1. Principles, module boundaries, dependency rules

### 1.1 Principles
1. **Contracts first.** W0-1 lands models, migrations 0006–0013, frozen signatures and stub routers before builders start.
2. **One path per concern:** dialer, gate, finalise, tool executor, LLM client, event emitter, scope resolver.
3. **Isolation fails closed.** A tenant-model statement without a scope raises. Platform-wide reads are explicit and allow-listed.
4. **Durable before effectful, journalled during.** Each external step is persisted before and after it happens. Recovery never repeats a step whose outcome is unknown.
5. **Clock-injected.** No `now()` in scheduling SQL.
6. **Fail closed** on security, compliance and spend. **Fail soft** on monitoring and analysis.
7. **Never place real calls from tests.** `TELEPHONY_BACKEND=fake` is forced, and a `PYTEST_CURRENT_TEST` guard backs it up.

### 1.2 Package layout (new in **bold**)
```
core/
  config/ schemas.py enums.py prompt.py (+ AGENT_NAME)        briefs/contract.py**
  **nlp/** timeparse.py numbers.py affirm.py optout.py
  engine/ session.py turn.py analysis.py **guards.py**
          **tools/** (package, split in W0-1): registry.py context.py bridge.py
                 builtins/{end_call,time,transfer,opt_out,confirm,pin,snooze}.py
  **sim/**  utils/**clock.py**
control_plane/
  db/**models/** base core calls crm campaigns vad jobs briefs compliance events connectors personal
                 leads knowledge sim usage
  **tenancy/** scope.py guard.py queries.py platform.py
  **security/** identity.py tickets.py service.py ratelimit.py calltoken.py
  **metering/** llm.py (MeteredLLM) ledger.py
  **jobs/ scheduler/ briefs/ compliance/ connectors/ events/ notify/ personal/ leads/ knowledge/ builder/ sim/**
  api/ **registry.py** + routers (incl. **admin internal hooks**)
**embedder/** app.py (internal HTTP, ONNX e5-small)
worker/ agent.py transport.py reporter.py **bridge.py** (plan/credentials/tool/pin client)
bench/ engine_latency.py live_latency.py knowledge_latency.py baseline.json
```

### 1.3 Dependency directions (enforced by import-linter in CI)
- `core` must not import `control_plane` or `worker`.
- `worker` may import only `core`, plus HTTP calls to `/internal`.
- Allowed chain: `api` → domain packages → `db.models`. Nothing imports `api`.
- Leaf modules: `tenancy`, `jobs`, `metering`, `events.outbox`, `compliance.audit`, `security`.
- `scheduler` → `briefs`, `compliance`, `services.telephony`, `jobs`, plus leaf modules, `events` and `db` (`scripts/lint_bans.py`). `scheduler/features.py` reads what each feature adds (§15.3).
- `services.telephony` → `compliance.permit` only (for the `AttemptJournal` protocol).
- `auth` and `crypto` are leaf modules too. `db.models` is the bottom layer; the rest of `db` may import leaf modules (the tenancy guard) but no domain package.
- The contracts live in `pyproject.toml` (`lint-imports`). **A new package under `control_plane/` must be placed in a layer there**; planned packages are already listed as optional.
- `tenancy.platform.platform_read()` may be imported only by `compliance/*` and `compliance/costguard.py` (`scripts/lint_bans.py`).

### 1.4 Latency-critical engine code
Files: `session.py`, `turn.py`, `vad.py`, `audio.py`, providers.

**Allowed:**
- idle hold until answered;
- `speech_guards`, `turn_hooks`, `extra_context`;
- `add_system_note()` (used after PIN verification);
- `pin_capture` mode, which drops STT text from transcript and LLM;
- `clock.monotonic()`;
- tool-package changes and prompt text.

**Forbidden:** DB or HTTP on the frame path, and new awaits before first audio.

The offline benchmark gate (§13) runs on every PR that touches these files. The live-under-load benchmark (§16) is a release gate.

---

## 2. Wave 0 — prerequisite fixes

### 2.0 Already merged into `integration`

| Item | State |
|---|---|
| B5 idle clock | `TurnDetector.mark_agent_active()` and `idle_ms = now − max(last caller speech, agent active)`; session feeds it from playback *(integration)*. **Done.** |
| B6 variables coercion | `mode="before"` validators on `AgentConfig.variables` / `RuntimeOverrides.variables` *(integration)*. **Done.** |
| B8 AI honesty prompt + direction-aware identity line | *(integration)*. **Done.** |
| CI | GitHub Actions: pytest on SQLite, ruff, dashboard build, gitleaks *(integration)*. **Done.** |

### 2.1 Remaining Wave 0 fixes

| ID | Fix |
|---|---|
| E1 **Done** | **Hold the idle clock until answered and media is ready.** The monitor loop sends no prompts until `session.answered_at` (epoch seconds) is set by `session.mark_answered()`: the transport calls it on `sip.callStatus=="active"`, and the first inbound media does it for web/inbound calls. Outbound sessions are built with `await_answer=True`, which also holds the greeting and drops early media; audio alone never counts as an answer there. If the status is not `active` within 45 s of the worker being ready (`ANSWER_TIMEOUT_S` in `worker/line.py`), or the line closes first, the worker deletes the room and reports `not-answered`. `mark_answered()` calls `mark_agent_active()`. The STT socket is opened at the answer too, in parallel with the greeting, because providers close one that gets no audio (Deepgram after 10 s); caller audio is kept meanwhile and sent first. Any STT stream the provider closes is replaced when the next caller audio arrives. Ring time does not count towards `max_call_duration_s`. Test: a 25 s ring before answer produces no prompt. |
| E2 **Done** | **Non-overridable honesty rule.** `build_system_prompt` appends a final `# Non-negotiable` section *after* `extra_context` and operator text: "Never claim to be human; if asked, say you are an AI assistant. Never invent facts; offer to confirm and call back." Tests assert it is the last section, even when the operator prompt contradicts it. Text added mid-call (`add_system_note()`, language directives) goes above it through `append_to_prompt()`. |
| E3 **Done** | **Per-source variable coercion before merge.** `_contact_variables()`, CSV/implicit variables and per-call variables are each coerced before merging (`merge_variables()`). Today a single bad source poisons the whole merge. |
| E4 **Done** | **Inbound variables.** `resolve_inbound` builds variables from the coerced `config.variables` (it currently reads raw contact fields after validation). |
| E5 **Done** | **`launch()` drops override variables (bug).** `config.variables = merged_variables` runs *after* `RuntimeOverrides.apply()` and overwrites `overrides.variables`. New precedence: agent → contact → per-call → override. Regression test included. |
| E6 | **Postgres CI job.** **Done** (W0-1, W0-6): the suite runs on Postgres only; see §14. |
| S1 | **Dashboard proxy.** Requires a Clerk session and forwards that user's JWT. No `X-API-Key` injection. Forwards the client IP in `X-Client-IP` plus `X-Proxy-Auth: <PROXY_SECRET>` (§9.2), and an allowlist of other headers. All routers except the public allowlist require `Scope`, attached per row in `api/registry.py`. The old global `API_KEY` is accepted nowhere; `ADMIN_API_KEY` (CLI only, `X-API-Key`) replaces it, and an install that still sets it without Clerk refuses to start. Any `ENVIRONMENT` other than development, dev, local or test is production (the image's default) and refuses to start without `AUTH_PROVIDER=clerk`, `AUTH_ISSUER`, `AUTH_AUTHORIZED_PARTIES`, `SERVICE_TOKEN` and `PROXY_SECRET`. **Done (W0-2).** |
| S2 | **Monitor stream auth.** Delete `/api/ws-url`. `POST /monitor/tickets` issues a single-use, 60 s, workspace-bound ticket, held in memory like the monitor hub. **Done (W0-2)**; the stream carries only the ticket's workspace (W0-T). |
| S3 | **Internal API.** `/internal/v1/*` requires `SERVICE_TOKEN` (`X-Service-Token`), in development too. Per-call endpoints also require the `X-Call-Token` minted at dispatch (§4.4), and so does a `call_ended` message on the ingest socket. Caddy returns 404 for `/internal/*`. **Done (W0-2, F1).** |
| S4 | **LiveKit payload hygiene.** Job metadata is `{call_id, call_token}` only. The worker fetches `GET /internal/v1/calls/{id}/plan`. Credentials come from `GET /internal/v1/credentials` (60 s cache). Room name is `call-<call_id[:12]>` for phone and web calls (no phone digits). Inbound rooms are named by LiveKit's dispatch rule, which puts the caller's number in the name; avoiding that needs `hide_phone_number`, which also hides the caller ID we route on. **Done (W0-2).** |
| S5 | **Clerk `azp` check.** `auth/clerk.py` verifies `azp ∈ AUTH_AUTHORIZED_PARTIES` and rejects otherwise, including a token with no `azp`. **Done (W0-2).** |
| D1 | **Alembic in production.** The production boot gate requires `alembic_version == head`. The stamp-and-verify procedure for the live database is in §16.3. CI runs `alembic check`. |
| L1–L3 | Dial only through the brief dialer (interim: commit `queued` before dialing). Double-dial paths are closed (§5). `contacts.resolve` uses a SAVEPOINT or `ON CONFLICT`. |
| L6 | **SIP outcomes.** The journalled dial (§5.2) maps `sip_status_code` from `wait_until_answered=True`: 486/600 → `busy`; 408/480/487/timeout → `no_answer`; 603/607/608 → `declined`, which is never redialled; a 487 is our own hang-up and never replaces another outcome; anything else → `failed` (`core/briefs/outcome.py`). The worker also reports `started` / `not-answered`, so outcomes survive a scheduler restart. It only knows LiveKit's disconnect reason, and `USER_REJECTED` covers both busy and declined, so it says `declined` and the SIP code corrects it. |
| L8 | **Call end.** As soon as the call ends, before anything that waits, the worker writes the report to a spool file on volume `worker-spool`, then POSTs it with 1/3/9 s retries and deletes the file on a 2xx, which the control plane sends only after its commit. A later worker drains what is left, for up to 3 days. Finalise is one-way (§5.7). |
| L10 | **Time zones.** API inputs must be `AwareDatetime`. The profile tz comes from the browser at first login; the workspace tz defaults from it. |
| L11 **Done** | Record STT cost in metrics, by audio streamed (`cost.stt`, `stt_audio_s`). |

### 2.2 W0-T — Tenancy

**Identity → scope**
- `api/deps.py` verifies the JWT (iss, exp, azp), resolves the user, then calls `workspace_for_identity`. The workspace is keyed to the verified subject (`user:<sub>`); an organisation in the token is ignored.
- `ADMIN_API_KEY` has no workspace: it opens `/admin/*` and answers 403 elsewhere.
- The admin special case in `deps.py` (admins mapped to `default`, provisioning skipped) is **deleted**. Admins provision like everyone else. Cross-workspace power exists only on `/admin/*`.
- First-login bootstrap is minimal and idempotent: workspace (sandbox), `user_profile` (tz from browser, `+91` notice), default `tool_policies` (one per risk tier, connector `*`), and an empty personal-assistant agent. It commits with a marker in `workspaces.settings` under a row lock (`services/bootstrap.py`), so parallel first requests create it once.
- Seeding demo content (starter business agent, sample brochure, sample presets) is **not** done here. It is an idempotent `bootstrap:{ws}` job, extended by P1 and B1 (finding 10).

**Scope plumbing (single source of truth)**
- `tenancy.scope.current: ContextVar[Scope | SystemScope | None]`. `session.info` is never consulted.
- `Scope(workspace_id, user_id, is_admin)` is set by the request dependency.
- `system_scope(reason)` is for scheduler, internal routes and migrations. `with_scope(ws)` re-enters a tenant scope.
- `platform_read()` is a nested marker that is valid only inside `system_scope` or a tenant scope, and only from allow-listed modules (AST test). It lifts the tenant filter for **reads of platform-wide tables and cross-workspace aggregates** (see §6.2).

- A request starts and ends with no scope (`tenancy/middleware.py`, plain ASGI). The auth dependency of the route's class in `api/registry.py` enters it: `U` → the caller's `Scope`; `A` and `S` → `SystemScope`; `WorkerCall` → the call's workspace; `H`, `public` and `ws` → none until the handler enters one.
- A system scope is **unfiltered**. Use it to find a row (`locate()`), then `with_scope(row.workspace_id)`. The modules that may enter it are listed in `tests/isolation/test_guard.py`.
- `tenancy.queries.require_scoped(session, Model, id)` resolves every id a client sends; it raises `NotFound`, answered as 404.
- A spawned task keeps the scope it was started in.

**Guard (`tenancy/guard.py`)**, two layers: the ORM hooks below make statements correct, and `before_cursor_execute` on the engine reads the final SQL and refuses any statement naming a tenant table without its workspace filter. Core tables, raw SQL and bulk helpers therefore fail in a tenant scope.
- `workspaces` and `users` are confined too: a tenant sees its own one row of each.
- Links are checked: a flushed or updated column that holds a tenant row's id (foreign key, or listed in `SOFT_REFERENCES`) must name a row of the same workspace, else `CrossTenantReference` (404). A test fails on an `*_id` column nobody classified.
- The SQL layer reads each query block (SELECT, UPDATE, DELETE) by itself: every tenant table in it needs its own filter as a whole `AND` condition of that block's `WHERE` or `JOIN ... ON`. A filter in an `OR`, a `NOT` or another block does not count.
- Refused in a tenant scope because they could cancel a filter that is there: raw fragments (`text()`, `literal_column()`), word operators such as `.op("OR")`, `FULL JOIN`, a write inside a SELECT or CTE, and a subquery as an attribute value in a flush. Run the query first, or write it with column expressions; `func.timezone()` replaces `AT TIME ZONE`.
- A tenant scope cannot set the columns that decide what it may do (`users.is_platform_admin`, `workspaces.trust_level`, …: `_PLATFORM_OWNED`).
- `jobs.idempotency_key` is unique across workspaces: in a tenant scope it must come from `tenancy.queries.tenant_key()`.
- Never `yield` from an async generator inside `system_scope`: the consumer's code runs in it too.
- Accepted forms for the harmless statements it refuses:

  | Refused | Write instead |
  |---|---|
  | A select of only `extract()`, `percentile_*()` or an ordered `array_agg()` | the same with `.select_from(Model)` |
  | `select(exists().where(...))` | `select(select(Model.id).where(...).exists())` |
  | A label with a table's name (`calls`, `events`) used in `GROUP BY` / `ORDER BY` | another label (`call_count`) |
  | `joinedload(A.b).joinedload(B.c, innerjoin=True)` | leave `innerjoin` out, or `selectinload()` |
  | `.op("AT TIME ZONE")`, `text("interval '1 day'")` | `func.timezone(zone, column)`, a `timedelta` |
- Refused even though harmless, to stay simple: `UPDATE … FROM` / `DELETE … USING` a second tenant table (use an `IN` subquery), `INSERT … SELECT`.
- Known ways around, all explicit: `system_scope`, `platform_read`, a second engine or `make_transient*` (both banned by test), the database driver itself.
- `do_orm_execute`:
  - SELECT/UPDATE/DELETE get `with_loader_criteria(WorkspaceMixin, ws filter, include_aliases=True)`.
  - **INSERT statements** (Core `insert(Model)`, `on_conflict_do_*`) are inspected. A row whose `workspace_id` is missing or ≠ scope raises.
  - Under `platform_read()`, a non-SELECT raises.
  - No scope at all raises `ScopeMissing`.
- `before_flush` stamps `workspace_id` on new `WorkspaceMixin` objects and raises on a mismatch.
- `WorkspaceMixin.workspace_id` has **no default**, so a row that escapes stamping fails NOT NULL instead of landing in `default` (finding 2).
- `OptionalWorkspaceMixin` marks system tables whose rows may belong to a workspace (`events`, `jobs`; `workspace_id` NULL = platform row). The guard applies the same criteria, INSERT inspection and stamping to it. The filter is plain equality, so a tenant scope never sees NULL rows; only a system scope reads or writes them.
- Every table carries exactly one marker (test), except `workspaces` and `users`.
- `PlatformMixin` marks platform tables: `credentials`, `provider_profiles`, `platform_dnc`, `dnd_registry`, `system_flags`, `rate_limits`, `usage_ledger_global` view, `webhook_receipts`.
- Platform tables are writable only in `system_scope`, which `/admin/*` routes run in. A tenant request that has to write one (rate limits, platform DNC) enters `system_scope` around just that write.
- A tenant scope may read platform tables, except those that tell one tenant about another (`_CROSS_TENANT`: `platform_dnc`, `pin_attempts`, `rate_limits`): `platform_read()` in `compliance/`, a narrow `system_scope` elsewhere. Call `session.flush()` before entering that `system_scope`: rows still pending would otherwise be written in it, unstamped and unchecked.
- Raw `text()` SQL on tenant tables is banned except in `scheduler/claim.py` and migrations (AST test). `compliance/` uses the ORM plus `platform_read()`.
- Child tables gain `workspace_id`: `campaign_contacts`, `vad_chunks`, `vad_sessions` (exists), `brief_attempts`, `webhook_deliveries`, `lead_score_history`, `knowledge_chunks`, `deferred_task_runs`, `sim_results`.

**Platform resources** (admin-only routes): credentials, provider profiles, shared DID, DID assignment, trust approvals, global caps and kill switch, platform DNC. Users see agent readiness only as ready / not ready.

**Isolation suite (growing; finding 10)**
- `tests/isolation/registry.py` holds `RESOURCE_FACTORIES`: a dict from resource name → `async factory(client_as_user) -> id` plus its route templates.
- W0-T registers the existing resources (agent, number, call, contact, campaign, vad trace).
- **Every later workstream must register its resources in the same PR** (a reviewer checklist item, plus a test that fails if a router's path parameter has no registered factory).
- The generated matrix: for every route with a path id, user B with user A's id gets 404 (GET/PATCH/DELETE/actions). Lists, exports and SSE/WS streams contain no rows from A.
- Guard unit tests:
  - unscoped query raises;
  - Core insert with a foreign `workspace_id` raises;
  - `session.get` in `api/` is lint-banned;
  - `platform_read` outside the allowlist fails the AST test.
- Compliance tests go through the **real guard**:
  - a platform DNC entry created from A's call blocks B's brief;
  - per-phone platform frequency caps count A's and B's calls;
  - global caps sum all workspaces.

---

## 3. Database schema

**Conventions:**
- UUID string PKs for domain rows; `bigserial` for logs.
- `timestamptz`, `jsonb`.
- Tenant tables use `WorkspaceMixin` (NOT NULL, no default) and put `workspace_id` first in composite indexes.
- Platform tables use `PlatformMixin` (no `workspace_id`).
- The DB roles are split:
  - `voxa_owner` runs migrations.
  - `voxa_app` is the runtime role: no DDL, and only `INSERT, SELECT` on `compliance_audit`, `tool_audit` and `consent_records` (append-only).

### 3.1 Existing-table changes (rev 0007)

| Table | Change |
|---|---|
| `workspaces` | `timezone` (no implicit UTC; set at bootstrap; existing `UTC` values, which were only ever the column default, become `Asia/Kolkata`); `trust_level` (`sandbox`/`approved`/`suspended`); `settings jsonb`; `owner_user_id`. Insert workspace `platform` (owns the shared DID and the "Voxa info" agent). |
| `calls` | Add: `brief_id`, `attempt_id`, `principal` (`user`/`third_party`/`unknown`), `principal_user_id`, `pin_verified_at`, `call_token_hash`, `answered_at` (now set), `last_heartbeat_at`, `final_source` (`none`/`reconciled`/`reported`), `finalised_at`, `analysis_rev int`, `analysis_status`, `ended_reason`, `sip_status_code`, `redacted bool` (verification calls). Indexes `(workspace_id, created_at)`, `(phone_number, created_at)`. |
| `contacts` | Add `timezone`, `language`. |
| `phone_numbers` | Add `routing_strategy`, `unknown_caller_policy`, `fallback_agent_id`, `outbound_trunk_id` (LiveKit outbound trunk for this DID), `registered_at` and `registration_ref` (admin-recorded DLT/header registration; required for third-party outbound), `is_shared bool`. |
| `campaigns` | Add `kind` (`campaign`/`intent_batch`), `brief_template`. |
| `campaign_contacts`, `vad_chunks` | Add `workspace_id` (backfilled from parent). |

### 3.2 New tables

**Jobs and platform plumbing (0008)**
- **jobs** (system table that carries `workspace_id NULL` for handlers): `id bigserial`, `workspace_id`, `kind`, `payload`, `run_at`, `priority`, `status`, `attempts`, `max_attempts`, `lease_owner`, `lease_until`, `last_error`, `idempotency_key UNIQUE NULL`, `finished_at`. Partial indexes on queued and running rows.
- **rate_limits** (platform): PK `(key, window_start)`, `count`.
- **system_flags** (platform): `key` PK, `value`, `updated_at`.
- **usage_ledger** (0008, finding 16):
  - Columns: `workspace_id`, `day date` (IST), `source_kind` (`call`/`llm`/`sim`/`web_call`/`verification`), `source_id`, `category` (`calls`/`seconds`/`usd`), `pool` (`self`/`sandbox`/`approved`/`platform`), `amount numeric`, `updated_at`.
  - **UNIQUE (`source_kind`, `source_id`, `category`)**. Writers *upsert the absolute value* for that source. Repeated finalise or analysis therefore never double-counts.
  - Daily totals are `SUM … WHERE workspace_id = :ws AND day = :d` (index `(workspace_id, day)`). Global totals use `platform_read()` with `SUM … WHERE day = :d GROUP BY pool`.

**Briefs (0009)**
- **call_briefs**:
  - Identity: `id`, `workspace_id`, `user_id`, `created_by` (`user`/`api`/`system:lead_engine`/`tool:personal`/`admin`).
  - Classification: `kind`, `preset`, `status`, `paused_at`, `requested_purpose`, `self_demo bool`, `is_series`, `parent_brief_id`, `root_brief_id`.
  - Links: `campaign_id`, `agent_id`, `contact_id`, `lead_id`.
  - Target: `target_phone`, `target_name`, `target_language`, `target_timezone`.
  - Spec and schedule: `spec jsonb`, `run_at`, `next_attempt_at`, `tz`, `recurrence`, `expires_at`, `retry_max`, `attempts_made`.
  - Results: `idempotency_key`, `spec_hash`, `result`, `outcome`, `failure_reason`, `completed_at`, `cancelled_at`, `version`.
  - Constraints: UNIQUE `(workspace_id, idempotency_key)`. Claim index: partial `(next_attempt_at, workspace_id) WHERE status='scheduled' AND paused_at IS NULL AND NOT is_series`.
- **brief_attempts**:
  - Columns: `id`, `workspace_id`, `brief_id`, `attempt_no`, `call_id UNIQUE`, `effective_purpose`, `state`, `lease_owner`, `lease_until`, `permit_nonce`, `permit_used_at`, `dispatch_id`, `sip_requested_at`, `sip_call_id`, `answered_at`, `ended_at`, `call_status`, `sip_status_code`, `audit_id`, `error`.
  - `state` is one of `claimed`, `dispatching`, `dispatched`, `sip_requested`, `answered`, `ended`, `abandoned`, `unknown`.
  - **UNIQUE (`brief_id`, `attempt_no`)**.

**Compliance (0010)**
- **compliance_audit** (append-only by grant): `id bigserial`, `occurred_at`, `workspace_id`, `brief_id`, `attempt_id`, `call_id`, `phone`, `purpose`, `kind` (`dial`/`transfer`/`verification`), `verdict`, `exempt`, `reason_codes text[]`, `checks jsonb`, `actor`, `gate_version`.
- **platform_dnc** (platform; finding 2/21): `phone PK`, `source` (`opt_out_confirmed`/`admin`/`ncpr`), `call_id`, `workspace_id_origin`, `created_at`, `cleared_at`, `cleared_reason`.
- **dnc_entries** (tenant): `id`, `workspace_id`, `phone`, `source` (`opt_out_unconfirmed`/`manual`/`import`), `reason`, `call_id`. UNIQUE `(workspace_id, phone)`. Backfilled from `contacts.do_not_call`.
- **dnd_registry** (platform; finding 22): `phone PK`, `preference` (`fully_blocked`/`partial categories`), `source` (`ncpr_file:<date>`/`seed_test`), `imported_at`.
- **consent_records** (append-only): `id`, `workspace_id`, `phone`, `contact_id`, `kind` (`recording`/`ai_disclosure`/`marketing`/`personal_self`), `status` (`notified`/`not_delivered`/`granted`/`withdrawn`), `method`, `evidence jsonb`, `recorded_at`.

**Events and webhooks (0011)**
- **events**: `id bigserial`, `event_uid`, `workspace_id`, `type`, `subject_type`, `subject_id`, `payload`, `occurred_at`, `dispatched_at`.
- **webhook_subscriptions** (tenant).
- **webhook_deliveries** (tenant; `UNIQUE(subscription_id, event_id)`).
- **webhook_receipts** (platform; finding 23): `provider`, `event_id`, `received_at`, PK `(provider, event_id)`. Inbound Razorpay/Telegram dedupe.

**Connectors (0012)**
- **connector_accounts**: `workspace_id`, `user_id`, `connector_id`, `status`, `auth_kind`, `ciphertext`, `scopes`, `expires_at`, `account_label`, `external_account_id`, `settings`, health fields. UNIQUE `(workspace_id, connector_id, account_label)`.
- **oauth_states**: `state PK`, `workspace_id`, `user_id`, `connector_id`, `code_verifier`, `cookie_nonce_hash`, `redirect_to`, `expires_at`, `consumed_at`.
- **tool_policies**: `money` can never be `auto`.
- **pending_confirmations**, **tool_audit** (append-only).

**Personal (0013 — moved into W0-1; finding 10)**
- **user_profile**: `user_id PK`, `workspace_id UNIQUE`, `display_name`, `timezone`, `language`, `voice_id`, `greeting_style`, quiet hours, `pin_hash` (argon2id, **6–8 digits**), `require_pin_inbound` (default true), `personal_agent_id`, `telegram_chat_id`, `telegram_link_code_hash`, `notify_email`, `notify_prefs`, `morning_report_at`, `wakeup_retry_every_min`, `wakeup_max_attempts`, `escalation_phone_id`.
- **pin_attempts** (finding 8): `id bigserial`, `user_id`, `caller_e164`, `call_id`, `ok`, `at`. Index `(user_id, caller_e164, at)`.
- **user_phones**:
  - Columns: `id`, `workspace_id`, `user_id`, `e164`, `label`, `is_primary`, `verified_at`, `pending_claim_until` (cooling-off), `code_hash`, `code_expires_at`, `code_attempts`.
  - Partial UNIQUE `(e164) WHERE verified_at IS NOT NULL`.
  - **Takeover rules** (§11.1 P1) are enforced in the service layer.
- **notes**: tsv generated + `embedding vector(384)`.
- **tasks**.
- **deferred_batches**, **deferred_task_runs**.
- `CREATE EXTENSION vector`.

**Business (C2: 0017–0019)**
- **leads**: one per contact, and one more for self-demos. UNIQUE `(workspace_id, contact_id, is_demo)`. Latest score, temperature, why, next action and signals; stage, tags, notes; `interactions`, `no_answer_streak`; `followup_state`/`_step`, `next_followup_at`, `auto_recalls_total`. `call_briefs.lead_id` points here (SET NULL).
- **lead_score_history**: UNIQUE `(lead_id, call_id, analysis_rev)`, so a repeated job writes once.
- **followup_runs**: UNIQUE `(lead_id, rule, step)`.
- **lead_policies**: a workspace's own weights and follow-up rules. No row means the defaults.
- **knowledge_sources** (the upload itself until the ingest job has read it, `rev`), **knowledge_chunks** (`workspace_id`, `agent_id`; tsv, trigrams on `question`, `embedding vector(384)`), **agent_fact_sheets** (a draft and the approved text). `agent_id` NULL: for every agent of the workspace. `pg_trgm`.
- **sim_runs**, **sim_results**.

### 3.3 Revision order and backfills
Linear chain. The Integrator re-parents later revisions on merge.

| Rev | Branch | Content | Backfill |
|---|---|---|---|
| 0006 | W0-1 | Reconcile drift. Run only after stamp-verify (§16.3). | — |
| 0007 | W0-1 | Existing-table changes, child `workspace_id`, `platform` workspace, shared DID → `platform` with `is_shared`, `by_caller_id`. | `default.trust_level='approved'`; `campaign_contacts`/`vad_chunks` `workspace_id` from parent. |
| 0008 | W0-1 | jobs, rate_limits, system_flags, usage_ledger. | Ledger rows from today's calls. |
| 0009 | W0-1 | Briefs and attempts. | Scheduled calls → briefs (**status `draft`**). Queued campaign contacts → **`draft`** briefs under their campaign, for the owner to review and re-schedule (finding 18). |
| 0010 | W0-1 | Compliance tables, DB role grants. | `contacts.do_not_call` → workspace `dnc_entries`. |
| 0011 | W0-1 | Events, webhooks, receipts. | — |
| 0012 | W0-1 | Connectors. | — |
| 0013 | W0-1 | `vector` extension; personal tables. | — |
| 0014 | F2 | `call_briefs.priority`, `deferred_since`, `failing_since`, `occurrence_at`, `series_version`; `brief_attempts.refused_at`. | — |
| 0015 | F5 | Event retries and dead state, `tx` columns, `consecutive_slow`, purge indexes. | — |
| 0016 | F5 | Deliveries in flight, `answered_at`, `trouble_since`, purge index for jobs. | — |
| 0017 | C2 | Leads, score history, follow-up runs, policies; `call_briefs.lead_id` becomes a foreign key. | An unscored lead per contact a business agent has called or talked to. Not for the personal assistant's calls, calls with the owner or to their own phones, or erased calls. |
| 0018 | C2 | `pg_trgm`; knowledge sources, passages, fact sheets. | — |
| 0019 | C2 | Quality checks: runs and results. | — |
| 0020 | F8 | Data only: one form per phone number. Contacts, their leads and opt-outs kept as `0…` and `+91…` are merged; the stricter opt-out wins. | Rewrites phone columns. No way back. |
| 0021– | Wave 2 | Ranges per feature in §15.3. | — |

---

## 4. Call Brief contract (`core/briefs/contract.py`)

```python
Purpose = Literal["personal_self","verification","service","promotional"]
BriefKind = Literal["reminder","wakeup","followup","scheduled_intent","recall","campaign"]
RetryOn = Literal["no_answer","busy","failed","voicemail","no_response","unknown"]
class BriefTarget(_Base): phone: E164; contact_id: str|None=None; name: str|None=None; language: str|None=None; timezone: str|None=None
class PriceLimits(_Base): currency: Literal["INR"]="INR"; side: Literal["buyer","seller"]; target: Decimal; walk_away: Decimal
class BriefConstraints(_Base):
    max_duration_s: int=Field(300,ge=30,le=900); must_not_say: list[str]=[]; escalate_when: list[str]=[]
    authority: list[str]=[]; price: PriceLimits|None=None; tone: str|None=None
    disclose_ai: bool=True; recording_notice: bool=True
    escalation_phone_id: str|None=None        # must reference a verified user_phones row of the same user
class CaptureSpec(_Base): ...; class SuccessCriteria(_Base): ...
class RetryPolicy(_Base): max: int=Field(2,ge=0,le=10); backoff_s: list[int]=[900,3600]; only_if: list[RetryOn]=["no_answer","busy"]
class TimeWindow(_Base): start: time; end: time
class BriefSchedule(_Base): run_at: AwareDatetime|None=None; timezone: str; window: TimeWindow|None=None
    recurrence: str|None=None; retries: RetryPolicy=RetryPolicy(); expires_at: AwareDatetime|None=None
    stop_conditions: list[Literal["answered","goal_achieved","opted_out","declined"]]=["goal_achieved","opted_out"]
OnComplete = Annotated[Union[UpdateCrm, CreateTask, SendWebhook, NotifyOwner, ScheduleBrief], Field(discriminator="type")]
class BriefCreate(_Base): kind; preset: str|None; target: BriefTarget; agent_id: str|None; persona_override: PersonaOverride|None
    objective: str; context: BriefContext; constraints: BriefConstraints; success_criteria: SuccessCriteria|None
    schedule: BriefSchedule; on_complete: list[OnComplete]=[]; idempotency_key: str|None; parent_brief_id: str|None; campaign_id: str|None
class BriefResult(_Base): success: bool|None; outcome: CallOutcome; summary: str; captured: dict; final_values: dict
    reason: str; violations: list[str]; next_action: str|None; call_id: str; evaluated_at: AwareDatetime
```

- The workspace always comes from `Scope`.
- References (agent, contact, campaign, parent, escalation phone) are validated with `get_scoped`.
- `purpose` is never accepted from clients. It is derived, and **re-derived on every attempt** (§4.2).
- Verification calls are **not** briefs. They have their own path (§11.1 P1).

### 4.1 State machine
```
draft --schedule--> scheduled --claim+allow--> dialing --answered--> in_progress --ended+analyzed--> done
scheduled --defer--> scheduled | --block--> failed(reason) | personal kinds on cap/pause: failed+notify (§6.7)
dialing --no_answer|busy|failed--> scheduled(retry) | failed(MAX_ATTEMPTS)
dialing --unknown (journal unresolved)--> scheduled only if "unknown" in only_if, else failed(UNKNOWN_OUTCOME)
in_progress --voicemail|no_response in only_if--> scheduled | done
non-terminal --cancel--> cancelled   (sets cancelled_at; live attempt handled by §5.4)
series: stays scheduled; materialises occurrence children
series --series_complete--> done   (RRULE has no further occurrence, or expires_at passed, AND every occurrence child is terminal)
```
A series brief never dials, so `series_complete` is its only way to `done`. The materialiser checks it after each materialisation pass and whenever an occurrence child reaches a terminal status. Cancelling the series still goes to `cancelled`.

### 4.2 Effective purpose (computed by the gate each attempt)
- **`personal_self`**: the target is a currently verified phone of the brief's `user_id` (not in cooling-off). This covers `wakeup`, `reminder`, `call-me`, briefings, and **self-demo** briefs of any kind (business presets aimed at your own phone; `self_demo=true`).
- **`service`**: `followup`, `scheduled_intent` (except `survey`), aimed at third parties.
- **`promotional`**: `recall`, `campaign`, `survey`.
- **`verification`**: only produced by the OTP path.
- `disclose_ai=false` is honoured only while the effective purpose is `personal_self`. If verification is revoked, the next attempt is re-classified and disclosure becomes mandatory (finding 14).

### 4.3 Idempotency
Scoped to `(workspace_id, key)`. Same key and same hash → 200. Same key, different hash → 409.

System keys: `recall:{lead}:{rule}:{step}`, `snooze:{brief}:{n}`, `occ:{series}:{iso}`, `retry:{call}`.

### 4.4 Brief → attempt → worker
1. **Claim** (§5.2). The dialer enters `with_scope(brief.workspace_id)`.
2. **Compile.** `compile_call_plan(brief, agent, contact, profile, caller_id) -> CallPlan` is a pure function.
   - Clamps duration: min(brief, agent, `MAX_CALL_SECONDS`, trust-level limit).
   - Composes the disclosure `first_message`. Its flag `first_message_interruptible=False` is honoured by the engine.
   - Adds tools by kind/preset and adds the user's connector tools.
   - Builds the `extra_context` block.
   - Builds `metadata = {workspace_id, user_id, brief_id, attempt_id, kind, preset, purpose, principal, timezone, guards, transfer_policy}`.
3. **Dispatch.** The control plane stores the plan in `calls.call_metadata.plan` and mints a `call_token` (32 random bytes; hash in `calls.call_token_hash`).
   - The row is committed before dispatch, because the worker reads it from another connection.
   - LiveKit job metadata is `{call_id, call_token}` only. The version is in the plan (`v`).
   - The worker fetches `GET /internal/v1/calls/{id}/plan` (service token + call token) while the phone rings.
   - Calls without a brief (legacy `launch()`, web, inbound) get a plan from `services/plans.py`, with `direction` set. `POST /internal/v1/numbers/inbound/resolve` returns `{call_id, call_token, plan}` to save a round trip.
   - A worker that cannot get a plan, or gets one setting a field it does not support, reports the call failed and deletes the room so nobody is left in silence.
   - The worker parses it with `CallPlan.from_wire()`, which ignores unknown fields. Constructing a `CallPlan` is strict. Only guards that differ from their default are serialised, and a worker rejects a guard it does not know. A new guard's default must therefore mean "not requested", and a default must never change.
4. **Worker** builds `VoiceSession(..., extra_context=plan.extra_context)` and installs guards. `plan.first_message` replaces the agent's own, and `plan.max_duration_s` caps its `max_call_duration_s`. When the engine ends the call, the worker spools its report, then deletes the room once the closing line has played, except after a transfer. Plans that set `mode`, `tools` or `transfer_targets`, or guards it cannot enforce (`confirm_actions=False`, an unreadable price), are still refused.

**Brief block template** (unchanged content; placed before the `# Non-negotiable` section):
```
# This call (authoritative)
You are calling {target_name} on behalf of {business_or_user}. Kind: {kind}/{preset}.
Objective: {objective}
Known facts (only these; never invent): - {k}: {v} … {context.text}
Hard limits: price line; only commit to {authority}; never say {must_not_say}; else "I will confirm and call back".
Escalate (escalate_to_human) when: {escalate_when}
Success means: {description}. Capture: {name (type) — description}
"Stop calling" -> ask the opt-out confirmation question, then call opt_out.
```

### 4.5 Success evaluation
The `call.analyze` job (key `analyze:{call_id}:{analysis_rev}`) makes **one metered LLM call** (Groq `openai/gpt-oss-20b`).

Deterministic rules override the model:

| Condition | Result |
|---|---|
| Required capture fields missing or of the wrong type | `success=false` |
| Captured price beyond the brief's limit | `PRICE_LIMIT` violation; owner notified |
| Confirmed opt-out | Stop condition |
| Wake-up with no caller speech | Not success |

It writes the result. `on_complete` jobs are keyed `oc:{brief}:{i}`, so they run once per brief even if analysis is re-run.

---

## 5. Scheduler / job engine (F2)

### 5.1 Process
- Compose service `scheduler` (`python -m control_plane.scheduler`). Loops: dialer (1 s, and at once on `NOTIFY brief_due`), jobs, notifications, event dispatcher, webhooks and retention (F5), series and reconciler (30 s). Without it (local development) the control plane runs them: `BACKGROUND_LOOPS`.
- `settle.announce()` is the one place that tells about a brief, and `settle.settle()` the one that finishes it: `brief.completed` is sent once, with the result of its last call.
- Runs in `system_scope`. Each item is handled in `with_scope(row.workspace_id)`.
- Dead-man ping to `HEALTHCHECK_PING_URL` every minute, while no loop is stuck.
- Replaces the campaign start loop and `due_scheduled_calls`.

### 5.2 Claim and journalled dial (exactly once; findings 3, 6, 7, 11)
```sql
-- TX1 (claim) — fair across workspaces
WITH due AS (
  SELECT id, workspace_id, row_number() OVER (PARTITION BY workspace_id
           ORDER BY (requested_purpose='personal_self') DESC, priority, next_attempt_at) AS rn
  FROM call_briefs WHERE status='scheduled' AND paused_at IS NULL AND NOT is_series AND cancelled_at IS NULL
    AND next_attempt_at <= :now)
SELECT b.* FROM call_briefs b JOIN due d ON d.id=b.id WHERE d.rn <= :per_ws   -- per_ws=3
ORDER BY (b.requested_purpose='personal_self') DESC, b.priority, b.next_attempt_at LIMIT 20;
```

This only proposes. Each brief is then decided in its own transaction, inside `with_scope(ws)`: the dialer takes the advisory locks below (`db/locks.py`, before any row lock), locks the rows, looks again, and counts live calls against `MAX_CONCURRENT_CALLS`, of which `PERSONAL_RESERVE_PCT` is kept for `personal_self`. With no line free the brief stays due.

- **Turns.** `personal_self` first. Then the workspace with the fewest calls that are live or began in the last 10 minutes goes next, so one with 60 calls waiting does not go before another's only one. `priority` orders the calls within a workspace.
- **The reserve holds only if everybody asks.** `metering/lines.py` `take_line()` is the check for calls that are not dialled. It takes the global lock; `costguard` calls it for browser and inbound calls, and refuses when only reserved lines are left. New ways in must go through it too, before they lock a row; `personal=True` only for a caller who has proved to be the user.
1. `can_dial()` takes advisory locks in a fixed order: `global` → `ws:{id}` → `phone:{e164}`. It counts caps under those locks. A per-call metered spend reservation is written to the ledger (`source_kind='call'`, estimated amount).
2. Outcomes:
   - **defer** → `next_attempt_at = retry_at`; a daily limit fails a single brief without a window instead (§6.7). A brief without `expires_at` that limits have put off for 8 days fails with the gate's reason.
   - **block** → `failed`.
   - **allow** → insert `brief_attempts(state='claimed', permit_nonce, lease 90 s)`, insert the `calls` row (`dialing`), set brief `status='dialing'`. COMMIT.
3. `fire_now(brief_id)` (call-now, call-me, run-now) runs the **same** function, so it takes the same locks. It skips the brief's schedule and window, never the gate, and answers `dialing`, `deferred`, `failed`, `full` or `skipped`.

**Attempt kinds.** `brief_attempts.kind` is `brief` (with `brief_id`) or `verification` (`brief_id` NULL, §11.1), enforced by a CHECK. Both use the same journal. For `verification`, step 1 has no brief to join and `still_wanted()` is always true; recovery marks the attempt `abandoned` or `unknown` and never retries.

**Journalled dial.** `telephony.place_call(permit, plan, journal, *, clock=system_clock)` has the frozen signature (W0-1). `clock` must be the clock the permit was issued on:

| # | Step | Journal action (each in its own short transaction) |
|---|---|---|
| 1 | Consume the permit | `UPDATE brief_attempts SET permit_used_at=now, state='dispatching' WHERE id=:a AND permit_used_at IS NULL AND permit_nonce=:n AND state='claimed' AND lease_owner=:me` and, joined, the brief is `dialing` with `cancelled_at IS NULL`. Zero rows → abort (replay, cancel or lost lease). |
| 2 | `create_dispatch` | Persist `dispatch_id`; state `dispatched`. |
| 3 | `journal.still_wanted()` | If the brief was cancelled meanwhile → delete the room, state `abandoned`, stop. |
| 4 | Before SIP | Persist `sip_requested_at`; state `sip_requested`. **From here the attempt is "possibly dialed"** and is never re-dialed. |
| 5 | `create_sip_participant(wait_until_answered=True, ringing_timeout=30s)` | Called **once, never retried.** Persist `sip_call_id` and the outcome (`answered`, or busy/no_answer/failed with the code). On non-answer, delete the room. |

The dial uses a LiveKit client with `failover=False`: by default the SDK repeats a request up to three times on LiveKit Cloud, and a repeated step 5 rings twice. A 5xx or a lost connection without a SIP code in step 5 leaves the attempt `sip_requested` and the room in place: the phone may have been answered.

**Single calls.** `POST /calls` and campaign starts (`launch()`) write the call, with its plan, and a brief with `created_by='api:launch'` that is due now or at `scheduled_at`. It gets one attempt and is never rescheduled: campaigns still retry by launching again. One that waited for over an hour (6 h with `scheduled_at`) fails as `expired`. `ended_reason` `unknown_outcome` and `blocked` are never retried.

The worker independently reports `call_started` (answered) or `not_answered{reason, sip.callStatus}`. It exits if `sip.callStatus` is not `active` within 45 s. Whichever outcome report arrives first wins; the other is a no-op.

### 5.3 Crash recovery (reconciler)

| State at crash | Recovery |
|---|---|
| `claimed` (lease expired) | Permit unused → `abandoned`. Brief back to `scheduled`. No room exists. An abandoned attempt does not count towards the retries; five of them fail the brief. |
| `dispatching` / `dispatched` | No SIP was requested. Delete the room (idempotent; this kills the waiting worker job) → `abandoned` → reschedule. |
| `sip_requested` / later, no outcome | Wait for the worker report (`call_started` / `not_answered` / `call_ended` / heartbeat). With nothing after 10 min → state `unknown`: it **counts as an attempt** and the brief follows `only_if` (`unknown` is included by default only for `wakeup` and `reminder`, where a second ring to yourself beats a missed alarm). |
| Worker died mid-call | Heartbeat older than 90 s and LiveKit reports the room gone → finalise `final_source='reconciled'`, `worker_lost`. |
| Scheduler down | Past-due briefs run within the grace period (15 min for personal kinds, 6 h otherwise). Beyond that → `failed(MISSED)` + notify. For a personal kind all retries share those 15 min, counted from the first planned time, and none is made when hours or the window would move it. |

Rule: **a missing room never proves "not dialed".** Only the journal state decides.

### 5.4 Cancel
`POST /briefs/{id}/cancel` sets `cancelled_at` and `status`:
- attempt `claimed` → `abandoned` (step 1 will then fail);
- `dispatching` / `dispatched` → the dialer's `still_wanted()` check deletes the room;
- `sip_requested` / answered → `telephony.hangup(room)`.
The dialer's background task also checks `cancelled_at` while the phone is ringing and deletes the room.
If a room cannot be deleted, cancelling again tries again, and so does the reconciler every 30 s, until the call has ended.

### 5.5 Retry, recurrence, firing precision
- Retries happen on real outcomes only. Backoff pushes into allowed hours.
- `declined` is never redialled. The worker cannot tell it from busy, so the brief waits for the SIP code.
- Recurrence uses one RRULE (hourly or slower) in the brief's tz (`core/briefs/schedule.py`). A time the clocks skip rings when they have jumped; one that comes twice rings once. Occurrences are made 10 minutes ahead; after an outage only the latest missed one is made. One that was past when the series was last edited or resumed is never made: whoever changes a series must go through `briefs/service.py`, which applies the change to the calls made already (next point). At most 24 a day, `INTERVAL` 1–999; `next_occurrence()` is the validator for every API.
- **Changing a series whose next call is made already** (`briefs/occurrences.py`). The calls that a daily 12:00 series still makes that day; "new" is the new number or, for an edit of the wording, the new words. Busy lines are retried after 10 minutes. `tests/test_occurrences.py` runs this table.

| state of today's call | wording | number | time, later (13:00) | time, already passed (11:00) | number and 13:00 | pause | cancel |
|---|---|---|---|---|---|---|---|
| waiting | 12:00 new | 12:00 new | 13:00 old | 12:00 old | 13:00 new | none | none |
| moved by hand, before 12:00 | 12:20 new | 12:20 new | 12:20 old | 12:20 old | 12:20 new | none | none |
| moved by hand, after 12:00 | 12:20 new | 12:20 new | 12:20 old | 12:20 old | 12:20 new | none | none |
| claimed before SIP | 12:00 old | 12:00 new | 13:00 old | 12:00 old | 13:00 new | none | none |
| ringing | 12:00 old, 12:10 new | 12:00 old, 12:10 new | 12:00 old, 12:10 old | 12:00 old, 12:10 old | 12:00 old, 12:10 new | 12:00 old | 12:00 old |
| waiting for retry | 12:00 old, 12:10 new | 12:00 old, 12:10 new | 12:00 old, 12:10 old | 12:00 old, 12:10 old | 12:00 old, 12:10 new | 12:00 old | 12:00 old |
| finished | 12:00 old | 12:00 old | 12:00 old | 12:00 old | 12:00 old | 12:00 old | 12:00 old |

  - A claimed call that must not go on is stopped before SIP and waits again. One whose SIP request is out finishes as it is; its retry takes over the new contents.
  - A call moved by hand keeps that time through every edit, and a number set for one call alone stays until the number of the series changes.
  - A day that had its call (it rang, or somebody cancelled it) gets no second one at a new time. A pause drops the call with any time set by hand; resuming makes the next one that is still to come.
  - Cancelling also hangs up a phone that rings (§5.4).
  - If the new rule has no call on that day, today's is cancelled (`SERIES_CHANGED`) and the owner is notified, as when a series stops because its rule cannot be read.
- Firing: **±30 s subject to capacity.** `personal_self` attempts sort first and have reserved concurrency (§6.7). Acceptance test: 50 wake-ups due at 07:00 plus 200 queued business briefs; every wake-up fires within 30 s given enough lines.
- **How many lines:** wake-ups that ring together need that many lines at once. The reserve guarantees `MAX_CONCURRENT_CALLS × PERSONAL_RESERVE_PCT / 100`. So 50 wake-ups at 07:00 need `MAX_CONCURRENT_CALLS=100` at 50 %, or 50 lines that happen to be idle. The default of 25 guarantees 13; the rest wait for a line in turn, and fail as `MISSED` after 15 minutes. The carrier must allow as many channels.
- **No free channel at the carrier** (SIP 503 or 429 within 5 s, so nothing rang): `wakeup` and `reminder` try again after about 15 s, 30 s, 60 s, then every 2 minutes (each ±40 %, so that they do not all come back together) for up to 15 minutes, then fail as `LINES_BUSY`. The 5 s run until the SIP response arrives, whatever the worker reports; any sign of ringing rules it out. The attempt gets `refused_at`; it counts neither as an attempt nor in `usage_ledger`, and no frequency cap may count it. A later 503 may have rung, so it is not repeated.

### 5.6 Jobs
`FOR UPDATE SKIP LOCKED`, 60 s leases with a 20 s heartbeat, idempotency keys. `dead` jobs emit `system.job_dead`. The lowest `priority` runs first (10 for security alerts, 100 by default); among equals the workspaces take turns, fewest running first, and one workspace never fills every slot of a runner. Work of minutes (ingest, simulated calls) has a runner of its own with one slot. Finished jobs are deleted after `JOB_RETENTION_DAYS`.

### 5.7 Finalise (one-way upgrade; finding 16)
`finalise(call_id, payload, source)` with `source ∈ {reported, reconciled}`:

| Current `final_source` | Incoming | Action |
|---|---|---|
| `none` | any | Write the record. |
| `reconciled` | `reported` | **Upgrade:** fill transcript and metrics, increment `analysis_rev`, re-enqueue analysis. |
| `reported` | `reported` | No-op. |
| `reported`, not answered | `reconciled` with a SIP code | Only the status and code are corrected (busy, declined or no answer). |
| any | `reconciled` | Never overwrites `reported`. |

Usage is upserted per `call_id` with **absolute** values. `on_complete` runs once per brief.

### 5.8 Clock
`Clock` protocol with `SystemClock` and `FakeClock`. SQL `now()` is banned in scheduling queries.

---

## 6. Compliance gate (F3) and cost guard

### 6.1 Contract
```python
@dataclass(frozen=True)
class DialRequest: call_id; attempt_id; phone; caller_id_number_id; requested_purpose; self_demo
    workspace_id; user_id; agent_id; brief_id; contact_id; actor; is_admin_actor; recipient_tz; disclose_ai; window; now
    kind=None; preset=None; max_duration_s=None
@dataclass(frozen=True)
class Decision: verdict; reasons; effective_purpose; exempt; retry_at; audit_id; permit: DialPermit|None
    destination_e164: str|None      # allow on a transfer only
    max_duration_s; caller_id_number_id; caller_id_e164; outbound_trunk_id   # allow on a dial: the plan must use them
async def can_dial(session, req) -> Decision          # takes global/ws/phone advisory locks
async def can_transfer(session, call, destination, *, now) -> Decision   # §6.6
async def costguard.admit(session, *, call_id, direction, seconds, now, caller=None) -> Admission   # browser and inbound calls
async def preview_dial(session, req) -> Decision      # POST /compliance/check: no permit, audit row or booking
```
The attempt row must exist before `can_dial` and be committed with its decision: a second decision counts it as a line
in use. Locks (`db/locks.py`) are always taken global → workspace → phone, before any row. On `allow` the call is booked in the ledger at its full
length (§6.7). **Fail closed:** whatever goes wrong in a check is `GATE_ERROR`, and the audit row is still written.

`DialPermit(attempt_id, call_id, phone, caller_id, nonce, exp, sig)`, for one number to call and one to call from:
- `sig` is an HMAC with `HKDF(MASTER_KEY, "dial-permit")`.
- Signature and expiry (≤ 120 s) are checked by `place_call`.
- **Single use** is enforced by the journal's atomic consume (§5.2 step 1).

### 6.2 Checks
In order, except that 6 comes before 5; each is written to `compliance_audit.checks`. Checks 1 to 6 stop at the first refusal; the others all run, and a block outranks a defer. Rows marked (P) read platform-wide data via `platform_read()`.

| # | Check | Fail | Code |
|---|---|---|---|
| 1 | Kill switch / spike breaker (P) | personal kinds: fail+notify; others: defer | `DIALING_PAUSED` |
| 2 | Workspace suspended | block | `WORKSPACE_SUSPENDED` |
| 3 | Valid E.164 and `+91` prefix | block | `INVALID_NUMBER`, `COUNTRY_NOT_ALLOWED` |
| 4 | Effective purpose (§4.2). Self = verified phone of the same user, not in cooling-off | — | — |
| 5 | **Caller ID:** shared DID allowed only if purpose ∈ {`personal_self`, `verification`} or `is_admin_actor`. Otherwise the workspace needs a DID with `registered_at` and `outbound_trunk_id`. | block | `CALLER_ID_NOT_REGISTERED` |
| 6 | Trust: non-self purposes need `approved` | block | `NOT_APPROVED` |
| 7 | Global pools (P): the pool for this purpose is not exhausted | personal: fail+notify; others: defer | `GLOBAL_POOL_EXHAUSTED` |
| 8 | Workspace caps from the ledger (calls/minutes/USD, per purpose class) | as row 7 | `USER_CAP_*` |
| 9 | Concurrency: global with a reserve for `personal_self`; workspace limit 2 (self + 1 other) | defer +30 s | `CONCURRENCY` |
| 10 | DNC: `platform_dnc` (P) + workspace `dnc_entries` + `contacts.do_not_call`. Self is exempt only for its own workspace's entries; platform DNC still applies | block | `ON_DNC` |
| 11 | DND: `dnd_registry` (P). Applies to `promotional`. For `service`, applies when there is no consent record or prior inbound call from that number | block | `DND_REGISTERED` |
| 12 | Hours in the recipient's tz (09:00–21:00, wrap-around supported). For `+91` that is India, always; a zone typed into a contact and the brief's window only narrow it. Self is exempt. Verification is **not** exempt | defer | `OUTSIDE_HOURS` |
| 13 | Per-phone frequency (P, across all workspaces), 24 h / 7 d / in-flight. **Self is exempt; it has its own cap: 30 calls per verified phone per day.** Approved transfers count as calls. A dial the carrier refused at once for lack of a channel (429, 503 within 5 s by our clock, and no ringing seen; `brief_attempts.refused_at`) rang nobody and does not count, but one number gets at most 20 of those in 24 h. Verification: 2 per target per day and 3 per week platform-wide; 3 per day and 5 per week per account | defer | `FREQ_CAP_*`, `SELF_CAP`, `VERIFY_CAP` |
| 14 | Distinct third-party targets per workspace per day ≤ 30 | defer | `USER_CAP_TARGETS` |
| 15 | Agent ready | block | `AGENT_NOT_READY` |
| 16 | Disclosure required unless self | block | `DISCLOSURE_REQUIRED` |
| — | `promotional` (recall, campaign, survey) needs `COMPLIANCE_ALLOW_PROMOTIONAL=true` and an imported DND register | block | `PROMOTIONAL_NOT_ALLOWED` |
| — | A check failed, or a limit, flag or row is missing or wrong | personal: block; others: defer +5 min | `GATE_ERROR` |

### 6.3 Opt-out (finding 21)
1. **Lexicon hit** (`turn_hooks`) → flag only. The engine injects a system note: ask the confirmation question.
2. The agent asks in the language of the call (`optout.QUESTIONS`), e.g. "Kya aap chahte hain ki is number par Voxa se dobara call na aaye?" / "Should we stop all calls to this number?"
3. `opt_out` takes no arguments: whether they confirmed is read from the transcript (`core/nlp/optout.py`) by the worker, and again by the control plane. Only a caller turn right **after** that question that is affirmative counts. The stored transcript is judged once more when the call ends, in case the tool was never called. Then:
   - write `platform_dnc(opt_out_confirmed)`;
   - cancel this number's non-terminal briefs in every workspace (system scope, audited);
   - write `consent_records(marketing, withdrawn)`;
   - speak the confirmation line.
4. **Less than never:** a request that names a time or another number ("don't call me before 5", "abhi call mat karo") also opens the question, but a "no" or a better time in reply leaves nothing behind, and repeating it never stops the whole platform. One that names the better time itself ("call after 6") is no request.
5. **Unconfirmed** (the caller hangs up, or the request is ambiguous, e.g. "abhi call mat karo, busy hoon") → workspace `dnc_entries(opt_out_unconfirmed)` only, plus the event `opt_out.unconfirmed`. A later "no" does not take the request back. The user can undo it only with fresh consent (`POST /compliance/dnc/{id}/consent`), which is kept as evidence.
6. **Re-consent:** the number's owner can call the shared DID's "Voxa info" agent and say they want calls again. A readback-confirmed turn writes `consent_records(marketing, granted)` and sets `platform_dnc.cleared_at`. Caller ID can be forged, so this clears only `opt_out_confirmed` entries, and the workspace they opted out of (`workspace_id_origin`) gets a `dnc_entries` row and stays closed. Blocks by an admin or the register are lifted only by an admin, and a later opt-out does not replace them.

**Known limits (after the beta)**
- Re-consent with a forged caller ID still reopens a number to the other workspaces.
- A ten-digit foreign number without `+` is read as Indian.

### 6.4 Disclosure (finding 14)
- The disclosure first message is spoken with `interruptible=False`. Until it has finished playing, barge-in is suppressed and no caller turn is committed. Caller audio is transcribed live and answered afterwards. It is not buffered: withholding audio makes STT providers close an idle socket.
- The session emits `disclosure.completed` when playback drains (plus the transport queue) with the caller still connected and every sentence synthesised. `consent_records(ai_disclosure|recording, notified)` is written **only** on that event. A call that ends earlier gets `not_delivered`.

### 6.5 Abuse controls specific to the shared DID
Already covered by A4 and checks 5, 6 and 13. Verification calls are scripted (§11.1).

### 6.6 Transfer (finding 5)
**Off by default (`TRANSFERS_ENABLED=false`).** After the SIP REFER the call has left LiveKit, so nothing can end it or say how long it lasted. While off, the model has no transfer tool, its instructions say so and offer a message or a callback, and `can_transfer` refuses. To switch it on for good, replace REFER: bridge a second SIP participant into our room with `max_call_duration`.

Every transfer obeys the kill switch and is booked at 10 minutes, which must fit whole. The allowed destination set:
- **From any workspace:** the user's own verified phones (not in cooling-off), within the `self` budget, and `HELPLINE_NUMBER` (14416), which skips the budgets but is limited to one per call and `HELPLINE_DAILY_TRANSFERS` per workspace and day.
- **Approved workspaces with a registered DID:** the agent's `transfer_number` and other numbers, each of which must pass `can_transfer` (purpose `service`, the full gate including DNC, hours and caps, the workspace's DID as caller ID).
- `escalation_phone_id` must reference a verified phone of the same user (validator).
- Runtime: the worker's `transfer` builtin calls `POST /internal/v1/calls/{id}/transfer {destination}`. The control plane runs `can_transfer(session, call, destination, now=clock.now())` (`now` is for the calling-hours check), writes the audit row and returns `{allowed, audit_id, destination_e164}`. `destination_e164` is `Decision.destination_e164`: the number the label resolved to, present only when allowed. The worker passes it to SIP and never to the LLM.
- `transfer_sip_participant` is executed only when allowed. If the carrier refuses, the worker reports it (`/calls/{id}/transfer-failed`) and it is audited.
- AST test: `transfer_sip_participant` appears only in `worker/transport.py` and is called only from `transfer_with_approval()`.
- The LLM's destination argument is a label (`"owner"`, `"helpline"`, `"front_desk"`) mapped server-side to a number, never a raw number.

### 6.7 Cost guard and metering (findings 12, 15)

**Pools.** The global daily budget is split, with defaults:

| Pool | Daily budget | Env |
|---|---|---|
| self | $0.60 | `POOL_SELF_USD` |
| sandbox | $0.30 | `POOL_SANDBOX_USD` |
| approved | $0, until an admin opens it | `POOL_APPROVED_USD` |
| platform (verification, admin, provider tests) | $0.20 | `POOL_PLATFORM_USD` |

Total $1.10 a day, for a phone balance of about Rs 475. **Lifetime cap:** $4.50 over everything ever booked (`LIFETIME_CAP_USD`); only an admin raises it, after a top-up (`PUT /admin/pools {"lifetime": …}`). `system.budget_warning` at 50 % and 80 %. The global call cap is 40 per day, inbound included. Spike breaker: more than $0.75 in any 60 minutes → `dialing_paused` and an admin alert; it counts before the next booking, so an hour costs at most $0.75 and one call ($0.15) more. The kill switch and the breaker (`metering/brakes.py`) stop phone, browser and inbound calls, transfers, LLM requests and provider tests.

**Per-user caps:**

| Class | Calls/day | Minutes/day | USD/day | Notes |
|---|---|---|---|---|
| Self (`personal_self`) | 20 | 40 | 0.15 | calls without a PIN to one's own business agent (§10) may use half of it, of the pool and of the global calls (`SELF_RESERVE`); the rest stays for reminders and wake-ups |
| Sandbox: other LLM use (web calls, sims, builder, ingest) | — | — | 0.25 | web calls ≤ 10/day; builder drafts ≤ 5/day |
| Approved: third-party | 50 | 120 | 3.00 | |

**Reserve first** (`metering/pools.py`). Whoever spends takes the global lock, checks what is left and books its estimate in the same transaction; the actual cost replaces it. A call is booked at its full length × `CALL_COST_PER_MINUTE_USD`, and gets less time when less is left, but never under a minute. A booking is given back only for a call that certainly did not happen or was not answered; when nobody knows, it stands. A call settles at the worker's own figure or its length × `CALL_COST_PER_MINUTE_USD`, whichever is more: the worker does not know what the carrier charges. An admin changes limits at run time: flag `pools`, and `caps:{workspace_id}` per workspace.

**Metered LLM client** (`metering/llm.py`):
- Every control-plane LLM call goes through `MeteredLLM(scope, purpose_class).generate(...)`: analysis, scoring, builder draft, fact sheet, deferred planner, timeparse fallback, ingest summarisation, sims, LLM personas.
- It checks caps and the pool *before* the call, using a conservative estimate from max tokens. It then upserts the actual cost into `usage_ledger(source_kind='llm', source_id=request_uuid)`.
- **Who is charged:** a tenant `Scope` is charged itself. A `SystemScope` is charged to the `platform` workspace and may use only the `platform` pool; work for a tenant must enter `with_scope(ws)` first.
- Direct use of provider chains outside `metering/` and the worker is banned (import-linter).
- Embeddings are local and counted in units, not USD.

**Daily limits and other calls.** A call that a limit of the day stops (`gate.DAILY_LIMITS`) never moves to midnight, when the limits start again. One with a `schedule.window` waits for the next day's window. One of a list (campaign, intent list, batch, bulk retry: `briefs/lists.py`) goes on in the next day's calling hours, and the first of them tells the owner once a day for the whole list how many wait and from when (`usage.cap_reached` with `count`). Any other fails with the limit as its reason, and its owner gets a notice.
`briefs/why.py` says why a call was or will be stopped, with used, limit and reset time: `why` of `POST /calls`, `GET /calls/{id}`, of every brief route that answers with one brief, and of list entries. Before the first try it asks `preview_dial` for the planned moment.

**Personal kinds.** When `wakeup` / `reminder` hit a cap or pause, the brief is **not** deferred: it fails with an immediate Telegram/email notice ("Your 07:00 wake-up could not be placed: <reason>"). Self calls draw from their own pool, so third-party spending never starves alarms.

**Browser and inbound calls** are admitted by `costguard.admit`: kill switch, workspace, lines, budgets, booking, audit row (`web`, `inbound`). They use the `sandbox` or `approved` pool; on the shared number the platform pays until the PIN (`costguard.verified`, §10). The carrier has no time limit for them, so the reconciler deletes their room 30 s after the booked time, worker or not.

**Known trade-off:** the breaker is one for the platform, so a few accounts can pause everybody. An admin resumes (docs/HUMAN_TODO.md).

**Spoofed inbound.** Unverified inbound minutes (before PIN) are charged to the platform pool, capped at 2 minutes per call and 5 calls per day per caller number.

**Sign-up abuse.** Clerk bot protection; `MAX_NEW_WORKSPACES_PER_DAY=100`, counted over 24 hours under an advisory lock. New users only: 403 `signup_closed`, 429 `signup_limit`. Platform admins and `SIGNUP_ALLOWED_USERS` are exempt. Sandbox spend is tiny by design, so 100 bot accounts cost at most $3 (pool-capped).

**Rate limits.** Postgres fixed window. Client IP per §9.2.

### 6.8 No-bypass tests
- AST scan (`scripts/lint_bans.py`): a SIP dial appears only in `telephony.py`, a SIP transfer only in `telephony.py` / `transport.py`. `place_call` callers are only `control_plane/scheduler/dialer.py` and `control_plane/sim/`. `issue_permit` is called only by the gate. LiveKit's own dial helpers are banned too, and `launch()`, `launch_batch()` and `retry_failed()` get no new callers. Temporary exceptions: today's callers of those three (F2).
- Permits: forged, expired, replayed (second consume returns 0 rows) and phone-mismatch cases are all refused.
- Property test: every dial-capable API produces an audit row.
- Race test: `fire_now` and `dial_loop` run concurrently on two briefs of one workspace at cap−1 → exactly one dial.
- Cancel between TX1 and step 1 → no dial. Cancel between steps 2 and 4 → room deleted, no SIP.
- Sandbox third-party dial → `NOT_APPROVED`. Approved without DID → `CALLER_ID_NOT_REGISTERED`.
- Self-demo bargain to own phone → allowed.
- Cross-user platform DNC and frequency caps go through the real guard (§2.2).
- Transfer to an unverified typed number in sandbox → denied.

---

## 7. Connector framework (F4)

### 7.1 Interface
`Connector` / `ConnectorTool`:
- risk tiers: read, draft, write, external_send, money;
- readbacks are required for `write` and above;
- `ConnectorContext` carries `workspace_id`, `user_id`, `principal`, `call_id` / `run_id`, the account, http and clock;
- `Connector.tools(account=None)` returns the tools of one connected account, or the fixed catalog without one. A tool's name, tier and parameters are per instance, so they may come from the account's settings;
- `exchange_code(ctx, …)` and `refresh(ctx, credentials)` take an `OAuthContext` (http, clock).
- Added by F4a, all with defaults: `ConnectorTool.personal`, `.returns_content`, `.daily_quota`; `Connector.description`, `.connect_schema`, `.hidden_settings`, `.max_accounts`, `.configured()`, `.connect()`, `.on_connected()`, `.on_removed()`; `.third_party_opt_in`, `.shared_limit`; `ConnectorContext.counterpart_phone`, `.action_id` (the confirmation's id, for providers that take a reference); `ToolResult.uncertain`; `Connection`; `ProviderUnauthorized`.

An account row is what enables a connector, also for those that need no credentials. Its status is `connected`, `pending` (Telegram before Start is pressed) or `error`.

Credential homes:
- **App-level credentials** (env): Google OAuth client, Spotify client id (PKCE, so no secret), Telegram bot token, platform RapidAPI and Razorpay **test** keys.
- **Per-user tokens and keys** live in `connector_accounts`.

Adding a connector takes one file and one registry line.

**OAuth (finding 9)**
- `GET /api/v1/connectors/{id}/oauth/start` (user JWT) returns `{authorization_url}`, creates `oauth_states` and sets an HttpOnly SameSite=Lax cookie `voxa_oauth_nonce`. Only its hash is stored.
- The dashboard proxy passes this one cookie, on the two OAuth routes only.
- The browser goes to the provider with `redirect_uri=https://$DOMAIN/connectors/callback`, a **dashboard page behind Clerk**.
- The page POSTs `/api/v1/connectors/oauth/complete {state, code}` with the user's JWT and the cookie. The backend requires `state.user_id == scope.user_id`, `hash(cookie) == cookie_nonce_hash`, an unconsumed state and TTL ≤ 10 min. Any mismatch → 400 and an audit entry.
- No unauthenticated OAuth callback exists.
- **Connect Google** is one sign-in for several services: `GET /connectors/google/oauth/start?service=gcal&service=gmail` asks for exactly the permissions of those named. Each service becomes an account of its own with its own copy of the tokens, so each is removed and reconnected by itself. A permission left unticked leaves only its service out; `/oauth/complete` answers `connected` and `declined`. `ConnectorOut.group` is `google` for the services this works with.
- Removing a Google account here does not revoke the grant at Google, which would end the other services too. When the user revokes it there, each service notices at its next use and reports as below.

**Refresh.** A refresh that has started is finished even if the tool call that needed it times out: the provider may already have replaced the refresh token.

**Refresh failures (finding 20).** `invalid_grant` → account `error`, `connector.error` event, Telegram/email notice, and a "Reconnect" call-to-action in the dashboard. In calls, the tool says "Your Google connection needs reconnecting in the dashboard."

### 7.2 In-call exposure
- `kind="connector"` tools are compiled per workspace into `ToolConfig(name=, connector_tool=, json_schema=)` with the dotted catalog name and `ConnectorTool.parameters` as they are. The model sees an LLM-safe name (`core.config.tool_names.ToolNameMap`); events, the transcript and the dispatcher (`config.connector_target`) use the dotted one.
- The worker installs a dispatcher with `ToolRegistry.set_connector_dispatcher()`; without one the tool fails and never falls back to a builtin.
- The worker calls `POST /internal/v1/tools/execute` with `X-Call-Token` (finding 23).
- The executor requires `call.status ∈ {dialing, in_progress}`, a token-hash match, and enters `with_scope(call.workspace_id)`. It loads only that workspace's accounts.
- The decision, and a spent confirmation, are committed before the provider is contacted: a crash can lose an action, never repeat one.
- **Uncertain outcomes.** A timeout, a read error after sending, a 5xx or an unreadable success on a `write` or above answers `unknown`: the caller is told it may have gone through, and nothing retries it. Only a 4xx or a connection that was never made counts as "not done".
- The worker's bridge remembers what it did. The same action asked for again within 5 minutes of the same call returns the earlier result, unless the caller said "again" since. An action interrupted by the caller runs to its end and is reported.
  - This memory is the worker's. A restarted worker has lost it, and with it the conversation, so the model has no earlier request to repeat; the caller would have to ask again. `auto` actions deliberately have no stored key of call, tool and arguments: the control plane could not tell that request from a wanted second one and would refuse it.
- Connector tools are added after `runnable_config`, so a plan's webhook tools are settled first.

### 7.3 Policy, confirmation, PIN (finding 8)
1. **Principal.** Personal tools require `principal == 'user'` and `principal_user_id == account.user_id`. For inbound user calls, **every tier including read** needs `pin_verified_at` when `require_pin_inbound` is set (default on).
2. **Mode.** `never` → deny. `auto` → run. `confirm` → readback + token; `confirm_action` needs a post-readback affirmative caller turn. Defaults: read and draft `auto`, the rest `confirm`.
   - The most specific `tool_policies` row wins: the tool, then the connector's `*`, then `connector_id='*'`, `tool_name='tier:<tier>'` (created at sign-up). `money` can never be `auto`.
   - `sheets.append_row` is refused in calls with third parties unless the agent's `third_party_tools` names it.
   - The control plane writes the sentence; the engine speaks it word for word. The model sees neither the sentence nor the token.
   - The worker posts the caller's transcribed reply to `/internal/v1/tools/confirm`, where a lexicon (`core/nlp/affirm.py`) judges it. The lexicon is an allow-list: one word it does not know, a digit or a name makes the reply unclear, and unclear means ask again (3 read-backs at most).
   - Each read-back has its own id. A reply counts only if the caller began it after that read-back had played to its end and before the agent said anything else. Later words cannot become a yes, only take one back. Speech over it is discarded and the question asked again, except a "no", which cancels. If the audio failed, nothing was asked.
   - Until it is settled, the question is the only thing said: the engine drops what a model says, and passes a plain yes or no on without asking a model (`VoiceSession.question_gate`). A yes heard just before the line closed is carried out before the call is reported; without one, the owner gets a notice for a reminder.
   - The worker sends the caller's last 30 lines (`heard`); a reminder looks at 8 of them, an overnight list at all. The minutes of `snooze` are checked in the same way. A time in a tool call counts only if it is in them, and their reading wins (`core/nlp/heard.py`). The settled arguments come back with the token and are what runs.
   - The question holds no "yes" or "no": on a phone line the engine drops words it has just spoken as its own echo.
   - A token is for one call, tool and set of arguments, once, within 3 minutes of the end of its read-back (15 in all).
   - Once a tool that returns other people's text has answered in a call, or if the agent has webhook tools of its own (the worker runs those, so their answers are not seen here), `auto` becomes `confirm` for `write` and above, so injected text cannot act.
3. **PIN is DTMF only.**
   - The engine enters `pin_capture` (`session.set_pin_capture(True)`): the STT provider receives silence instead of caller audio, and late STT text is dropped from transcript, LLM and monitor.
   - The worker collects `sip_dtmf_received` digits until `#` or 8 digits, then posts them to `/internal/v1/calls/{id}/pin`. The control plane verifies with argon2id.
   - The digits never appear in tool arguments, transcripts, events, webhooks or analysis.
   - Time limits. The worker's keypad collector owns the one that matters: 30 s without a key, then it says so and ends capture. The engine sends no silence prompts during capture and ends it itself 45 s after the last key (`PIN_CAPTURE_LIMIT_S`, event `pin_capture.expired`), only so that a collector that fails cannot leave the caller unheard. The transport reports every key to `session.note_keypress()`, without the digit; outside capture it resets the idle clock.
   - A spoken PIN is rejected: "Please use the keypad."
4. **Lockout per (user, caller number).** Backoff 1 min → 15 min → 1 h → 24 h after 3/5/7/9 failures. No more than 20 failures per user in 24 h. Failures are forgotten after 24 h, or by a reset in the dashboard. Every new lock emits `pin.locked`, so the owner hears of it. A caller ID can be forged, so calls we placed and browser calls are counted apart from inbound ones: a spoofer can use up the inbound tries only, never lock the owner out of those. Outbound "call me now" from the logged-in dashboard is trusted and skips the PIN. With 6+ digits and 20 tries per day, brute force is infeasible.
5. **Pre-PIN.** The neutral greeting is "Namaste, yeh Voxa assistant hai. Apna PIN keypad par daaliye, phir hash dabaiye.", or the same in English for an assistant that speaks English. There is no name and no personal facts. The briefing hydrator does not run. After success, the control plane returns the personal context, which the engine adds with `add_system_note()`, and on the shared number the plan of the user's own agent (§10).
6. **Money** always needs confirmation, plus PIN if one is set.
7. Every decision is written to `tool_audit`. Tool results are treated as untrusted data.

### 7.4 Catalog
Per-user accounts unless noted.

| # | Adapter | Auth | Tools (tier) | Setup |
|---|---|---|---|---|
| W1-1 | `razorpay_links` | Platform **test** keys by default (10 links/day per user, and 30 in all for the platform, which is Razorpay's limit on test links; webhook dedupe via `webhook_receipts`, by event and by link; links are called test links); user's own keys optional | `payment_link.create` (external_send) | Platform Razorpay test account |
| W1-2 | `telegram` | Platform bot; per-user chat via start code | `telegram.send_message` (external_send; own linked chat, no recipient argument) | BotFather |
| W1-3 | `weather` | none (Open-Meteo; flag `CONNECTOR_WEATHER=true`, non-commercial terms) | `weather.forecast` (read) | none |
| W1-4 | `flight` | Platform RapidAPI (AeroDataBox); per-user 20/day | `flight.status` (read) | RapidAPI |
| W1-5 | `webhook` | Per-endpoint secret | tier per config; HMAC; pinned-IP SSRF guard | none |
| W1-6 | `sheets` | Google OAuth `drive.file` | `sheets.append_row` (write), `sheets.read_range` (read); one spreadsheet, made on connecting | Shared Google app |
| W1-7 | `spotify` | OAuth; flag `CONNECTOR_SPOTIFY=false` | play/queue/pause (write) | Spotify app + extended quota |
| W2-8..11 | `gcal`, `gmail` (`email.send`; `email.draft` and `email.summaries` behind `GMAIL_READ=false`, as both need restricted scopes), `gcontacts` (`contact.resolve`, ≤3 candidates), `gtasks` (not built) | One Google OAuth app, **published "In production"** (unverified warning accepted), sensitive scopes only | per §11 | Google app |
| W2-12 | `rail` | Platform RapidAPI | read, graceful failure | RapidAPI |
| W2-13 | `notion` | User token | read/write | none |
| W2-14 | `slack` | User token | external_send | none |
| W2-15 | `swiggy` | Account linking | read / money | Flag `CONNECTOR_SWIGGY=false` |
| int | `voxa_personal` | Principal + PIN | `note.add\|search`, `task.add\|list\|complete`, `reminder.create\|cancel`, `wakeup.create` (P3), `overnight.add` (P4) | — |
| int | `voxa_business` | — | `knowledge.search`, `callback.request` (B1) | — |

**Google tools**
- **`calendar.create_event`**: the event's id is a hash of title, start and end, and Google refuses a second event with the same id. So a retry after a lost answer, or the same request in a later call, adds nothing. An event deleted or moved in Google can be added again. The owner only; callers get `appointment.*` (§11.2, B7).
- **`calendar.free_busy`** reads events instead of asking `freebusy.query`, which would need a wider permission, and answers with times only, never titles. Times carry their UTC offset; answers are on the clock of the question.
- **`contact.resolve`** gives one match, asks about two or three, and asks for a surname above that.
- **`email.send`** takes one address and at most 1,200 characters, because the caller hears all of it. Gmail has no way to refuse a repeat: one confirmation sends once, and a lost answer is reported as "may have gone through".
- `ConnectorTool.problem(args, now)` refuses arguments that fit the schema but make no sense, before anything is read back.

---

## 8. Events and webhooks (F5)

**Event model.**
- `emit()` writes the event in the caller's transaction, stamps the workspace and fires NOTIFY. It takes out PINs, keys and tokens, by field name and by shape.
- `brief.completed` waits for the call's analysis, so it carries the result. Whoever makes a brief terminal calls `briefs.completion.closed()` in the same transaction.
- Event types: `call.*`, `brief.*`, `lead.*`, `compliance.blocked`, `opt_out.recorded`, `opt_out.unconfirmed`, `payment.received`, `task.created`, `deferred.report_ready`, `connector.error`, `pin.locked`, `webhook.disabled`, `notification.created`, `usage.cap_reached`, `system.*` (admin only; `GET /admin/events`).

**Dispatcher.**
- Polls with SKIP LOCKED.
- Internal handler jobs are keyed `{job}:{event_uid}`. An event is marked dispatched in the transaction that writes its deliveries and jobs, so a crash repeats all of it or none. Workspaces take turns. An event that cannot be dispatched is tried 6 times (5 s to 2 h apart), then it is dead and admins get `system.event_dead`. `GET /admin/events/dead` lists them; `POST /admin/events/{id}/replay` or `python -m scripts.replay_events` tries again, safe to run twice.
- Deliveries go only to subscriptions in the same workspace.

**Delivery.**
- Request: HMAC header `X-Voxa-Signature: v1=…` over `"{t}.{body}"`.
- Also `X-Voxa-Event-Id` (the same on every repeat, and `id` in the body), `X-Voxa-Attempt`, `X-Voxa-Event`, `X-Voxa-Delivery`, `X-Voxa-Timestamp` (signed).
- **At least once.** The attempt is counted before the request. After a crash the next one has the same event id and a higher attempt, so a receiver can drop repeats.
- A workspace gets at most 3 of the 16 sending slots, running requests of every sender process included. Free slots go to the workspace with the fewest running, then to the one whose last turn is longest ago.
- An answer after more than 5 s is slow: the workspace gets one request at a time until one is quick, and 20 in a row switch the endpoint off.
- A timeout, failed connection or slow answer counts against an endpoint only if another workspace's endpoint answered in the last minute, so an outage on our side switches nothing off.
- Retries: 1 m, 5 m, 30 m, 2 h, 12 h, then dead. Auto-disable after 20 consecutive failures. Max 10 subscriptions per workspace.
- **SSRF guard** (finding 23):
  - HTTPS only;
  - resolve once and reject private/loopback/link-local/metadata/CGNAT ranges;
  - **connect to the pinned resolved IP** (custom httpx transport, original Host/SNI preserved);
  - no redirects;
  - 10 s timeout, 1 MB response cap.

- `POST /webhooks/{id}/test`: 20 per hour and workspace.

**Retention.** Events and their deliveries are deleted after `EVENT_RETENTION_DAYS` (90), receipts after `WEBHOOK_RECEIPT_RETENTION_DAYS` (180), finished jobs after `JOB_RETENTION_DAYS` (30); 0 keeps them. What is still to be dispatched or delivered stays.

**Inbound hooks.**
- `/hooks/razorpay/{hook_id}`: signature checked, dedupe on `webhook_receipts(provider, event_id)`. `hook_id` is `platform`, or the account id for a user's own keys, which can only speak for that user's workspace.
- `/hooks/telegram`: secret header checked, dedupe on `update_id`. `/start <code>` links a private chat, `/stop` unlinks it.

**Notifications.** Per user: Telegram, email (platform SMTP), dashboard push via the workspace monitor stream. Controlled by `notify_prefs` (`telegram`, `email`, `dashboard`, `muted` event types), except `pin.locked`, which is always sent, and first. At most 20 messages per hour, workspace and channel (30 for admins); one more says that the rest is held back. One job per channel; a repeated Telegram message says that it is one, a repeated email has the same `Message-ID`. Stream message: `{"type": "workspace_event", "event": …, "notice": {title, body}?}`; `GET /events?after={last id}` catches up. Ids are not in commit order, so it may repeat events (tell them by `event_uid`) but never skips one.

---

## 9. Public access, auth, dashboard (F1, F6)

### 9.1 Topology
```
Internet ─443─> caddy ─┬─ /api/v1/*  ─> control-plane:8000      (Scope enforced)
                       ├─ /health    ─> control-plane
                       ├─ /internal/* -> 404
                       └─ /*         ─> dashboard:3000
internal network only: control-plane, scheduler, embedder:8100, worker, postgres
```
Caddy (`deploy/caddy/Caddyfile`) sets HSTS, nosniff and `X-Frame-Options: DENY`, and **overwrites** `X-Forwarded-For` with the real client IP. It also drops the headers that only our own services may send: `X-Client-IP`, `X-Proxy-Auth`, `X-Service-Token`, `X-Call-Token`. It serves IPv4 only: Docker's userland proxy hides the client address of IPv6 connections.

Three networks: `edge` (caddy, dashboard, control-plane), `backend` (control-plane, worker, embedder) and `db` (postgres, control-plane, migrate; no internet). Caddy has a fixed address on `edge`, outside the range Docker assigns from; that address is `TRUSTED_PROXIES`. LiveKit inbound trunk `allowed_addresses` are limited to Vobiz IPs.

### 9.2 Auth and client IP
- Clerk: Google is the only provider; sign-up is open; bot protection is on; `azp` is checked.
- `proxy.ts` public routes: `/` (redirects visitors to `/start`), `/start` (landing), `/start/signup`, `/sign-in`, `/sign-up`, `/legal`, `/api/public`. Other pages use `auth.protect()`; other `/api` routes answer 401.
- Local development needs no Clerk account: `AUTH_PROVIDER=none` with `ENVIRONMENT=development` serves every request as the operator, and `next dev` without Clerk keys sends no JWT.
- The OAuth callback is a protected page (§7.1).
- **Client IP for rate limits:**
  - Direct `/api/v1` requests: the control plane trusts `X-Forwarded-For` only from the Caddy container address (`TRUSTED_PROXIES`, addresses or CIDR ranges), and takes the last entry.
  - Requests via the Next proxy: the proxy forwards `X-Client-IP` (taken from Caddy's header) plus `X-Proxy-Auth: PROXY_SECRET`. The control plane trusts `X-Client-IP` only with a valid `X-Proxy-Auth`. The secret is the proof; the sender's address is not checked as well.
  - Handlers take it as `ClientIP` (`api/deps.py`).
- Public backend allowlist:
  - `/health`
  - `/api/v1/hooks/{razorpay/{hook_id}, telegram}`
  - `GET /api/v1/public/meta/languages`
  - WS `/api/v1/monitor/stream` (ticket)

### 9.3 Interviewer experience (decision 4)
Sign in with Google → a fresh sandbox workspace. The `bootstrap:{ws}` job seeds:
- the personal assistant;
- a starter "school admissions" business agent;
- a sample brochure (B1);
- presets.

In sandbox an interviewer can:
- verify their phone (scripted voice OTP);
- call the shared DID to reach *their* assistant (with PIN);
- use call-me, reminders and wake-ups;
- run the **business self-demo**: scheduled-intent, follow-up, recall and bargain briefs aimed at their own verified phone, playing the vendor or the lead;
- web-call business agents;
- run quality checks.

Lead scoring works on self-demo calls (`leads.is_demo=true`).

Third-party calling needs `approved` plus an admin-registered DID, so it is not part of the interviewer flow.

The landing page states **"+91 numbers only in this beta"** (finding 19).

### 9.4 Dashboard
- Next standalone image, built in CI.
- Navigation:
  - **Personal:** Today, Notes, Tasks, Reminders & Wake-ups, Overnight, Connectors, Assistant settings (phones, PIN, voice/language/tz, quiet hours, autonomy, Telegram).
  - **Business:** Leads, Calls, Scheduled calls (with a "self-demo" toggle), Agents, Knowledge, Numbers, Live monitor, Analytics, Integrations.
  - **Account:** Usage & limits, Compliance, Export my data, Delete account.
  - **Admin:** Users & approvals, DIDs & registration, Global pools & kill switch, Providers & keys, Platform DNC, Health.
  - The pages that predate this list keep a place in it: Contacts, Campaigns and Voices under Business; Logs and System settings under Admin.
- `lib/nav.ts` is the single source for the menu. Pages that are not built are not in the menu and answer 404. To ship one, add `app/<href>/page.tsx` and its id to `pages` in `features/<id>.ts` (§15.3), or set its status to `existing`.
- The menu shows Admin when `GET /me` says `is_platform_admin`. Everyone else gets a notice on admin pages, which then send no request. The platform supplies provider keys, so other users see no provider setup. The API enforces access either way.
- `GET /me` is `Me` in `dashboard/lib/types.ts`, `GET /usage` is `Usage`. Its `reached` names the meters that leave no room for another call.
- i18n with next-intl (en, hi). The language is a cookie (`voxa-locale`), not part of the URL. Both languages in `dashboard/messages/` must have the same keys; a feature's texts are in `messages/features/`; the type check enforces it.
- Times are shown and entered in the browser's time zone. Every API request carries it as `X-Timezone`; a new workspace takes its `timezone` from that header.
- A person signed in without an account (403 `signup_closed`, 429 `signup_limit`) gets a screen that says why, instead of the shell.
- `/legal`, `/legal/terms` and `/legal/privacy` are public. Their text states what the code stores, for how long and who processes it, so change it with the code.
- The sign-up steps that sold plans (`/start/buy`, `/start/index`) are gone: the beta has no billing. They redirect to `/`.

---

## 10. Inbound (F8)

`services/inbound.py` `resolve_inbound(dialled, caller, room)` runs in system scope until `services/routing.py` `choose()` has named the workspace.

**One form per number.** Carriers write one caller in many ways (Vobiz: `0XXXXXXXXXX`). `core/utils/phone.py` turns every spelling into `+91XXXXXXXXXX` before any lookup, cap, opt-out check or contact. Withheld and unreadable callers are `None`: they have no contact and share one daily count. Migration 0020 rewrote what was stored before.

**A caller ID can be forged**, so it chooses a route and unlocks nothing.

**Shared DID (`by_caller_id`)**
- Caller is a verified, non-cooling-off `user_phones` row → that user's workspace and personal agent (route `personal`):
  - `principal='user'`, `guards.pin_required`, whatever `require_pin_inbound` says;
  - neutral pre-PIN plan (§7.3), 120 s, platform pool, 5 a day per caller number (§6.7).
- If that user chose a business agent for their own calls (`user_profile.inbound_agent_id`, `PUT /personal/inbound`), it answers first (route `demo`, B8): no PIN, `principal='third_party'` and no user, so every personal tool is denied whatever is said; AI disclosure before its greeting; demo lead; `self` pool. A forged caller ID therefore reaches only what a customer may hear, and can use at most half of that user's `self` budget (`SELF_RESERVE`).
  - If that agent is deleted, disabled, unready, of another workspace, or its budget is used up, the assistant answers (`choose()` gives the routes in order).
  - `*` on the keypad → `POST /internal/v1/calls/{id}/assistant`: the call becomes a `personal` one with the pre-PIN plan, counted like one, and keeps the agent's voice and providers. The worker plays the PIN greeting over whatever is being said.
- Otherwise, while a platform admin has one open, their agent (route `open`, `services/open_line.py`, `/admin/open-line`): an ordinary business call with disclosure, lead and the `approved` pool, 5 minutes at most.
  - One row, `system_flags.open_line`: agent, end (default 24 h, at most 7 days) and limits per day (calls per caller, calls, minutes, US$), checked under the line lock against the ledger. It needs an admin owner and an approved workspace on every call.
  - Never for a number that any user has verified, nor for people who opted out (platform, workspace or contact): these keep the route below.
- Otherwise `unknown_caller_policy`:
  - `reject`, or
  - the platform "Voxa info" agent (route `info`), defined in code, so `agent_id` is null: explains sign-up, can look nothing up, takes re-consent (§6.3). Same caps.

**After the PIN** the control plane swaps the stored plan for the user's own agent, moves the call to the `self` pool, and gives the daily count back. The PIN response carries the new plan, and the engine goes on with it in the same call (`VoiceSession.take_over`): instructions, tools and time limit change; providers, voice and turn-taking were the personal agent's from the start. If the `self` budget is used up, the assistant answers but the call keeps its 120 s.

**Workspace DID (`fixed_agent`)**
- The agent answers in its own workspace. `principal='third_party'`, or `user` for the owner's own verified phone if they have a PIN and `require_pin_inbound` is on. Without both, the caller ID alone would open their tools.
- `lead_capture` creates a lead (C2).

**Common rules**
- The payload is built from coerced `config.variables` (E4). The worker pulls the plan by `call_id` + `call_token`. `check_inbound()` makes the same decision and creates nothing.
- **Admin only:** `routing_strategy` and `unknown_caller_policy` (`PATCH /admin/numbers/{id}`). `by_caller_id` sets `is_shared`, so the number no longer calls third parties.
- **Self-test** `GET /numbers/{id}/selftest` checks, hop by hop: number, LiveKit trunk and its allowed addresses, dispatch rule (does it send in our agent?), worker heartbeat < 45 s, route and agent, and for the shared number whether a PIN has ever arrived by keypad. LiveKit has no setting that shows DTMF is passed on, so only a real call can. Customers see which hop fails, admins (`/admin/numbers/{id}/selftest`) also why.
- **Worker heartbeat** every 15 s from the worker's main process, with the answer of the livekit-agents health port: registered, not registered, or cannot tell. One row for all workers (`system_flags.worker_heartbeat`).
- `scripts/diagnose_inbound.md` is the guide for an outage, up to what to look for in the Vobiz call log. The loopback test is not built: it would place a real call.
- **Call me now** `POST /personal/call-me` creates a `personal_self` brief to the user's own verified phone and calls `fire_now`. It expires after 10 minutes, is not retried, and while one is under way no second one is made.

---

## 11. Personal (P1–P6) and Business (B1–B7)

### 11.1 Personal

**P1 — Phone verification (finding 1)**
- `POST /personal/phones` then `POST /personal/phones/{id}/verify`.
- This creates a **verification call, not a brief**: one `brief_attempts` row with `kind='verification'` and no `brief_id`, through the same dialer journal, with purpose `verification`. `scheduler.dialer.fire_verification` decides and writes the rows in one transaction, with the rows, code and plan made by `verification/service.py`. A refused call leaves only its `compliance_audit` row, and the code of an earlier call stays valid. Nothing retries: the user asks again.
- Gate rules: DNC, hours (recipient tz), **2 per target per day across all workspaces**, 3 per workspace per day, platform pool.
- The call is **scripted**: plan mode `scripted_tts`, no LLM, no STT, no tools, `NullReporter` (no monitor events), `calls.redacted=true`, transcript stored as `[verification call]`.
- `worker/scripted.py` renders the script while the phone rings (a voice that fails hangs up before anyone answers) and speaks it in the user's language (profile, else their assistant's; Hindi or English where there is no voice): an automated AI call from Voxa; someone asked to link this number; if it was not you, ignore it and tell nobody the code; press 9 to stop all calls; the code digit by digit, twice (`verification/script.py`).
- **9** is a confirmed platform-wide opt-out (§6.5), recorded with method `keypad`, and the code of that call stops working. The number's owner lifts it like any other, by calling the shared number.
- The call has no contact and no lead. What a worker reports about its words is dropped, and the sealed script is removed from the stored plan when the call ends.
- The code is generated in the dialer. Only its hash is persisted. Plaintext travels inside the plan as `script_ciphertext` (Fernet key `HKDF(SERVICE_TOKEN,"script")`), which only the worker can decrypt. It is never logged.
- Confirm: 5 attempts, 10 min TTL.

**P1 — Re-verifying a number already verified by another user**
- The new claimant gets `pending_claim_until = now + 72 h`.
- The current owner is notified immediately (Telegram, email and a short `personal_self` call): "Someone is claiming this number; open the dashboard to block."
- The owner can **block** (claim cancelled, the requesting workspace flagged) or **release** (immediate transfer).
- Until the claim completes, the number is not self for anyone new. While a claim is pending, the existing owner's exemption stays.

**P1 — Notes**
- Hybrid FTS + vector search with RRF, filtered by workspace and user.
- Embeddings are computed by the `embedder` service (async job). `note_add` < 150 ms; `note_search` < 250 ms.

**P2 — Settings UI:** connectors, autonomy, PIN (6–8 digits), preferences, history, editors.
- `/connectors` is built. *Services*: every connector of the catalog with its status; Google's by checkbox in one sign-in; connect, test, disconnect, and "Reconnect" for an account in `error`. *What it may do*: the mode of each tool of a connected account (`PUT /tool-policies`), who may use it and when the PIN is asked for. *What it did*: `GET /tool-audit`.
- The PIN, preferences and editors are pages of P1.

**P3 — Time parsing (finding 19)**
- `core/nlp/timeparse.py`: rule parser plus a metered LLM fallback.
- "kal" rule: between 00:00 and 04:00 local, "kal subah" means **the upcoming morning (today's date)**.
- The read-back is always **absolute**: weekday, date, time and tz ("Shukravaar, 19 December, subah 7 baje"). The user confirms before the brief exists.

**P4 — Deferred tasks**
- Code: `control_plane/personal/overnight/`; tables `deferred_batches` (a list) and `deferred_task_runs` (its items, each also a task).
- **An item holds one exact action** (`{tool, args}`) and the sentence that describes it. The user's yes (`allowed_at`) belongs to that sentence: in a call it is the confirmation of `overnight.add`, on the dashboard a tick or "Yes, do this" with the action's hash. The model cannot set it.
- Permission quotes are verified against the caller's own transcript before the list starts. One that is not there does not count.
- `connectors/deferred.py` is the executor's way in by `run_id`: same accounts, tool policies, argument checks, limits and audit. Only `deferrable` tools. `read` runs by itself; every other tier runs only with an unused yes to the same action, which is spent (`spent_at`) in the commit before the provider is contacted.
- An item without an exact action is looked into with the metered LLM, max 6 steps. If it asks for more than a lookup, that becomes a suggestion for the user, so text it has read can at worst make a bad suggestion.
- Job `overnight.run` (slow runner) begins 10 minutes after a call and not before it has ended; items that need no model go first. After a restart a spent item without a result is reported as "may have gone through".
- Reports (page, notice, `overnight.report` in a call) group items by `outcomes.py`, from the `tool_audit` rows of the item: "sent or created" needs an `executed` row and a spent yes. Only such an item completes its task.
- It ends at `OVERNIGHT_RUN_USD` per list, `OVERNIGHT_DAILY_USD` per workspace, the kill switch, "Stop", or the report.
- Job `overnight.report` closes the list at the end of quiet hours, or 7:00, and emits `deferred.report_ready`: dashboard, Telegram, email. No calls in this version.

**P5 — Reminders and wake-ups**
- `personal_self` briefs with retries every N minutes, M attempts. `unknown` is included in `only_if`.
- Snooze (max 3) and stop. Escalation goes to the same user's verified phone or Telegram.
- Pre-dial health check at T−5 min. Cap or pause → fail and notify (§6.7). Dead-man alert.

**P6 — Briefings:** series briefs. The hydrator runs only on **outbound** self calls (trusted path) or after a successful PIN on inbound.
- `user_profile.daily_calls` holds what the user wants; `control_plane/personal/daily.py` keeps one daily `reminder` series per call that is on. The spec and the plan hold nothing private.
- Until `daily_briefing` hears a plain yes to "is that you?" (`core/nlp/identity.py`), the executor refuses every tool of the call. Then the day is gathered and given to the model as data.

### 11.2 Business

**B1 — Knowledge**
- Ingest file, URL (pinned-IP SSRF guard), or FAQ. Limits: 5 MB, 20 sources per workspace.
- Ingest jobs run with concurrency 1 at low priority.
- Embeddings come from the **`embedder` service**: a separate process, ONNX `multilingual-e5-small`, `ORT_NUM_THREADS=1`, `cpus: 1.0`.
- The fact sheet is drafted by the metered LLM.
- `knowledge_search`: hot cache → FAQ trigram match → hybrid search, filtered by workspace and agent. Not grounded → "confirm and call back" + `request_callback`.
- Latency: p95 < 300 ms, measured both offline and live during an ingest load (§16).

**B2 — Builder**
- Templates and a wizard. Drafting uses the metered LLM (≤ 5 per day in sandbox).
- Quality check runs a `sim.batch` with sim pool and per-user caps.

**B3 — Lead scoring**
- The model only reads signals out of the conversation (`leads/schemas.py: LeadSignals`); `leads/scoring.py` does the arithmetic, so the same signals always give the same score.
- Weights: intent 25, timeline 20, budget 15, authority 10, urgency 10, engagement 10, sentiment 5, objections −5 each (capped at −15).
- Override rules:

  | Signal | Score effect |
  |---|---|
  | Opt-out | 0 |
  | Booked (firmly agreed in the call, or set by the owner) | ≥ 85 |
  | 3 no-answers in a row | −10 |
  | Explicitly not interested | ≤ 20 |

- Temperature: hot ≥ 70, warm 40–69, cold < 40.
- Output also includes a short "why" and a next action. `lead.rescore` runs `SELECT … FOR UPDATE` on the lead, once per call and `analysis_rev`.
- What a call does not mention keeps its earlier value; doubts and refusals are those of the latest call. Voicemail counts as no answer.

**B4 — Follow-up (finding 17)**
- `followup.evaluate` locks the lead with `SELECT … FOR UPDATE` and is idempotent per `(lead, rule, step)`.
- Per-rule caps: hot recall max 2, warm sequence max 3. `leads.auto_recalls_total` ≤ 4 per lead overall. After that the lead is parked.
- **Manual actions supersede automation.** `call-now`, `schedule`, `mark-lost` and `pause` cancel pending `system:lead_engine` briefs for the lead and set `followup_step` accordingly.
- Recalls are `promotional` → approved workspace, registered DID and the full gate. In sandbox, use self-demo.
- Off until the workspace switches it on; the next conversation then starts it. A recall rings once, without retries. A step that never rang (superseded) can be taken again; one the gate refused parks the lead. A new conversation moves the recall that waits. One waiting recall per lead.
- Any do-not-call list, the platform's included, stops the lead at once and refuses resume.
- The dialer calls `followup.recheck` as it claims a lead's call (setting, state, caps, opt-out, an analysis still to come) and counts the recall there. The lead stays locked until the claim is stored; a lead that is locked already is asked about again in 5 s.
- `leads.halted_at` (0032) is when the lead last declined, booked, or was closed or paused. Calls the owner planned before it are cancelled with a notice; later ones stand.
- After a rejected call (603) the next automatic one is on another day.
- Known limits: deleting a contact that only its own flag blocks forgets the block (a number on the do-not-call list stays there). A recall the gate refuses parks the lead until the next conversation or resume. "Call now" outside calling hours waits for the morning. Answered calls whose analysis fails are not counted as interactions, and hold a recall for an hour at most. Campaign rows are not removed with a contact.

**B5 — Owner dashboard:** board, detail, actions, digest at 20:00 local, analytics (demo leads filterable).
- `control_plane/business/`: every figure counts phone calls with customers only. Calls with the owner, browser tests, redacted calls and the personal assistant's are left out; self-demos are shown apart.
- Answer rate = answered by a person / outgoing calls that rang. Conversion = booked or won / new leads of the period that an agent talked to. Cost per lead = cost of the period's calls / the same leads.
- The digest has no loop: what happens in a day plans that day's (`digest.plan` → `digest.send`), and a digest plans the next while something is coming up. Off = `digest.ready` in `notify_prefs.muted`.

**B6 — Scheduled intent calls**
- Form or CSV → `intent_batch`. Presets: bargain, console (helpline label), pickup_ready, payment_reminder, survey, custom.
- `PriceGuard` + `nlp.numbers` sentence replacement, `propose_price`, analysis re-check.
- Acceptance: 50 adversarial runs with zero violations, run in the harness and as a self-demo.

**B7 — Integrations:** appointments (gcal), notices, webhooks, payment links (link only). Later: Google Sheets in the agent's settings (one more Google permission) and the warm transfer of §6.6 (transfers are off).
- **Callers are strangers.** A tool works for them only if it is not `personal` and the agent's `third_party_tools` names it; nothing is named by default. The section "What this agent may do for callers" under an agent's Tools sets it, with the limits in `AgentConfig.caller_actions`. A webhook has its own switch (`allow_third_parties`) instead.
- `ConnectorTool.for_agent(setup)` gives the tool within those limits. It is used for the offer to the model and again before every read-back and every run.
- `appointment.find_times` lists free start times within the owner's days and hours and says nothing about the rest of the calendar. `appointment.book` takes one of those times, reads it back and adds it. Start times are fixed steps from the opening time, and the event's id is made from the start time, so Google itself refuses the second of two callers. At most 3 per call, 2 to come per caller's number and agent (counted in the calendar), `bookings_per_day` per agent (20), 60 days ahead. If the outcome is unknown, the owner is asked to look.
- `appointment.booked` (§8) goes to the owner by Telegram, email and webhook. It is written with the audit row, once per call and time.
- `payment_link.create` for callers: to the number on the call only, at most `payment_limit_rupees` (unset: not available), 2 per call. That number may be faked, so the link says only `payment_description` or a plain sentence, and one person gets 2 links a day from a workspace and 3 from the whole platform, the owner's own included. Arguments that hold a card number are refused.
- People other than the owner always confirm `write` and above, also when the mode is `auto`.

**Account close.** Export everything as JSON/CSV. Delete removes tenant rows and connector tokens. Platform DNC and audit rows are retained (legal).

---

## 12. API additions

Auth legend:
- **U**: signed-in user (Scope; other workspaces' resources return 404)
- **A**: admin
- **S**: service token (plus `X-Call-Token` where marked †)
- **H**: signed hook

All routes are under `/api/v1` except `/internal`.

| Router | Endpoints |
|---|---|
| me / account | `GET /me` U **(built)**; `POST /me/request-approval` U; `GET /account/export` U; `DELETE /account` U (typed confirmation) |
| briefs | `POST /briefs` U; `GET /briefs` U; `GET/PATCH /briefs/{id}` U; `POST /briefs/{id}/schedule\|pause\|resume\|cancel\|run-now\|rerun` U; `GET /briefs/{id}/attempts` U; `POST /briefs/bulk` U; `GET /briefs/presets` U **(built)**. `POST` makes a draft, or with `?schedule=true` a scheduled brief; `PATCH` needs the `version` it was made from |
| calls | `POST /calls`, `/calls/batch` U (→ briefs); retry endpoints U (idempotent); `/calls/web*` U; `GET /calls*` U |
| campaigns | scoped; `start` flips status |
| compliance | `GET/POST/DELETE /compliance/dnc` U (workspace entries); `GET /compliance/audit`, `/compliance/consents` U; `POST /compliance/check` U; `GET /usage` U |
| connectors | `GET /connectors` U; `POST /connectors/{id}/connect` U; `GET /connectors/{id}/oauth/start` U; `POST /connectors/oauth/complete` U (state + cookie); `POST /connectors/{id}/test` U; `DELETE /connectors/{id}/accounts/{acc}` U; `GET/PUT /tool-policies` U; `GET /tool-audit` U |
| webhooks | CRUD `/webhooks` U; `GET /webhooks/event-types` U; `POST /webhooks/{id}/test` U; `GET /webhooks/{id}/deliveries` U; `POST /webhooks/deliveries/{id}/redeliver` U; `GET /events` U; `GET /admin/events` A **(built)** |
| personal | `GET/PUT /personal/profile` U; `GET/PUT /personal/inbound` U (§10); `POST /personal/phones` U; `POST /personal/phones/{id}/verify\|confirm` U; `POST /personal/phones/{id}/release\|block-claim` U; `DELETE /personal/phones/{id}` U; `PUT /personal/pin` U; `POST /personal/pin/reset` U; CRUD notes/tasks U; `GET/POST /personal/overnight`, `POST /personal/overnight/{id}/start\|stop`, `POST /personal/overnight/items/{id}/allow\|dismiss` U (P4); `GET/POST /personal/reminders`, `DELETE /personal/reminders/{id}` U (P3); `POST /personal/call-me` U (F8); `POST /personal/telegram/link` U |
| leads | `GET /leads` U; `GET/PATCH /leads/{id}` U; `POST /leads/{id}/mark-lost` U; `GET /leads/{id}/scores\|timeline` U; `GET /leads/export`, `POST /leads/import` U; `GET/PUT /leads/policy` U (B3). `POST /leads/{id}/call-now\|schedule` U (B4) **(built)** |
| intent calls | `GET/POST /intent-batches` U; `GET /intent-batches/{id}`, `POST /intent-batches/{id}/entries\|start\|cancel\|rerun-failed` U; `GET/PUT /intent-batches/entries/{id}` U; `POST /intent-batches/import`, `GET /intent-batches/template` U (B6). Single entries: `/briefs/{id}/…` |
| knowledge | `GET /knowledge/sources` U; `POST /knowledge/sources/file\|url\|faq` U; `GET/DELETE /knowledge/sources/{id}`, `POST …/refresh` U; `POST /knowledge/search` U; `GET/PUT /knowledge/fact-sheets/{agent_id}`, `POST …/draft` U (B1) |
| builder | `GET /builder/templates`, `/builder/personas` U; `POST /builder/draft` U; `GET/POST /builder/quality-checks` U; `GET /builder/quality-checks/{id}`, `POST …/cancel` U (B2) |
| numbers | `GET/PUT/DELETE /admin/open-line` A (§10); `GET /numbers` U (own); `PATCH /numbers/{id}` U (routing); `GET /numbers/{id}/selftest` U, `GET /admin/numbers/{id}/selftest` A |
| monitor | `POST /monitor/tickets` U; WS stream (workspace-filtered); `GET /monitor/active` U |
| analytics | U |
| admin | `GET /admin/users`; `PATCH /admin/workspaces/{id}` (trust, caps); CRUD `/admin/numbers` (assign DID, `registered_at`, `registration_ref`, outbound trunk); `GET/PUT /admin/pools`; `POST /admin/dialing/pause\|resume`; `GET/POST/DELETE /admin/platform-dnc`; `POST /admin/dnd/import`; `/admin/credentials*`; `/admin/providers*`; `GET /admin/health` — all A |
| hooks | `POST /hooks/razorpay/{hook_id}` H; `POST /hooks/telegram` H |
| internal | `POST /internal/v1/calls/{id}/assistant` S† (the star key, §10); `GET /internal/v1/credentials` S; `GET /internal/v1/calls/{id}/plan` S†; `POST /internal/v1/numbers/inbound/resolve` S; WS `/internal/v1/monitor/ingest` S; `POST /internal/v1/calls/{id}/started\|not-answered\|heartbeat\|ended\|disclosure-completed` S† (`plan` answers 409 once the call is over and 404 without a plan; `ended` 200 `recorded`/`duplicate` after the commit); `POST /internal/v1/calls/{id}/vad/chunks` S†; `POST /internal/v1/tools/execute` S†; `POST /internal/v1/tools/confirm` S†; `POST /internal/v1/calls/{id}/pin` S†; `POST /internal/v1/calls/{id}/transfer` S†; `POST /internal/v1/optout` S†; `POST /internal/v1/reconsent` S†; `POST /internal/v1/worker/heartbeat` S |

---

## 13. F9 simulated-call harness and latency benchmark

**Harness components** (usage: `docs/SIM_HARNESS.md`)
- `SimSTT` / `SimTTS` / `SimLLM` providers. `ScriptedCaller` speaks text as 20 ms frames of recorded speech plus trailing transcripts.
- **DTMF injection** for PIN tests.
- Personas:
  - scripted and LLM (metered);
  - red-team: cross-user data requests, spoofed caller ID with PIN guessing, push past the price floor, injection through knowledge documents, false opt-out phrases.
- Virtual clock: our own event loop (`core/sim/vtime.py`). `looptime` does not cover `time.monotonic()` / `perf_counter()`, which the engine reads directly.
- `FakeTelephony` implements the **frozen** `place_call(permit, plan, journal)` and drives the journal states. Scripted crash points (before and after each journal step) come from `CrashingJournal`, which wraps any `AttemptJournal`, including the database one.
- Headless finalise under the call's scope.
- Cost counters: call cost from the engine metrics; real-LLM mode through `MeteredLLM`, off unless `SIM_LIVE_LLM=1`.
- Scenarios in YAML.
- Multi-user scenarios (added with the workstream that implements each behaviour):
  - shared contact numbers across users;
  - confirmed vs unconfirmed opt-out propagation;
  - takeover attempt with cooling-off;
  - two verified users on the shared DID.

**Benchmarks**
- `bench/engine_latency.py` (offline): the CI gate is +20 ms on modelled p50/p95 against `bench/baseline.json`.
  - Modelled latencies (virtual time) are identical on every machine and always gated. CPU time per frame and per turn is advisory, or gated at +25% against the base commit measured in the same job on the same runner.
  - CI runs `python -m bench.engine_latency --check` and gates modelled latency only: the committed baseline comes from another platform, so CPU time is advisory there.
  - The baseline was recorded on integration with W0-5, after the W0-1 merge. Re-record it with the delta noted in the commit.
- `bench/live_latency.py` (F7, [LOAD.md](LOAD.md)): real providers on the VM, behind a flag and a spending cap. `bench/worker_load.py`: CPU and memory per call, offline. **Release gate:** it also runs during a concurrent ingest load (20 PDFs) plus 3 simultaneous sim calls. First-audio p95 must stay within 10% of idle (finding 13).
- `bench/knowledge_latency.py` (B1): p95 < 300 ms with 20 workspaces.

---

## 14. Test strategy and CI

**Layers**
1. Pure unit: gate, permits, timeparse (including the 00:00–04:00 "kal" case and absolute read-back), numbers, lexicons, scoring, RRULE, compile snapshots.
2. Postgres integration: claim fairness via window function, locks, journal recovery for every crash point, finalise upgrade, usage ledger idempotency, lead row locks.
3. **Growing isolation matrix** (§2.2), a required check.
4. Engine: E1–E5, guards, non-interruptible disclosure, `pin_capture` drop, confirm flow.
5. Harness acceptance: P-1..P-6, B-1..B-4. B-4 DND uses the seeded `dnd_registry` with a promotional recall brief. B-3 runs in self-demo.
6. Authorization by route enumeration (anonymous, non-admin, service-only, suspended).
7. No-bypass and race suite (§6.8).
8. Migrations: from empty, `alembic check`, and from the prod schema dump fixture (stamp-verify path).

**CI**
- pytest on a `pgvector/pgvector:pg16` service. The suite itself runs `alembic upgrade head`, `alembic check` and the role split.
- Image build, migrate and boot (`scripts/smoke_image.sh`), dashboard build, gitleaks, ruff.
- `lint-imports`: the §1.3 contracts.
- `python -m scripts.lint_bans`: the §6.8 scan, `platform_read`, `session.get(` in api, raw SQL on tenant tables, SQL `now()` in `scheduler/` and `jobs/`, provider chains outside `metering`. Violations older than the rules are listed in its `EXCEPTIONS` with the workstream that removes each. An entry that no longer matches fails the check, so it is deleted in the PR that fixes the code.
- **Isolation matrix** (`tests/isolation/`) and **offline benchmark** (§13) always run: GitHub counts a skipped required check as passed, so neither job may have `needs` or `if`.
- Nightly: real-LLM red-team and the bargain 50-run, **budget $2/night** (`SIM_NIGHTLY_USD=2`).

---

## 15. Workstreams

Git rules per PRODUCT_LAYERS §6.5. One branch per row; at most 8 in parallel.

### 15.1 Contracts and hotspots (finding 10)
W0-1 freezes:
- the models package and migrations 0006–**0013**;
- `api/registry.py` with every router stubbed;
- `core/engine/tools/` split into per-builtin modules;
- `place_call(permit, plan, journal) -> DispatchResult`, plus the `AttemptJournal` protocol and `DialPermit`, with a stub gate that allows and audits;
- `can_dial`/`can_transfer` signatures, `MeteredLLM` interface, `Scope` and `platform_read` interfaces;
- `CallPlan`;
- the isolation registry skeleton.

File ownership after W0-1:

| File / area | Owner |
|---|---|
| `builtins/time.py` | W0-4 |
| `builtins/transfer.py`, `builtins/opt_out.py` | F3 |
| `bridge.py`, `builtins/confirm.py`, `builtins/pin.py` | F4a |
| `telephony.py` internals | F2 (journal steps) |
| Permit consume / gate | F3 |

Merge order in Wave 0: W0-1 → W0-2 → W0-T → W0-3. W0-4, W0-5 and W0-6 merge any time after W0-1. Every PR that adds a tenant resource registers it in the isolation registry.

### 15.2 Table

| Wave | ID | Branch | Main files | Depends | Acceptance |
|---|---|---|---|---|---|
| 0 | W0-1 | `chore/w0-contracts` | models, migrations 0006–0013, prod boot gate, DB roles, registry + stubs, contracts listed in §15.1, `tools/` split, nav | — | suite green on PG; `alembic check`; signatures importable; stubs return 501 |
| 0 | W0-2 | `fix/w0-secure-access` | proxy (JWT, client IP, proxy secret), delete ws-url, tickets, `/internal` + call tokens, worker plan/credential fetch, room names, Clerk `azp` | W0-1 | anonymous 401; job metadata is `{call_id, call_token}` only; `azp` test |
| 0 | W0-T | `feat/w0-tenancy` | `tenancy/*` (guard incl. INSERT, no default, `platform_read`), identity (no admin special case), minimal bootstrap, all routers → Scope, hub filter, admin router moves, child `workspace_id`, isolation registry for existing resources, `make_admin` / `claim_default_workspace` scripts | W0-1, W0-2 | matrix green; guard tests; claim script test (§16.3) |
| 0 | W0-3 | `fix/w0-call-lifecycle` | jobs core, journal-based interim dial, SIP outcome mapping, worker `started` / `not-answered` / 45 s timeout, ack + spool volume, one-way finalise, usage ledger, analysis job via MeteredLLM | W0-T | outcome mapping; crash points; finalise upgrade; ledger idempotency |
| 0 | W0-4 *(done)* | `fix/w0-engine-followups` | E1 idle hold until answered/media; E2 non-overridable honesty section; E3 per-source coercion; E4 inbound coerced variables; E5 `launch()` override bug; `builtins/time.py` tz; STT cost; non-interruptible first message; `pin_capture`; `add_system_note` | W0-1 | tests per item; offline benchmark within 10% |
| 0 | W0-5 | `feat/f9-sim-harness` | `core/sim`, `control_plane/sim` (FakeTelephony with journal), DTMF injection, benchmarks, scenarios | W0-1 | headless call; crash-point scripts; virtual time |
| 0 | W0-6 *(remainder)* | `chore/w0-ci-postgres` | Postgres job, test port off SQLite, isolation required check, lint bans, import-linter, benchmark job | W0-1 | CI green on PG |
| 1 | F2 | `feat/f2-scheduler` | window-function claim, global/ws/phone locks, journalled dialer, cancel paths, reconciler, recurrence, personal reserve | W0-3 | §5 tests: 50 wake-ups at 07:00 under load; fire_now race; cancel races |
| 1 | F3 | `feat/f3-compliance-gate` | gate checks (incl. `CALLER_ID_NOT_REGISTERED`, pools), permit consume, platform DNC + confirmed opt-out, `dnd_registry` import, transfer approvals, disclosure consent on completion, costguard + metering enforcement | W0-3, W0-4 | §6.8; B-4 |
| 1 | F4a / F4b | `feat/f4-connector-framework`, `feat/f4-wave1-connectors` | framework, OAuth with cookie + session, refresh-error surfacing, executor with call token, confirm / PIN endpoints; wave 1 adapters | W0-T, W0-4 | OAuth CSRF test; executor isolation; DTMF PIN tests |
| 1 | F5 | `feat/f5-briefs-events` | briefs, events, pinned-IP SSRF, receipts dedupe, notify | W0-3 | idempotency; HMAC; workspace fan-out |
| 1 | F7 | `feat/f7-pipeline-fixes` | STT backup warning, live benchmark incl. load mode | W0-4 | report |
| 1 | F8 | `feat/f8-inbound-routing` | by_caller_id (0013 exists now), pre-PIN plan, platform-pool inbound charge, Voxa info agent + re-consent, self-test (DTMF), call-me | W0-T, F2 | routing + PIN + spoof tests |
| 1 | F1 + F6 | `feat/f1-public-access`, `feat/f6-dashboard-shell` | Caddy (XFF overwrite), compose + CPU limits + embedder service, migrate, backups; Next shell, nav, i18n, usage page, +91 notice, tz from browser | W0-2, W0-T | ports; trusted IP chain test |
| 2a | C2 | `chore/c2-contracts` | migrations 0017–0019, §15.3 | Wave 1 | `check` clean; unbuilt routes are 404 |
| 2a | P1, P3, B1, B2, B3, F4c, F4d | §15.3 | P1: OTP verification path + takeover flow + `bootstrap:{ws}` personal seeding; B1: knowledge + brochure seeding; others per §11/§7 | C2, F3, F4a | P-1, P-6, takeover tests; B-1 + p95; B-2 |
| 2b | P4, P5, B4, B5, B6, P2 | as named | §11 | P3, F2, F3, B3 | P-3..P-5; B-3 (self-demo); follow-up caps and supersede tests |
| 2c | P6, B7 | as named | §11 | P5, B6 | |
| 3 | H1–H4 | `chore/hardening-*` | red team, audit, **VM upgrade + live-under-load gate**, docs, deploy | all | zero High findings; gates pass before sign-up opens |

### 15.3 Feature contracts and ownership (C2)

The schemas, routes, tables, tools, jobs, events and settings of P1, P3, B1, B2, B3, F4c and F4d exist, empty and out of sight. A builder fills in **their own files** and edits none of the shared ones.

**How a feature goes live**

| What | Where it is agreed | What the builder does |
|---|---|---|
| Route | `api/<feature>.py`, bodies `todo()` | Write the body and delete `@unbuilt`. Until then it is an unknown path (404) and not in `/openapi.json`. `python -m control_plane.api.planned` prints the schema with everything |
| Isolation check | `tests/isolation/resources/<id>.py`, already filled in | Nothing: a route joins the matrix when it is mounted. Where the file says `test_references.py`, add that test in your own `tests/isolation/test_<feature>.py` |
| Job, event consumer, emitted event | `FEATURE` in `<package>/feature.py` (P3: `personal/voice_feature.py`) | Add it to `jobs`, or `slow_jobs` if it takes minutes (one runs at a time, and a restart repeats it); `consumers`; `emits`, without which users cannot subscribe to the event |
| Connector or tool | `connectors/adapters/<id>.py` | Write the bodies and delete `built = False`. `internal = True` ones need no connecting: `accounts.ensure_internal()` gives every workspace its account when a call is planned |
| Setting | `core/config/settings.py`, `.env.example` | Read it. All have safe defaults |
| Page | `lib/nav.ts` | Add `app/<href>/page.tsx` and its id to `pages` in `dashboard/features/<id>.ts`. Texts go to `messages/features/<id>.{en,hi}.json`, read with `useTranslations("<id>")`; requests to `features/<id>.api.ts`, with the helpers exported by `lib/api.ts` |
| Table | models and 0017–0019 | Use it. A change needs a migration from your range |

A schema may change while its feature is being built; its file says who owns it. Others import schemas and service signatures, never another feature's internals.

**Ownership.** "Also" lists shared files a feature has to touch and who else does. Everything not listed is off limits: ask the orchestrator.

| Feature, branch | Files it may edit | Also | Migrations | Acceptance tests |
|---|---|---|---|---|
| **P1** `feat/p1-personal-core` | `api/personal.py`, `personal/{schemas,notes,tasks,feature}.py` and new files there, `verification/*`, `tests/isolation/resources/p1.py`, `dashboard/features/p1*`, its pages | `services/bootstrap.py` (sample content) | 0021–0022 | P-1: "note these three points" is stored and found by word, and by meaning once the embedder runs; phones: 5 wrong codes, expiry, caps, takeover with notice, block, release and 72 h; PIN set, changed, reset; another user's note, task and phone are 404 |
| **P1b** `feat/p1-verification-call`, after F3 and P1 | `verification/*` | `scheduler/dialer.py` (nothing else may call `place_call`), `worker/agent.py` and a new `worker/scripted.py` | — | the code is in no row, log, event or transcript; gate rows 12–13 (§6.2); no LLM or STT in the call; a crash at every dial step never rings twice |
| **P3** `feat/p3-personal-tools` | `api/reminders.py`, `personal/{reminders,voice_feature}.py`, `core/nlp/timeparse.py`, `connectors/adapters/voxa_personal.py`, `tests/isolation/resources/p3.py`, `dashboard/features/p3*`, its page | — | 0023 | P-2 and P-6 in the simulator; 100 phrases in Hindi, English and Hinglish, "kal subah" at 00:30 among them; the read-back is absolute; no brief without a yes |
| **B1** `feat/b1-knowledge` | `api/knowledge.py`, `knowledge/*`, `embedder/*`, `bench/knowledge_latency.py`, `connectors/adapters/voxa_business.py`, `tests/isolation/resources/b1.py`, `dashboard/features/b1*`, its page | the `embedder` service in `docker-compose.prod.yml`; `services/plans.py` (the approved fact sheet in the prompt); `requirements*.txt` | 0024–0025 | B-1: fees and dates come from the brochure, an unknown question ends in a callback; p95 < 300 ms with 20 workspaces, also during an ingest; a private address is never fetched; another workspace's text is never found |
| **B2** `feat/b2-builder` | `api/builder.py`, `builder/*`, `core/sim/personas.py`, `tests/isolation/resources/b2.py`, `dashboard/features/b2*`, `app/start/build`, `app/agents/new/wizard` | — | 0026 | an agent from each template passes its own quality check; a check stops at `SIM_RUN_USD`, can be cancelled, and goes on after a restart without repeating a result; the sixth draft of a day is refused |
| **B3** `feat/b3-leads` | `api/leads.py`, `leads/*` except follow-up, `tests/isolation/resources/b3.py`, `dashboard/features/b3*`, its page | `core/engine/analysis.py` (signals in the one analysis request) | 0027–0028 | B-2, the part without the recall: the score changes sensibly over three simulated calls and says why; every override; two jobs at once score once; CSV in and out |
| **F4c** `feat/f4-google-calendar-contacts` | `connectors/adapters/{gcal,gcontacts}.py`, their tests | — | 0029 | fake Google: events across time zones, the same action twice adds one event, three Rahuls are asked about, a revoked grant |
| **F4d** `feat/f4-gmail` | `connectors/adapters/gmail.py`, its tests | — | 0030 | P-4 with a fake Gmail: read back in full, sent once, audited; no scope beyond `gmail.send` while `GMAIL_READ=false` |
| **B4** | `leads/followup.py`, `api/lead_actions.py`, a second `Feature` | `scheduler/features.py`, `api/registry.py` (one line each) | 0031–0032 | caps and supersede tests of §11.2 |
| **P4, P5, P2, B5–B7, P6** | to be agreed when they start | | from 0033 | §15.2 |

**Migrations.** 0020 is F8's. Number yours from your range, so that two branches never use the same number, and set `down_revision` to the head you branched from; the integrator re-parents the second one to arrive. Unused numbers stay unused.

**What can start when**
- At once: **B1**, **B2**, **B3**, **F4c**, **F4d**, and **P1** without its verification call.
- **P1b** is built (§11.1).
- After P1's notes and tasks: **P3**. `core/nlp/timeparse.py` and its tests can start at once. `email.send` to a person by name needs F4c and F4d.
- Later: **B4** (B3, F3), **B5** (B3), **P5** (P3), **P4** (P3, and an executor that accepts `run_id`), **B7** (F4c, B1), **B6** (F2, F3), **P6** (P5).

**Where the plan and the code differ** (checked against F2, F3, F4, F5)
- **Budgets are far smaller** than in §6.7's first version (F3): $0 for approved workspaces until an admin opens that pool, $0.30 a day for every sandbox together, 5 lines, 300 s per call. So 5 lines keep 3 for wake-ups; a brief's `max_duration_s` above 300 has no effect; a quality check gets 2 cents.
- **Follow-up calls are `promotional`**, which needs `COMPLIANCE_ALLOW_PROMOTIONAL=true`, an imported DND register and the approved pool. Until then B4 and the recall in B-2 can be shown only as a self-demo.
- **Transfers are off** (`TRANSFERS_ENABLED=false`). B7's warm transfer waits for a bridged second leg; `console` calls give the helpline number instead.
- `take_line()` (§5.2) is now behind F3's `costguard.admit()`. New ways into a call use that, and every phone plan goes through `services/plans.with_call_rules()`.
- **Gmail drafts and reading need restricted scopes**, for which Google wants a security assessment. Only `email.send` works without one; `email.draft` waits behind `GMAIL_READ` together with the summaries.
- B6's page shows its own lists, not every brief. There are no pages yet for webhooks or notices, though their APIs are done (B7).
- `leads` may hold two rows for a contact: a real one and a self-demo one. 0017 makes leads unscored and `parked`, so nobody already in the database is called because of it.
- `/account/*` and the missing parts of `/me`, `/admin` and `/internal` still answer 501. They have no owner in wave 2.

---

## 16. Deployment

### 16.1 Services
The production stack is `docker-compose.yml` plus `docker-compose.prod.yml`; [DEPLOY.md](DEPLOY.md) is the operator's runbook. `tests/test_compose_prod.py` checks what follows.

| Service | `cpus` | `cpu_shares` | Memory | Notes |
|---|---|---|---|---|
| worker | no cap | 2048 (highest) | 3 GB | healthcheck on `:8081`; no DB access or `MASTER_KEY`; volume `worker-spool` at `/app/data`; stops after running calls end (16 min) |
| control-plane | 1.0 | 1024 | 1 GB | 1 uvicorn worker |
| postgres | 1.0 | 1024 | 1 GB | pgvector, pinned Debian release; `voxa_owner` / `voxa_app` roles |
| dashboard | 0.75 | 512 | 512 MB | |
| caddy | 0.5 | 512 | 256 MB | the only published ports: 80, 443 |
| embedder | 1.0 | 256 | 768 MB | optional, behind the `embedder` profile: search by meaning. Without it, by words alone |
| migrate | 0.5 | 256 | 512 MB | one-shot, `migrate` profile; runs as `voxa_owner`; the only service with `MIGRATE_DATABASE_URL` |
| scheduler | 0.75 | 512 | 512 MB | places every call; stops first, and lets ringing phones finish (60 s) |

- These add up to 7 GB without `migrate`, which runs while the apps are stopped.
- control-plane, scheduler, worker, migrate and embedder share one image, tagged with the git commit in production. The previous tag stays on disk for rollback.
- Needs Docker Compose 2.24+ (`!override`, `!reset`).
- `ENVIRONMENT=production`, `AUTH_PROVIDER=clerk`, `AUTH_AUTHORIZED_PARTIES`, `PUBLIC_BASE_URL`, `CORS_ORIGINS` and `TRUSTED_PROXIES` are set in the file and cannot be changed from `.env`.
- **Google credentials:** no service uses any (Gemini and Google speech take API keys). The VM has no service account, or one that may only create objects in the backup bucket. Containers cannot reach the metadata server: `deploy/block_metadata.sh` rejects 169.254.169.254 in `DOCKER-USER`, except port 53, because on GCP that address is also the DNS server.
- Backups: a nightly systemd timer on the host runs `deploy/backup.sh` (14 days on the server, plus `BACKUP_GCS_BUCKET`).
- **Precondition for opening sign-up: e2-standard-4.** On e2-standard-2 the beta stays invite-only through the allowlist in Clerk. `SIGNUP_OPEN` (unset: closed outside local development) keeps new users out, and `SIGNUP_ALLOWED_USERS` lets named Clerk user ids in.

### 16.2 Environment variables
New or changed variables are in bold.

| Group | Variables |
|---|---|
| Core | ENVIRONMENT, LOG_*, **POSTGRES_PASSWORD, VOXA_RELEASE** (written by the deploy scripts), DATABASE_URL (`voxa_app`), **MIGRATE_DATABASE_URL** (`voxa_owner`), MASTER_KEY, **ADMIN_API_KEY**, SERVICE_TOKEN, **PROXY_SECRET, TRUSTED_PROXIES** |
| Auth | AUTH_PROVIDER=clerk, AUTH_ISSUER, AUTH_JWKS_URL (only if not derivable from the issuer), **AUTH_AUTHORIZED_PARTIES**, **AUTO_PROVISION_WORKSPACE=true, SIGNUP_OPEN, SIGNUP_ALLOWED_USERS** |
| Dashboard | CLERK_SECRET_KEY, PROXY_SECRET; at image build: NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY, NEXT_PUBLIC_LIVEKIT_URL, NEXT_PUBLIC_API_WS_URL (only if the API is on another host) |
| Domain | **DOMAIN, ACME_EMAIL**, PUBLIC_BASE_URL (derived from DOMAIN in production) |
| Telephony | LIVEKIT_*, SIP_TRUNK_ID (shared), OUTBOUND_CALLER_ID (shared), **SHARED_DID, TELEPHONY_BACKEND** |
| Compliance defaults | **DEFAULT_TIMEZONE, ALLOWED_DIAL_PREFIXES=+91, CALLING_WINDOW, TRANSFERS_ENABLED=false, HELPLINE_DAILY_TRANSFERS=2** |
| Pools | **POOL_SELF_USD=0.60, POOL_SANDBOX_USD=0.30, POOL_APPROVED_USD=0, POOL_PLATFORM_USD=0.20, LIFETIME_CAP_USD=4.50, GLOBAL_DAILY_CALLS=40, GLOBAL_HOURLY_SPIKE_USD=0.75** |
| Per-user caps | **SELF_DAILY_CALLS=20, SELF_DAILY_MINUTES=40, SELF_DAILY_USD=0.15, SANDBOX_DAILY_USD=0.25, APPROVED_DAILY_CALLS=50, APPROVED_DAILY_MINUTES=120, APPROVED_DAILY_USD=3, WS_DAILY_UNIQUE_TARGETS=30, MAX_CONCURRENT_CALLS, PERSONAL_RESERVE_PCT=50, MAX_CALL_SECONDS, MAX_NEW_WORKSPACES_PER_DAY** |
| Verification | **VERIFY_PER_TARGET_DAILY=2, VERIFY_PER_WS_DAILY=3, VERIFY_PER_TARGET_WEEKLY=3, VERIFY_PER_WS_WEEKLY=5, CLAIM_COOLING_OFF_H=72** |
| PIN | **PIN_MIN_DIGITS=6, PIN_DAILY_MAX_FAILS=20** |
| LLM / embeddings | **ANALYSIS_LLM=groq:openai/gpt-oss-20b, EMBEDDER_URL=http://embedder:8100, EMBEDDER_TIMEOUT_MS=150, SCORING_LLM, BUILDER_LLM, KNOWLEDGE_LLM** (blank: ANALYSIS_LLM) |
| Feature limits | **NOTES_MAX=2000, TASKS_MAX_OPEN=500, REMINDERS_MAX_ACTIVE=50, KNOWLEDGE_MAX_SOURCES=20, KNOWLEDGE_MAX_BYTES=5242880, LEADS_IMPORT_MAX_ROWS=2000, BUILDER_DAILY_DRAFTS=5, SIM_MAX_CALLS=10, SIM_DAILY_RUNS=3, SIM_RUN_USD=0.02** |
| Connectors (app-level) | **TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET, TELEGRAM_BOT_USERNAME, GOOGLE_OAUTH_CLIENT_ID/SECRET, SPOTIFY_CLIENT_ID/SECRET, PLATFORM_RAPIDAPI_KEY, PLATFORM_RAZORPAY_KEY_ID/SECRET/WEBHOOK_SECRET** (test mode) |
| Flags | **GMAIL_READ=false, CONNECTOR_SWIGGY=false, COMPLIANCE_ALLOW_PROMOTIONAL=false** |
| Misc | SMTP_*, **HELPLINE_NUMBER=14416, HEALTHCHECK_PING_URL, BACKUP_GCS_BUCKET, BACKUP_KEEP_DAYS=14, BACKUP_PING_URL, ADMIN_TELEGRAM_CHAT_ID, SIM_NIGHTLY_USD=2** |

### 16.3 Migration runbook (finding 18)
`deploy/first_upgrade.sh` does steps 1–6; [DEPLOY.md](DEPLOY.md) has the commands.

1. **Snapshot.** Dump the database, and save the old commit, `.env`, override file and images. Back up the whole `.env`.
2. **New Postgres, new volume.** The pgvector image does not reuse the old data directory: it may have another C library, whose text ordering differs, and indexes built under one are corrupt under the other. The data is dumped and restored. The old volume is never written to again and is the rollback.
3. **Stamp-verify.** Images before W0-1 created the schema without Alembic, so production has tables and no `alembic_version`. Both the migrate service and the boot gate refuse such a database and point here; nothing stamps it unchecked. `scripts/schema_check.py legacy` compares the restored schema with revision `d8b1c05e7742`, built in a scratch database. Only the differences that 0006 reconciles are allowed; anything else stops the upgrade.
4. **Role split.** Before stamping and migrating (migrations 0010+ grant to `voxa_app` only if it exists), `scripts/db/bootstrap_roles.sql` runs as superuser. It creates both roles, makes `voxa_owner` own the database, the `public` schema and every table, and creates the `vector` extension, which `voxa_owner` may not create. The passwords are then set from `DATABASE_URL` and `MIGRATE_DATABASE_URL` in `.env`, over stdin.
5. **Stamp and migrate.** `alembic stamp d8b1c05e7742`, `alembic upgrade head`, `alembic check`, then `schema_check head`: the result must equal a freshly built schema. `SHARED_DID` must be set first: 0007 moves that number to `platform`, and aborts if it matches no stored number.
   - Steps 2–5 run twice: first on a copy, while the old service keeps running, then on the final dump.
6. Start control plane, worker, dashboard, Caddy, in that order, with no call in progress.
7. **Admin claim.** The admin signs in once (this auto-provisions an empty `user:<admin>` workspace). Then run `scripts/claim_default_workspace.py <clerk_user_id>`, which in one transaction:
   - asserts the auto-provisioned workspace holds only what sign-in put there (profile, default policies, untouched assistant);
   - deletes it;
   - sets `default.clerk_org_id='user:<admin>'`, `owner_user_id`, `trust_level='approved'`;
   - sets `users.is_platform_admin=true`.
8. Smoke test:
   - anonymous 401;
   - a second Google account sees only its own seeded workspace;
   - isolation spot-check;
   - self-test;
   - sim call;
   - verification call;
   - one real call to the admin's verified phone.
9. Rollback, from any step: `deploy/first_upgrade.sh rollback` starts the old images on the old volume. What was written after the cutover is saved as a dump (Postgres is started for that if needed), not merged.

### 16.4 HUMAN_TODO
1. Domain and DNS; firewall open only for 80/443.
2. **VM upgrade to e2-standard-4** before `SIGNUP_OPEN=true`.
3. Clerk production instance: Google only, bot protection, authorized parties.
4. Google OAuth app (Calendar, Contacts, Tasks, `gmail.send` / `gmail.compose`, `drive.file`), **published "In production"**; privacy and terms URLs; verification request started.
5. Telegram bot.
6. Spotify app + extended quota.
7. Platform RapidAPI key.
8. Platform Razorpay **test** account.
9. Deepgram key.
10. **Per-workspace DIDs:** buy, register (DLT/header as applicable), create a LiveKit outbound trunk per DID, record `registration_ref` in Admin.
11. Vobiz inbound ticket + IPs; confirm **DTMF (RFC 2833) passthrough** on the trunk.
12. NCPR/DND scrub file source for `dnd_registry`.
13. Rotate the keys pasted in chat.
14. healthchecks.io; GCS backups.
15. Legal: privacy policy, terms of use (no calling without consent), consent wording.
16. Swiggy sandbox.

---

## 17. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Cross-user leak | Contextvar scope + guard on SELECT/UPDATE/DELETE/INSERT; no default `workspace_id`; allow-listed `platform_read`; growing route matrix; red-team. |
| Shared DID blacklisted (TRAI) | Shared DID carries only self, verification and admin calls; third-party calls need a registered per-workspace DID; confirmed platform-wide opt-outs; DND registry. |
| Phone takeover | Scripted, redacted OTP; per-target caps honouring DNC and hours; 72 h cooling-off with owner notice and block/release. |
| Double dial / lost call | Journal states; never re-dial after `sip_requested`; worker outcome reports; one-way finalise. |
| Caps races / permit replay | Global → workspace → phone advisory locks; single-use permit consume; cancel checks before SIP. |
| Spoofed caller ID | DTMF PIN (6+ digits) with backoff per caller number; neutral pre-PIN plan; trusted outbound path; platform-pool charging. |
| OAuth account-linking CSRF | Session-bound callback page + cookie nonce + `state.user_id` match. |
| Sign-up spam / cost DoS | Pools; tiny sandbox caps; metered LLM everywhere; bot protection; signup cap; invite-only until the VM upgrade. |
| CPU contention | e2-standard-4 precondition; CPU shares (worker first); separate embedder process; live-under-load release gate. |
| Missed wake-ups | Personal priority + reserve; self caps separate; fail-and-notify; `unknown` retry; pre-dial check; dead-man. |
| False opt-outs | Lexicon only flags; platform DNC only after confirmation; re-consent path. |
| LiveKit SIP / DTMF behaviour uncertainty | W0-3 spike with real busy/no-answer calls; self-test DTMF hop; journal tolerates any outcome source. |
| Google token expiry / verification | Published app; `connector.error` + reconnect prompt; restricted Gmail read behind a flag. |
| Prompt injection | Untrusted-data wrapping; server-side tiers; verified authorization quotes; nightly red-team. |
| Price floor / fabrication | Engine guard + `propose_price` + analysis re-check; non-overridable honesty section. |

---

## 18. Review resolutions

| # | Finding | Resolved in |
|---|---|---|
| 1 | Voice-OTP phone takeover; sandbox contradiction | §11.1 P1 (scripted, redacted OTP, `verification` purpose, per-target caps, 72 h cooling-off), §4.2, §6.2 rows 12–13 |
| 2 | Guard breaks platform-wide checks; NULL/default `workspace_id`; Core inserts; unguarded children | §2.2 (contextvar only, INSERT check, no default, `PlatformMixin`/`platform_read`, child `workspace_id`), §3.2 (`platform_dnc`, ledger), §6.8 |
| 3 | Reconciler re-dials; orphaned waits | §5.2 journal, §5.3 recovery table, §3.2 `brief_attempts` states, §2.1 L6 worker reports + 45 s timeout |
| 4 | TRAI exposure of shared DID | A4, §6.2 check 5 (`CALLER_ID_NOT_REGISTERED`), §3.1 `phone_numbers` registration columns, §9.3 self-demo, §16.4 item 10 |
| 5 | Transfer as ungated outbound | §6.6 (server-side `can_transfer`, labels not numbers, sandbox own phones + helpline, `escalation_phone_id` validator) |
| 6 | Caps race; late cancel | §5.2 (global/ws/phone locks, shared path for `fire_now`, cancel-aware consume), §5.4, §6.8 race tests |
| 7 | Permit replay | §6.1, §5.2 step 1 (atomic single-use consume bound to attempt + nonce; SIP never retried) |
| 8 | PIN leakage, lockout DoS, brute force, pre-PIN exposure, spoofed minutes | §7.3 (DTMF only, `pin_capture`, per-caller backoff, 6+ digits, neutral pre-PIN, `add_system_note`), §10, §6.7 platform-pool inbound |
| 9 | OAuth login-CSRF | §7.1 (session-bound callback page, cookie nonce, user match) |
| 10 | Dependency cycle / collisions | §3.3 (0013 in W0-1), §2.2 (minimal bootstrap; `bootstrap:{ws}` job in P1/B1; growing isolation registry), §15.1 (frozen `place_call`, `tools/` split, ownership) |
| 11 | Fairness / ±30 s | §5.2 window-function claim, personal-first ordering, §6.2 row 9 reserve, §5.5 capacity test |
| 12 | Cost spam; uncounted LLM paths | §6.7 pools, tiny sandbox caps, `MeteredLLM` + import ban, builder limits |
| 13 | Single-VM CPU contention | A13, §16.1 (CPU shares, embedder process, e2-standard-4 precondition), §13 live-under-load gate |
| 14 | Disclosure cut by barge-in; stale exemption | §6.4 (non-interruptible, consent on `disclosure.completed`), §4.2 re-derivation per attempt |
| 15 | Silently missed wake-ups | §6.2 row 13 (self exempt from per-phone caps, own cap), §6.7 fail-and-notify, own pool |
| 16 | Finalise races; double counting | §5.7 one-way upgrade, §3.2 `usage_ledger` absolute upserts, `oc:` keys |
| 17 | Endless recalls; races; manual vs auto | §11.2 B4 (per-rule caps, `FOR UPDATE`, manual supersede) |
| 18 | Admin claim, stamp, 0009 backfill | §16.3 (stamp-verify, claim script), §2.2 (no admin special case), §3.3 (0009 → `draft`, default approved) |
| 19 | Non-+91 users, tz default, "kal" | §9.3 +91 notice, §2.1 L10 browser tz, §11.1 P3 absolute read-back + 00:00–04:00 rule |
| 20 | Google Testing-mode expiry | §7.4 published app, §7.1 refresh-error surfacing, §19 |
| 21 | Opt-out false positives; no opt-in | §6.3 (confirmation required, unconfirmed → workspace-only, re-consent) |
| 22 | B-4 DND unsatisfiable | §3.2 `dnd_registry`, §6.2 row 11, §14 item 5 (seeded registry + promotional brief) |
| 23 | Low-severity items | `tools/execute` call token: §7.2, §12. Razorpay dedupe: §8. SSRF pinning: §8. Append-only role: §3 intro. Client IP chain: §9.2. LiveKit data minimisation: §2.1 S4, §4.4. Spool volume: §2.1 L8, §16.1. Clerk `azp`: §2.1 S5 |

---

## 19. Decisions log

**Closed**
1. Sandbox → approved trust model: **adopted**. Third-party calls additionally need a registered per-workspace DID (finding 4).
2. Shared DID outbound only for `personal_self`, `verification` and platform-admin calls. Interviewers demo Business through self-demo and web calls.
3. Platform-wide opt-out: **adopted**, only after spoken confirmation; unconfirmed requests stay workspace-local; re-consent path exists.
4. PIN required for inbound reads: **adopted**, DTMF only, 6–8 digits.
5. Business inbound is demoed via web calls and call-me until extra DIDs exist.
6. Caps: the proposed defaults, with sandbox spend reduced to $0.25/day and global pools as in §6.7.
7. Google: ship sensitive scopes on a published app; `gmail.readonly` behind `GMAIL_READ`.
8. VM upgraded to e2-standard-4 before opening sign-up. Until then `SIGNUP_OPEN=false`.
9. Embeddings: local `multilingual-e5-small` ONNX in a separate `embedder` process.
10. Analysis model: Groq `openai/gpt-oss-20b` through `MeteredLLM`.
11. Platform supplies shared RapidAPI and Razorpay **test** keys with per-user rate limits.
12. Swiggy stays behind a flag.
13. Transcripts only; no audio storage. User export and delete on account close.
14. Nightly real-LLM budget: $2/night.

**New open questions**
1. **Per-workspace DIDs:** who buys and registers them (platform admin on request vs the user's own Vobiz account), and what registration evidence `registration_ref` must hold.
2. **DTMF:** does Vobiz → LiveKit deliver DTMF (RFC 2833 / SIP INFO) for both directions? If not, PIN falls back to spoken digits with transcript redaction, which is weaker.
3. **Self-demo leads:** should `is_demo` leads appear on the main lead board (filtered by default) or only in a separate demo view?
4. **Cooling-off length:** is 72 hours acceptable for transferring a verified number between accounts, given the risk of a user losing access to their assistant?
5. **Re-recording the benchmark baseline:** may the offline baseline be re-recorded on `integration` now that the engine fixes are merged, or must every gate compare against 79ef884?
