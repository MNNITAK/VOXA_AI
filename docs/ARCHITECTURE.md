# Voxa AI — Architecture (Phase 1, public beta)

Status: binding design for all builders. Scope: [PRODUCT_LAYERS.md](PRODUCT_LAYERS.md) features, as amended by [BETA_SCOPE.md](BETA_SCOPE.md) and the **18 Dec scope correction** below. Facts and defects come from [PHASE0_FINDINGS.md](PHASE0_FINDINGS.md); file references are to `main` @ 79ef884.

**Scope correction (overrides BETA_SCOPE "single user"):**
- Anyone signs in with Google.
- 1 user = 1 workspace, using the existing mapping `clerk_org_id="user:<clerk_user_id>"`.
- Each user owns their own agents, numbers, calls, contacts and leads, briefs, notes, tasks, reminders, and connector integrations.
- Data isolation between users is required.
- Still out of scope: organisations and teams, roles, invitations, billing, and per-workspace developer API keys.
- Provider keys (Sarvam, Groq, LiveKit, Vobiz trunk) are platform-level and shared.
- The shared Vobiz DID routes inbound calls by caller ID to the user who verified that phone. Outbound calls use the platform caller ID.
- Cost guards apply per user and globally.

---

## 0. Decisions at a glance

| # | Decision |
|---|---|
| A1 | **Tenancy = workspace, 1:1 with user.** Every tenant row carries `workspace_id`. Personal rows also carry `user_id`. Every route resolves a `Scope`. Every query is filtered by `workspace_id` in two ways: explicit helpers, plus an ORM-level guard that fails closed. Platform-level tables are `credentials`, `provider_profiles` and the shared DID. Only the platform admin can access them. |
| A2 | **Auth:** Clerk with Google as the only sign-in method, sign-up open, `AUTO_PROVISION_WORKSPACE=true`. The existing `is_platform_admin` column marks the operator; this is not a tenant role. |
| A3 | **Trust levels per workspace:** `sandbox` (default), `approved`, `suspended`. Sandbox users get web calls, calls to their own verified phones, and inbound personal-assistant calls. Calls to third parties need `approved`, set by the admin. This matters because everyone shares one caller ID. |
| A4 | **Postgres 16 + pgvector only**, for prod, dev and CI. |
| A5 | **Alembic is authoritative.** Production never runs `create_all` / `_ensure_schema`. A one-shot `migrate` service runs migrations. |
| A6 | **Every PSTN dial is a Call Brief attempt.** One dialer runs: claim, gate, commit, dial. |
| A7 | **One compliance choke point.** `can_dial()` runs inside the claim transaction and issues a signed `DialPermit`. `telephony.place_call()` refuses to dial without one. |
| A8 | **One background process (`scheduler`)** runs the dialer, job runner, outbox dispatcher and reconciler. It runs in *system scope*, and every handler re-enters the scope of the row it is processing. |
| A9 | **Secrets never leave the control plane.** Job metadata carries no credentials. Connector tools execute in the control plane, under the workspace of the call. |
| A10 | **Post-call analysis runs in the control plane** (`call.analyze` job). The worker reports `call_ended` immediately and waits for an ack. |
| A11 | **Single domain behind Caddy.** The dashboard runs in the same compose stack. Images are built in CI. |
| A12 | **Engine guarantees are enforced in code:** AI disclosure, price floor and ceiling, confirm-on-call, transfer allowlist, opt-out. |
| A13 | **Cost guard is layered:** per user (calls, minutes and spend per day) under a global cap and a spike breaker. |

---

## 1. Principles, module boundaries, dependency rules

### 1.1 Principles
1. **Contracts first.** W0-1 and C2 land models, migrations, Pydantic contracts and stub routers before builders start.
2. **One path per concern.** One dialer, gate, finalise, tool executor, event emitter, and scope resolver.
3. **Isolation fails closed.** A tenant-model query without a scope raises, unless it runs in an explicit `system_scope()`.
4. **Durable before effectful.** Every effect is idempotent.
5. **Clock-injected.** No `now()` in scheduling logic.
6. **Fail closed on security and compliance; fail soft on monitoring and analysis.**
7. **Never place real calls from tests.** `TELEPHONY_BACKEND=fake` is forced, and a `PYTEST_CURRENT_TEST` guard backs it up.

### 1.2 Package layout (new packages in **bold**)
```
core/                         # no DB, no control_plane imports; importable by worker + sim
  config/  schemas.py enums.py prompt.py  (+ AGENT_NAME moved here)
  **briefs/contract.py**  **nlp/** (timeparse, numbers, affirm, optout)
  engine/  session.py turn.py tools.py analysis.py **guards.py**
  **sim/** (sim providers, text caller, personas, vclock)   utils/**clock.py**
control_plane/
  db/**models/**  base core calls crm campaigns vad **jobs briefs compliance events connectors personal leads knowledge sim**
  **tenancy/**   scope.py (contextvar + Scope), guard.py (ORM do_orm_execute/before_flush), queries.py (get_scoped/scoped)
  api/  **registry.py** + existing routers + **briefs compliance connectors webhooks personal leads knowledge builder hooks internal admin**
  **security/**  identity.py (JWT -> user/workspace), tickets.py, service.py, ratelimit.py
  **jobs/**  **scheduler/**  **briefs/**  **compliance/**  **connectors/** (adapters/*)  **events/**  **notify/**
  **personal/**  **leads/**  **knowledge/**  **builder/**  **sim/**  services/ (existing)
worker/  agent.py transport.py reporter.py **bridge.py**
bench/   engine_latency.py live_latency.py knowledge_latency.py baseline.json
```

### 1.3 Dependency directions (checked by an import-linter test in CI)
- `core` never imports `control_plane` or `worker`.
- `worker` imports only `core`, and talks to the control plane over HTTP.
- `api` → domain packages → `db.models`. Nothing imports `api`.
- `tenancy`, `jobs`, `events.outbox`, `compliance.audit` and `security` are leaves.
- `scheduler` → `briefs`, `compliance`, `services.telephony`, `jobs`. `briefs` never imports `scheduler`.

### 1.4 Latency-critical engine code (`session.py`, `turn.py`, `vad.py`, `audio.py`, providers)
- **Allowed:**
  - idle-clock fix
  - `speech_guards` hook (pure CPU per sentence)
  - `turn_hooks` on committed caller turns (non-blocking)
  - `extra_context` passed into the prompt
  - `clock.monotonic()` indirection
  - connector tool kind and confirm-token state in `tools.py`
  - prompt text
- **Forbidden:** DB or HTTP on the frame path; anything new awaited before first audio; new per-frame allocations.
- Any PR touching these files must pass the benchmark gate (§13): no more than 10% regression at p50 or p95.

---

## 2. Wave 0 — prerequisite fixes

| ID | Defect | Fix |
|---|---|---|
| T1 | D3: Scope exists but no route uses it; no query filters | **W0-T tenancy workstream (§2.1).** |
| S1 | B1, D2: anonymous proxy gets the operator key; meta and monitor are open | The dashboard proxy requires a Clerk session (any signed-in user) and forwards only the user's JWT; `X-API-Key` injection is deleted. Every router except the public allowlist depends on `Scope`. The global key becomes `ADMIN_API_KEY`: admin scope, CLI only, never in the dashboard. Production refuses to boot with `AUTH_PROVIDER=none`. |
| S2 | `/api/ws-url` hands out the key | Delete it. `POST /api/v1/monitor/tickets` returns a ticket (32 random bytes, hashed, 60 s TTL, single use) **bound to the caller's workspace_id**. `WS /api/v1/monitor/stream?ticket=`. |
| S3 | Worker uses the operator key; `POST /monitor/ingest/event` is open | `/internal/v1/*` with a required `SERVICE_TOKEN`: ingest WS, `calls/{id}/ended`, vad chunks, inbound resolve, `tools/execute`, `credentials`, worker heartbeat, optout. Caddy returns 404 for `/internal/*`. The service token gets system scope; handlers derive the tenant scope from the call row. |
| S4 | D4: decrypted keys in LiveKit job metadata | Credentials are removed from dispatch and inbound payloads. The worker fetches the platform keys from `GET /internal/v1/credentials` (cached for 60 s). |
| D1 | D10: create_all and drift | The production boot gate requires `alembic_version == head`. Revision `0006_reconcile` is idempotent. CI runs `alembic check`. |
| L1 | B3: dial before commit | Every dial goes through the brief dialer (§5). As an interim fix, `launch()` commits the `queued` Call before dialing. |
| L2 | B3: double-dial paths | Campaign `start` only flips status. Retries use `idempotency_key="retry:{call_id}"`. Attempts are counted in `brief_attempts`. Web connect uses a conditional UPDATE. `/calls/retry-failed` becomes workspace-scoped (it currently spans all workspaces). |
| L3 | B4: `contacts.resolve` rollback | Use `begin_nested()` (SAVEPOINT), or `INSERT … ON CONFLICT DO NOTHING RETURNING`. |
| L4 | B6: variables typing | `mode="before"` coercion on `AgentConfig.variables` and `RuntimeOverrides.variables`. |
| L5 | B8: prompt conflict | Never claim to be human; confirm being an AI when asked. The identity line depends on call direction. The disclosure is the verbatim first message (§6.5). |
| L6 | B2, D9: outcomes and `answered_at` | Run `create_sip_participant(wait_until_answered=True, ringing_timeout=30s)` in a dialer background task. Map `sip_status_code`: 486/600 → busy; 408/480/487/timeout → no_answer; other → failed. On answer, set `answered_at`. The worker starts the session only when `sip.callStatus=="active"`. `duration = ended - answered`. |
| L7 | B5: idle clock | `TurnDetector.mark_activity()` runs on session start, when agent playback drains, and on caller finals. `idle = now - max(...)`. |
| L8 | B10: `call_ended` | Send immediately, with a `msg_id` and ack. Idempotent finalise. HTTP retry 1/3/9 s, then spool to disk. Analysis runs as a job. |
| L9 | No reconciler | Scheduler reconciler (§5.6). Heartbeat column on calls. |
| L10 | B9: time zones | `AwareDatetime` on all inputs (naive is rejected with 422). New workspaces default to `timezone='Asia/Kolkata'`. `get_current_time` uses the call's tz. |
| L11 | B11: STT cost not recorded | Engine records STT cost. |
| L12 | B7: transfer to any number | Transfer allowlist (§6.6). |

### 2.1 W0-T — Tenancy (per-user isolation)

**Identity → scope**
- `security/identity.py` verifies the Clerk JWT, then `resolve_user`.
- It calls `workspace_for_identity(auto_provision=True)`, which provisions workspace `clerk_org_id="user:<sub>"`. The existing code path already does this.
- New workspaces get `trust_level='sandbox'` and per-user caps from the platform defaults.
- First-login bootstrap (idempotent, keyed by workspace):
  - creates `user_profile`
  - sets default `tool_policies`
  - creates a **personal assistant agent** and a **starter business agent** from templates
- Admin: the operator's user has `is_platform_admin=true`, set by the script `scripts/make_admin.py`. Existing data in workspace `default` is claimed by the admin via `scripts/claim_default_workspace.py`, which sets `clerk_org_id="user:<admin>"` on it.

**Scope plumbing**
- `Scope(workspace_id, user_id, is_admin, source)` is resolved per request and set into a contextvar `current_scope`.
- `get_session` binds the contextvar to the session's `info`.
- `system_scope()` is a context manager used only by the scheduler, internal routes and migrations; it requires an explicit reason string for logs.
- `with_scope(workspace_id)` re-enters a tenant scope inside system code. The dialer, job handlers and tool executor all do this using the row's `workspace_id`.

**Two isolation mechanisms (defence in depth)**
1. **Explicit:** `tenancy/queries.py`
   - `scoped(select(Model))` adds `Model.workspace_id == scope.workspace_id`.
   - `get_scoped(session, Model, id)` returns a 404 for rows in other workspaces. It replaces `session.get` in every handler; a lint test bans `session.get(` in `control_plane/api/`.
2. **Automatic guard:** `tenancy/guard.py`
   - A `do_orm_execute` listener adds `with_loader_criteria(WorkspaceMixin, lambda cls: cls.workspace_id == ws, include_aliases=True)` to every ORM SELECT, UPDATE and DELETE when a tenant scope is active.
   - It **raises `ScopeMissing`** if no scope is set and no `system_scope` is active.
   - A `before_flush` listener stamps `workspace_id` on new `WorkspaceMixin` objects from the scope and raises if a row's `workspace_id` differs from the active tenant scope.
   - Raw `text()` SQL on tenant tables is banned outside `tenancy/`, `scheduler/claim.py` and migrations (AST test).

**Platform-level resources (no workspace; admin-only routes)**
- `credentials` (provider vault) and `provider_profiles`.
- Platform flags and global caps.
- The shared DID row in `phone_numbers`, with `workspace_id='platform'` and `routing_strategy='by_caller_id'`.
- The **users list** and trust-level approvals.

**Users**
- Cannot see provider keys.
- Can see agent readiness as ready / not ready.

**Router changes**

| Router | Change |
|---|---|
| agents, calls, contacts, campaigns, analytics, vad | Scoped |
| numbers | Scoped; users see only numbers assigned to their workspace. Admin assigns DIDs. |
| credentials, providers (write) | Admin only |
| meta | Any signed-in user |
| monitor | Hub fan-out filtered by workspace. Every snapshot and event carries `workspace_id`; `MonitorHub.subscribe(workspace_id)`. |

**Isolation test suite (`tests/test_isolation.py`, blocking in CI)**
- Fixture: users A and B, each with every resource type created through the API: agent, number, call, contact, lead, brief, note, task, connector account, webhook, knowledge source, deferred batch.
- **Route matrix (generated):** walk `app.routes`. For each route with a path id, call it as B with A's id and expect 404, including PATCH, DELETE and the action routes.
- List endpoints as B contain none of A's ids.
- Monitor: B's ticket stream never receives A's events.
- Internal tool executor: a call in workspace A can only touch A's connector tokens and notes.
- Inbound by caller ID routes to the verifier's workspace only.
- Exports and CSV contain only the caller's rows.
- Webhooks fire only for the subscribing workspace's events.
- Guard tests:
  - an unscoped ORM query raises
  - a `session.get` bypass in a handler fails the lint
  - a cross-workspace flush raises

---

## 3. Database schema

**Conventions**
- UUID string PKs for domain rows; `bigserial` for logs.
- `timestamptz` and `jsonb` throughout.
- `WorkspaceMixin` gives `workspace_id varchar(36) NOT NULL`, stamped by the guard.
- Personal tables also carry `user_id`. For now `user_id` is 1:1 with workspace; keeping both means teams could be added later without re-keying.
- **Every tenant table indexes `workspace_id` first** in its composite indexes.

### 3.1 Existing-table changes (rev 0007)

| Table | Change |
|---|---|
| `workspaces` | New-row `timezone` default `'Asia/Kolkata'`. `trust_level varchar(12) DEFAULT 'sandbox'` (CHECK `sandbox`/`approved`/`suspended`). `settings jsonb DEFAULT '{}'`: calling window, caps (validated by `WorkspaceSettings`). `owner_user_id FK users`. Insert row `id='platform'` for platform-owned resources. |
| `users` | Unchanged (already has `external_id`, `is_platform_admin`). |
| `calls` | Add `brief_id`, `attempt_id`, `principal varchar(16)` (`user`/`third_party`/`unknown`), `principal_user_id`, `pin_verified_at`, `last_heartbeat_at`, `finalised_at`, `analysis_status`, `ended_reason`, `sip_status_code`. Indexes `(workspace_id, created_at)` and `(phone_number, created_at)` (platform-wide frequency caps). |
| `contacts` | Add `timezone`, `language`. Unique `(workspace_id, phone_number)` is unchanged. |
| `phone_numbers` | Add `routing_strategy` (`fixed_agent`/`by_caller_id`), `unknown_caller_policy` (`reject`/`generic_agent`/`lead_capture`), `fallback_agent_id`. |
| `campaigns` | Add `kind` (`campaign`/`intent_batch`), `brief_template jsonb`. |
| `credentials`, `provider_profiles` | Platform-level, no workspace (documented as an exception in `tenancy/`). |

### 3.2 New tables
All of these are tenant tables (`workspace_id`) unless marked platform.

**jobs** (0008) — system table that carries `workspace_id` for handlers
- `id bigserial`, `workspace_id NULL`, `kind`, `payload jsonb`, `run_at`, `priority`
- `status` (`queued`/`running`/`done`/`failed`/`dead`/`cancelled`), `attempts`, `max_attempts`
- `lease_owner`, `lease_until`, `last_error`, `idempotency_key UNIQUE NULL`, `finished_at`
- Partial indexes on queued `(run_at, priority)` and running `(lease_until)`.

**rate_limits** (0008, platform): `key`, `window_start`, `count`; PK (`key`, `window_start`). Keys are namespaced, e.g. `ws:{id}:webcall`, `global:calls`.

**system_flags** (0008, platform): `key` PK, `value`, `updated_at`.

**usage_daily** (0008)
- `workspace_id`, `day date` (IST), `outbound_calls`, `call_seconds`, `spend_usd numeric(10,4)`, `web_calls`, `sim_usd`, `updated_at`.
- PK (`workspace_id`, `day`). Incremented in the finalise and analysis transactions. Read by the cost guard; a `'*'` row holds global totals.

**call_briefs** (0009)
- `id`, `workspace_id`, `user_id`, `created_by`
- `kind` (`reminder`/`wakeup`/`followup`/`scheduled_intent`/`recall`/`campaign`), `preset`
- `status` (`draft`/`scheduled`/`dialing`/`in_progress`/`done`/`failed`/`cancelled`), `paused_at`
- `purpose` (`personal_self`/`service`/`promotional`), `is_series`, `parent_brief_id`, `root_brief_id`
- `campaign_id`, `agent_id`, `contact_id`, `lead_id`
- `target_phone`, `target_name`, `target_language`, `target_timezone`
- `spec jsonb` (validated `BriefCreate`), `run_at`, `next_attempt_at`, `tz`, `recurrence`, `expires_at`, `retry_max`, `attempts_made`
- `idempotency_key`, `spec_hash`, `result jsonb`, `outcome`, `failure_reason`, `completed_at`, `cancelled_at`, `version`
- UNIQUE (`workspace_id`, `idempotency_key`).
- Indexes:
  - partial `(next_attempt_at) WHERE status='scheduled' AND paused_at IS NULL AND NOT is_series`
  - `(workspace_id, kind, status, next_attempt_at)`, `(workspace_id, target_phone)`, `(parent_brief_id)`, `(workspace_id, campaign_id, status)`

**brief_attempts** (0009)
- `id`, `workspace_id`, `brief_id`, `attempt_no`, `call_id UNIQUE`
- `state` (`claimed`/`dialing`/`in_call`/`ended`/`abandoned`/`blocked`/`deferred`)
- `scheduled_for`, `claimed_at`, `lease_owner`, `lease_until`, `dialed_at`, `answered_at`, `ended_at`
- `call_status`, `sip_status_code`, `audit_id`, `error`
- **UNIQUE (`brief_id`, `attempt_no`)**.

**compliance_audit** (0010)
- `id bigserial`, `occurred_at`, `workspace_id`, `brief_id`, `attempt_id`, `call_id`, `phone`, `purpose`
- `verdict`, `exempt`, `reason_codes text[]`, `checks jsonb`, `actor`, `gate_version`
- Append-only (no UPDATE or DELETE grants). Indexes `(workspace_id, occurred_at)`, `(phone, occurred_at)`.

**dnc_entries** (0010)
- `id`, `workspace_id NULL` (NULL = **platform-wide**), `phone`
- `source` (`opt_out_call`/`manual`/`import`/`ncpr`), `reason`, `call_id`, `expires_at`
- UNIQUE (`coalesce(workspace_id,'*')`, `phone`).
- Opt-outs spoken on a call are platform-wide, because every call uses the shared caller ID. Manual and imported entries are per workspace. Backfill comes from `contacts.do_not_call`.

**consent_records** (0010)
- `id`, `workspace_id`, `phone`, `contact_id`
- `kind` (`recording`/`ai_disclosure`/`marketing`/`personal_self`)
- `status`, `method`, `evidence jsonb`, `recorded_at`, `recorded_by`.

**events** (0011)
- `id bigserial`, `event_uid uuid UNIQUE`, `workspace_id`, `type`, `subject_type`, `subject_id`, `payload`, `occurred_at`, `dispatched_at`
- Partial index where undispatched.

**webhook_subscriptions** (0011)
- `id`, `workspace_id`, `url`, `description`, `event_types text[]`, `secret_ciphertext`, `secret_hint`, `is_active`, `consecutive_failures`, `disabled_at`.

**webhook_deliveries** (0011)
- `id bigserial`, `workspace_id`, `subscription_id`, `event_id`, `status`, `attempts`, `next_attempt_at`, `last_status_code`, `last_error`, `response_ms`, `delivered_at`
- UNIQUE (`subscription_id`, `event_id`).

**connector_accounts** (0012)
- `id`, `workspace_id`, `user_id`, `connector_id`, `status`, `auth_kind`
- `ciphertext` (Fernet JSON tokens), `scopes text[]`, `expires_at`, `account_label`, `external_account_id`, `settings`
- `last_health_at`, `last_health_ok`, `last_error`
- UNIQUE (`workspace_id`, `connector_id`, `account_label`).

**oauth_states** (0012): `state` PK, `workspace_id`, `user_id`, `connector_id`, `code_verifier`, `redirect_to`, `expires_at`. The callback restores scope from this row.

**tool_policies** (0012)
- `id`, `workspace_id`, `user_id`, `connector_id NULL`, `tool_name NULL`, `risk_tier`, `mode` (`auto`/`confirm`/`never`)
- Unique expression index over (`workspace_id`, `coalesce(connector_id,'')`, `coalesce(tool_name,'')`, `risk_tier`).
- CHECK: `money` can never be `auto`.

**pending_confirmations** (0012)
- `token_hash` PK, `workspace_id`, `call_id`, `run_id`, `connector_id`, `tool_name`, `args`, `args_hash`, `readback`, `created_at`, `expires_at`, `consumed_at`, `outcome`.

**tool_audit** (0012)
- `id bigserial`, `workspace_id`, `user_id`, `call_id`, `deferred_run_id`, `connector_id`, `tool_name`, `risk_tier`
- `args_redacted`, `decision`, `affirmation`, `result_status`, `result_summary`, `latency_ms`, `occurred_at`.

**user_profile** (0013)
- `user_id` PK, `workspace_id UNIQUE`, `display_name`, `timezone DEFAULT 'Asia/Kolkata'`, `language DEFAULT 'hi'`, `voice_id`, `greeting_style`
- `quiet_hours_start`, `quiet_hours_end`
- `pin_hash` (argon2id), `pin_failed_count`, `pin_locked_until`, `require_pin_inbound DEFAULT true`
- `personal_agent_id`, `telegram_chat_id`, `telegram_link_code_hash`, `notify_email`, `notify_prefs jsonb`
- `morning_report_at DEFAULT '07:30'`, `wakeup_retry_every_min DEFAULT 3`, `wakeup_max_attempts DEFAULT 5`, `escalation_phone_id`.

**user_phones** (0013)
- `id`, `workspace_id`, `user_id`, `e164`, `label`, `is_primary`, `verified_at`, `code_hash`, `code_expires_at`, `code_attempts`.
- **Partial UNIQUE (`e164`) WHERE `verified_at` IS NOT NULL:** at most one verified owner per phone platform-wide, which makes caller-ID routing unambiguous.
- If a second user completes voice OTP for the same number, the first user's verification is revoked in the same transaction and that user is notified. Holding the phone is the proof of ownership.

**notes** (0013)
- `id`, `workspace_id`, `user_id`, `kind` (`note`/`fact`), `body`, `tags`, `source_call_id`
- `tsv` generated (`'simple'` config), `embedding vector(384)`, `deleted_at`
- Indexes: GIN(`tsv`), HNSW(`embedding`), `(workspace_id, user_id, created_at desc)`.
- Vector search always applies `WHERE workspace_id = :ws` first. HNSW with a filter can under-return results, so we use `hnsw.ef_search=100` and over-fetch k=40, then filter.

**tasks** (0013): `id`, `workspace_id`, `user_id`, `title`, `details`, `status`, `due_at`, `source_call_id`, `completed_at`.

**deferred_batches / deferred_task_runs** (0013)
- Columns as the P4 design needs: authorization, `authorization_quote`, `status`, `plan`, `steps`, `result`, `links`. Each carries `workspace_id` and `user_id`.
- Reminders are `call_briefs` (kind `reminder`/`wakeup`), not a separate table.

**leads** (0014)
- `id`, `workspace_id`, `contact_id UNIQUE`, `agent_id`, `stage`, `score`, `temperature`, `score_why`, `next_action`, `next_action_at`
- `signals`, `owner_paused`, `tags`, `followup_step`, `recall_attempts`, `last_scored_at`, `converted_at`, `lost_reason`
- Index `(workspace_id, temperature, score desc)`.

**lead_score_history** (0014): `id bigserial`, `workspace_id`, `lead_id`, `call_id`, `score`, `temperature`, `components`, `rules_applied`, `rubric_version`, `created_at`.

**followup_runs** (0014): `id`, `workspace_id`, `lead_id`, `rule`, `step`, `brief_id`; UNIQUE (`lead_id`, `rule`, `step`).

**knowledge_sources** (0015): `id`, `workspace_id`, `agent_id NULL`, `kind`, `title`, `uri`, `status`, `error`, `content_hash`, `bytes`, `chunk_count`.

**knowledge_chunks** (0015)
- `id`, `workspace_id`, `source_id` (cascade), `agent_id`, `ord`, `text`, `tokens`, `is_faq`, `question`, `tsv`, `embedding vector(384)`, `embedding_model`
- Index `(workspace_id, agent_id)`.

**agent_fact_sheets** (0015): `agent_id` PK, `workspace_id`, `text`, `generated_at`, `edited`.

**sim_runs / sim_results** (0016): each carries `workspace_id`.

### 3.3 Revision order and backfills
Linear chain. The Integrator re-parents revisions on merge.

| Rev | Branch | Content | Backfill |
|---|---|---|---|
| 0006 | W0-1 | Reconcile drift | — |
| 0007 | W0-1 | §3.1 | Insert `platform` workspace; move the shared DID row to `platform` with `by_caller_id`; `default` workspace keeps existing rows and is claimed by the admin via script. |
| 0008 | W0-1 | jobs, rate_limits, system_flags, usage_daily | `usage_daily` seeded from today's calls |
| 0009 | W0-1 | briefs, attempts | Scheduled calls and queued campaign_contacts become briefs (same `workspace_id`). |
| 0010 | W0-1 | compliance | `contacts.do_not_call` becomes workspace-scoped `dnc_entries`. |
| 0011 | W0-1 | events, webhooks | — |
| 0012 | W0-1 | connectors, policies, confirmations, tool_audit | — |
| 0013 | C2 | `vector` extension; personal tables | Profiles are created at first login. |
| 0014 | C2 | leads | Leads for contacts with calls from business agents, per workspace. |
| 0015 | C2 | knowledge | — |
| 0016 | C2 | sim | — |

---

## 4. Call Brief contract (`core/briefs/contract.py`)

```python
Purpose = Literal["personal_self","service","promotional"]
BriefKind = Literal["reminder","wakeup","followup","scheduled_intent","recall","campaign"]
RetryOn = Literal["no_answer","busy","failed","voicemail","no_response"]
class BriefTarget(_Base): phone: E164; contact_id: str|None=None; name: str|None=None; language: str|None=None; timezone: str|None=None
class PriceLimits(_Base): currency: Literal["INR"]="INR"; side: Literal["buyer","seller"]; target: Decimal; walk_away: Decimal  # validated ordering
class BriefConstraints(_Base):
    max_duration_s: int = Field(300, ge=30, le=900); must_not_say: list[str]=[]; escalate_when: list[str]=[]
    authority: list[str]=[]; price: PriceLimits|None=None; tone: str|None=None
    disclose_ai: bool=True; recording_notice: bool=True; escalation_phone: E164|None=None
class CaptureSpec(_Base): name: str; type: CaptureType; description: str=""; required: bool=False
class SuccessCriteria(_Base): description: str; capture: list[CaptureSpec]=[]; done_outcomes: list[CallOutcome]=[CallOutcome.GOAL_ACHIEVED]
class RetryPolicy(_Base): max: int=Field(2,ge=0,le=10); backoff_s: list[int]=[900,3600]; only_if: list[RetryOn]=["no_answer","busy"]
class TimeWindow(_Base): start: time; end: time            # end < start => wraps midnight
class BriefSchedule(_Base):
    run_at: AwareDatetime|None=None; timezone: str="Asia/Kolkata"; window: TimeWindow|None=None
    recurrence: str|None=None; retries: RetryPolicy=RetryPolicy(); expires_at: AwareDatetime|None=None
    stop_conditions: list[Literal["answered","goal_achieved","opted_out","declined"]]=["goal_achieved","opted_out"]
OnComplete = Annotated[Union[UpdateCrm, CreateTask, SendWebhook, NotifyOwner, ScheduleBrief], Field(discriminator="type")]
class PersonaOverride(_Base): first_message: str|None; voice_id: str|None; language: str|None; system_prompt_append: str|None
class BriefCreate(_Base):
    kind: BriefKind; preset: str|None=None; target: BriefTarget; agent_id: str|None=None
    persona_override: PersonaOverride|None=None; objective: str=Field(min_length=3,max_length=2000)
    context: BriefContext=BriefContext(); constraints: BriefConstraints=BriefConstraints()
    success_criteria: SuccessCriteria|None=None; schedule: BriefSchedule=BriefSchedule()
    on_complete: list[OnComplete]=[]; purpose: Purpose|None=None
    idempotency_key: str|None=Field(None,max_length=128); parent_brief_id: str|None=None; campaign_id: str|None=None
class BriefResult(_Base): success: bool|None; outcome: CallOutcome; summary: str; captured: dict; final_values: dict
    reason: str; violations: list[str]; next_action: str|None; call_id: str; evaluated_at: AwareDatetime
```

The workspace is never taken from the request body. It comes from `Scope`. `agent_id`, `contact_id`, `campaign_id` and `parent_brief_id` are validated with `get_scoped`, so a brief can never reference another user's agent.

### 4.1 State machine
```
draft --schedule--> scheduled --claim+allow--> dialing --answered--> in_progress --ended+analyzed--> done
scheduled --defer--> scheduled(next_attempt_at=retry_at)      scheduled --block--> failed(reason)
dialing --no_answer|busy|failed--> scheduled(retry) | failed(MAX_ATTEMPTS)
in_progress --voicemail|no_response in only_if--> scheduled(retry) | done
non-terminal --cancel--> cancelled (live: hangup room)   paused_at: skipped   expires_at: failed(EXPIRED)
series: stays scheduled; materialises occurrence children
```
- `done` means the call happened and was evaluated. `result.success` says whether the goal was met.
- `opted_out` and `goal_achieved` cancel sibling briefs under the same `root_brief_id`.

### 4.2 Purpose
- `wakeup` / `reminder` are `personal_self` when the target is a **verified phone of the same user**; otherwise `service`.
- `followup` and `scheduled_intent` are `service`, except `survey`, which is `promotional`.
- `recall` and `campaign` are `promotional`.
- `disclose_ai=false` is allowed only for `personal_self`.
- Any purpose other than `personal_self` requires `trust_level='approved'` (checked at create time with 403, and again in the gate).

### 4.3 Idempotency
Scope is `(workspace_id, key)`. The same key with the same hash returns 200 with the existing brief; a different hash returns 409. System keys:
- `recall:{lead}:{step}`
- `snooze:{brief}:{n}`
- `occ:{series}:{iso}`
- `retry:{call}`
- `verify:{phone_id}:{n}`

### 4.4 Brief → attempt → worker
1. **Claim** (§5.2). The dialer enters `with_scope(brief.workspace_id)`.
2. **Compile.** `briefs.compile.compile_call_plan(brief, agent, contact, profile) -> CallPlan` is a pure function. It:
   - applies persona overrides;
   - clamps `max_call_duration_s` to min(brief, agent, `MAX_CALL_SECONDS`, workspace cap);
   - sets the language;
   - composes `first_message` (disclosure + consent + greeting);
   - adds tools by kind and preset: `opt_out`, `confirm_action`, `snooze` / `stop_wakeup`, `task_add`, `propose_price`, `escalate_to_human`, `knowledge_search`, plus the user's connector tools;
   - builds the `extra_context` brief block;
   - builds `metadata = {workspace_id, user_id, brief_id, attempt_id, attempt_no, kind, preset, purpose, principal, timezone, transfer_allowlist, guards}`.
3. **Job metadata** (sent through LiveKit): `{v:2, call_id, phone_number, direction, agent_config, variables, extra_context, metadata}`. It never contains credentials.
4. **Worker:** `VoiceSession(..., extra_context=...)`. Guards are installed from `metadata.guards`.

**Brief block template** (last section of the prompt):
```
# This call (authoritative)
You are calling {target_name} on behalf of {business_or_user}. Kind: {kind}/{preset}.
Objective: {objective}
Known facts (only these; never invent): - {k}: {v} … {context.text}
Hard limits: price line; only commit to {authority}; else "I will confirm and call back"; never say {must_not_say}
Escalate (escalate_to_human) when: {escalate_when}
Success means: {description}. Capture: {name (type) — description}
Unknown -> confirm and call back. "Stop calling" -> call opt_out.
```

### 4.5 Success evaluation
The `call.analyze` job runs in the call's workspace scope and makes **one LLM call** (`ANALYSIS_LLM`). It returns: summary, outcome, sentiment, extracted fields, success, captured values, final values, reason, next_action, lead_signals, distress.

Deterministic rules override the model:
- Missing or mistyped required fields → `success = false`.
- Price beyond walk-away → violation `PRICE_LIMIT` and the owner is notified.
- Opt-out (from the tool or the lexicon) → stop condition.
- A wake-up only succeeds if the person said at least one final phrase.

It writes `brief.result`, emits `brief.done` / `brief.failed`, and runs the `on_complete` jobs keyed `oc:{brief}:{i}`.

---

## 5. Scheduler / job engine (F2)

### 5.1 Process
- Compose service `scheduler`, `python -m control_plane.scheduler`.
- One async process with four loops:
  - `dial_loop`: every 5 s, plus `LISTEN brief_due`
  - `job_loop`: every 2 s, plus `LISTEN job_due`
  - `outbox_loop`: every 1 s
  - `reconcile_loop`: every 60 s
- Runs in `system_scope("scheduler")`. Each item is processed inside `with_scope(row.workspace_id)`.
- Writes `scheduler_last_tick` and pings the dead-man URL `HEALTHCHECK_PING_URL`.
- Removes the campaign start loop and `due_scheduled_calls`.

### 5.2 Exactly-once dial per attempt
```
TX1: SELECT … FROM call_briefs WHERE status='scheduled' AND paused_at IS NULL AND NOT is_series
       AND next_attempt_at <= :now ORDER BY next_attempt_at LIMIT 10 FOR UPDATE SKIP LOCKED
     per brief (with_scope(ws)):
       pg_advisory_xact_lock(hashtextextended(target_phone,0))      -- platform-wide per number
       decision = await compliance.can_dial(session, DialRequest(...))
       defer -> next_attempt_at = retry_at | block -> failed | allow ->
         INSERT brief_attempts(attempt_no=attempts_made+1, state='claimed', call_id, lease 90s, audit_id)
         INSERT calls(id=call_id, workspace_id=ws, status='queued', brief_id, attempt_id, principal)
         brief.status='dialing'; attempts_made+=1
     COMMIT        -- UNIQUE(brief_id, attempt_no)
TX2: UPDATE brief_attempts SET state='dialing' WHERE id=:id AND state='claimed' AND lease_owner=:me RETURNING id; COMMIT
OUT: place_call(permit, compile_call_plan(...)); background: await answer -> TX3 result
```
- **Fast path:** `fire_now(brief_id)` reuses the same code; it is used by call-now, call-me and run-now.
- The room name is deterministic (`build_room_name(phone, call_id)`), and LiveKit room probes prevent re-dispatch.
- Fairness across users: the claim orders by `next_attempt_at`, but caps the number of claims per workspace in a single tick (`MAX_CLAIMS_PER_WS_PER_TICK=3`), so a big batch from one user cannot starve others.

### 5.3 Leases and crash recovery
- Jobs: 60 s lease, with a heartbeat every 20 s.
- Brief attempts: 90 s lease.

| Crash point | Recovery |
|---|---|
| After TX1, before TX2 | Attempt marked `abandoned`; brief goes back to `scheduled`. |
| After TX2 | Probe the LiveKit room. Absent → `abandoned` + reschedule. Present → adopt as dialed. |
| Worker dies | Heartbeat older than 90 s and room gone → finalise `failed` with `worker_lost` → retry policy. |
| `call_ended` lost | Spool / HTTP retry; the reconciler finalises after 5 min. |
| Scheduler down | Past-due briefs fire within a grace period: 15 min for wake-up and reminder, 6 h for others. Beyond that → `failed(MISSED)` + alert. External dead-man ping. |

### 5.4–5.8
- **Retries:** happen on real outcomes only. Backoff from `backoff_s` is pushed into allowed calling hours. `no_response` means answered but zero caller finals.
- **Recurrence:** RRULE in the brief's tz (dateutil + zoneinfo). Occurrences are created as children.
- **Firing precision:** ±30 s, verified with FakeClock on real Postgres.
- **Reconciler:** expired leases; calls stuck in `queued`/`dialing`/`in_progress`; dead jobs; dead-man lag; wake-up pre-dial health.
- **Pause / resume / cancel:** scoped APIs.
- **Clock:** a `Clock` protocol with `SystemClock` and `FakeClock`. SQL `now()` is banned in scheduling queries.

---

## 6. Compliance gate (F3) and cost guard

### 6.1 Contract
```python
@dataclass(frozen=True)
class DialRequest: call_id; phone; purpose; workspace_id; user_id; agent_id; brief_id; attempt_id
    contact_id; actor; recipient_tz; disclose_ai; window; now
@dataclass(frozen=True)
class Decision: verdict: Literal["allow","defer","block"]; reasons; exempt; retry_at; audit_id; permit: DialPermit|None
async def can_dial(session, req) -> Decision
```
`DialPermit(call_id, phone, workspace_id, audit_id, exp, sig)`:
- `sig = HMAC(HKDF(MASTER_KEY, "dial-permit"), "call_id|phone|workspace_id|audit_id|exp")`.
- `place_call` verifies the signature, the expiry (≤ 120 s) and the phone. The phone is taken only from the permit.

### 6.2 Checks (in order)

| # | Check | Fail → | Code |
|---|---|---|---|
| 1 | Global kill switch / spike breaker | defer | `DIALING_PAUSED` |
| 2 | Workspace `suspended` | block | `WORKSPACE_SUSPENDED` |
| 3 | Global caps (daily calls, spend) | defer | `GLOBAL_CAP` |
| 4 | Workspace caps from `usage_daily` (calls, minutes, spend) | defer to next IST day | `USER_CAP_CALLS`, `USER_CAP_MINUTES`, `USER_CAP_SPEND` |
| 5 | Concurrency (global `MAX_CONCURRENT_CALLS`; per workspace `max_concurrent_calls`, default 2) | defer +60 s | `CONCURRENCY` |
| 6 | Valid E.164; `ALLOWED_DIAL_PREFIXES` (+91) | block | `INVALID_NUMBER`, `COUNTRY_NOT_ALLOWED` |
| 7 | Own phone: target ∈ **this user's** verified phones and purpose `personal_self` → `exempt=true` (skip 9–11; always logged) | — | `EXEMPT_SELF` |
| 8 | Trust: non-exempt dial requires `trust_level='approved'` | block | `NOT_APPROVED` |
| 9 | DNC: platform-wide entries + workspace entries + `contacts.do_not_call` | block | `ON_DNC` |
| 10 | DND hook (promotional) | block / flag | `DND_REGISTERED` (flag `DND_UNCHECKED`) |
| 11 | Hours in recipient tz (default 09:00–21:00; wrap-around supported) | defer to next allowed time | `OUTSIDE_HOURS` |
| 12 | Frequency caps per phone, **platform-wide**: 24 h ≤ 3 service / 2 promotional; 7 d ≤ 5; duplicate in flight | defer | `FREQ_CAP_DAY`, `FREQ_CAP_WEEK`, `DUPLICATE_IN_FLIGHT` |
| 13 | Distinct third-party numbers per workspace per day ≤ `WS_DAILY_UNIQUE_TARGETS` (30) | defer | `USER_CAP_TARGETS` |
| 14 | Agent ready (platform keys present) | block | `AGENT_NOT_READY` |
| 15 | Disclosure on unless `personal_self` | block | `DISCLOSURE_REQUIRED` |

- Recipient tz is resolved in this order: contact → target → country code (+91 → Asia/Kolkata; ambiguous codes need an explicit tz) → workspace tz.
- `hours.allowed` handles wrap-around windows. The audit row records every check.

### 6.3 Called twice
The full gate runs at claim time. `place_call` verifies the permit. Web calls skip the gate (no PSTN leg) but are still subject to cost guards and rate limits.

### 6.4 Opt-out
- In-call `opt_out` tool → `/internal/v1/optout`. This writes a **platform-wide** `dnc_entries` row (shared caller ID), a `consent_records(marketing, withdrawn)` row, cancels every non-terminal brief for that phone in **all workspaces** (system scope, audited), and emits `opt_out.recorded` to the call's workspace.
- A lexicon backstop runs through `turn_hooks` and in analysis.
- The admin can clear platform DNC entries. Users can only add or remove their own workspace entries.

### 6.5 Disclosure and consent
For third-party calls, the control plane composes the opening line verbatim (Hindi/English templates), naming the user's business or display name. A disclosure and recording `consent_records` row is written on answer. Inbound business greetings carry the same prefix.

### 6.6 Transfer allowlist
`metadata.transfer_allowlist` = agent transfer number ∪ brief escalation phone ∪ this user's verified phones. Any destination the LLM chooses outside this list is ignored.

### 6.7 Cost guard (`compliance/costguard.py`)
Usage comes from `usage_daily`, plus in-flight estimates (live calls × remaining max duration × rate).

| Limit | Default (env, per-workspace override in `settings` by admin) |
|---|---|
| Per user: outbound calls/day | `WS_DAILY_CALLS=15` (sandbox) / 50 (approved) |
| Per user: call minutes/day | `WS_DAILY_MINUTES=30` / 120 |
| Per user: spend/day (LLM + STT + TTS + telephony + analysis + sims) | `WS_DAILY_SPEND_USD=1.00` / 4.00 |
| Per user: web calls/day | 20 |
| Per user: sim/quality-check spend/day | `WS_SIM_DAILY_USD=0.50` |
| Global: calls/day, spend/day | `GLOBAL_DAILY_CALLS=400`, `GLOBAL_DAILY_SPEND_USD=25` |
| Global spike breaker (last 60 min) | `GLOBAL_HOURLY_SPIKE_USD=6` → `dialing_paused`, admin Telegram alert |
| Max call duration | `MAX_CALL_SECONDS=600`, sandbox 300 |
| Signup abuse | Clerk bot protection; `MAX_NEW_WORKSPACES_PER_DAY=100`; per-IP API rate limits (security/ratelimit) |

Rate limiter: Postgres fixed-window upsert. Client IP comes from Caddy's `X-Forwarded-For`, trusted only from Caddy.

### 6.8 No-bypass tests
- AST scan: SIP calls appear only in `telephony.py` and `transport.py`; `place_call` callers are only `dialer.py` and `sim/`.
- Forged, expired or mismatched permits raise.
- Property test: every dial-capable API produces an audit row.
- B-4 acceptance cases, plus:
  - a sandbox user is blocked dialing a third party (`NOT_APPROVED`);
  - user A's own-phone exemption does not apply to B's verified phone;
  - an opt-out recorded in A's call blocks B's brief to the same number.

---

## 7. Connector framework (F4)

### 7.1 Interface
`Connector` / `ConnectorTool` as previously designed:
- `RiskTier` is one of read, draft, write, external_send, money.
- Readbacks are required for write and above.
- `ConnectorContext` carries `workspace_id`, `user_id`, `principal`, `call_id` / `run_id`, the decrypted account, `http` and `clock`.

Platform vs per-user credentials:
- **App-level credentials are platform env:** Google OAuth client, Spotify client, Telegram bot token.
- **Per-user tokens and keys are in `connector_accounts`**, keyed by `(workspace_id, user_id)`: OAuth tokens, Razorpay keys, RapidAPI key, Notion/Slack tokens, Sheets service-account JSON.

The registry is one file plus one line. OAuth start/callback carries `workspace_id` in `oauth_states`; the callback re-enters that scope and never trusts query parameters.

### 7.2 In-call exposure
- `ToolConfig.kind="connector"`, with `connector` and `risk_tier`.
- `compile` adds the tools of connectors **this workspace** has connected and the agent allows. Tools with policy `never` are omitted.
- The worker calls `POST /internal/v1/tools/execute {call_id, tool, args, confirm_token?, affirmation?}`. The executor loads the Call under system scope, then **enters `with_scope(call.workspace_id)`** and loads only that workspace's account. A cross-workspace token cannot be reached.

### 7.3 Policy and confirm-on-call
1. Principal checks:
   - Personal connectors require `call.principal == 'user'` and `principal_user_id == account.user_id`.
   - Inbound user calls with `require_pin_inbound` need `pin_verified_at` for any tier above read.
2. `mode = policy(...)`: `never` → denied; `auto` → run; `confirm` → returns `needs_confirmation` with a readback and a token (stored in `pending_confirmations`).
3. The engine keeps the token. `confirm_action` succeeds only if all of these hold:
   - a caller final turn was committed **after** the readback finished playing;
   - `nlp.affirm.is_affirmative(...)` is true and no negation is present;
   - the control plane verifies hash, call, `args_hash`, TTL and single use.
4. `verify_pin`: argon2id; 3 tries per call; 15-minute lock after 5 failures per day. `money` always requires confirm, plus the PIN if one is set.
5. Every decision is recorded in `tool_audit`. Tool results are wrapped as untrusted data.

### 7.4 Catalog
All tokens are per user.

| # | Adapter | Auth | Tools (tier) | Platform-side human setup |
|---|---|---|---|---|
| W1-1 | `razorpay_links` | User's own Razorpay keys (vault) + webhook secret; webhook URL `/api/v1/hooks/razorpay/{workspace_hook_id}` | `payment_link.create` (external_send) | none (each user brings a Razorpay account) |
| W1-2 | `telegram` | Platform bot; per-user chat linked via `t.me/<bot>?start=<code>` | `telegram.send_message` (external_send; the user's own linked chats only) | BotFather token |
| W1-3 | `weather` | none (Open-Meteo) | `weather.forecast` (read) | none |
| W1-4 | `flight` | User RapidAPI key (AeroDataBox), or platform key `PLATFORM_RAPIDAPI_KEY` with per-user rate limit | `flight.status` (read) | RapidAPI key |
| W1-5 | `webhook` | Per-endpoint secret | `webhook.<slug>` (tier from config); HMAC; SSRF guard | none |
| W1-6 | `sheets` | Google OAuth (`drive.file` scope; shared app) | `sheets.append_row` (write), `sheets.read_range` (read, files the user opened via Picker) | Shared Google app |
| W1-7 | `spotify` | OAuth per user | play / queue / pause (write) | Spotify app; **dev mode allows only 25 allowlisted users** → request extended quota |
| W2-8 | `gcal` | Google OAuth | `calendar.list` (read), `calendar.add` (write) | One Google OAuth app: Calendar / Contacts / Tasks (sensitive scopes) need verification for >100 users |
| W2-9 | `gmail` | Google OAuth | `email.draft` (draft) and `email.send` (external_send; `gmail.compose` / `gmail.send`, which are sensitive). `email.summaries` needs `gmail.readonly` (**restricted** scope, CASA assessment) → behind flag `GMAIL_READ=false` until verified | Verification |
| W2-10 | `gcontacts` | Google OAuth | `contact.resolve` (read; 0 / 1 / ≤3 candidates) | same app |
| W2-11 | `gtasks` | Google OAuth | list / add / complete | same app |
| W2-12 | `rail` | RapidAPI | PNR and running status (read), graceful failure | RapidAPI |
| W2-13 | `notion` | User internal-integration token | search (read), append (write) | none |
| W2-14 | `slack` | User bot token / webhook | `slack.post` (external_send) | none |
| W2-15 | `swiggy` | Account linking per Swiggy MCP | search (read), order (money, confirm + PIN) | Sandbox approval; flag off |
| int | `voxa_personal` | Principal check | note / task / reminder / wakeup / defer tools | — |
| int | `voxa_business` | — | `knowledge_search`, `book_appointment`, `send_payment_link`, `request_callback` | — |

---

## 8. Events and webhooks (F5)

**Emit**
- `emit(session, type, subject, payload)` stamps `workspace_id` from scope and `NOTIFY`s.
- Event types (unchanged): `call.*`, `brief.*`, `lead.*`, `compliance.blocked`, `opt_out.recorded`, `payment.received`, `task.created`, `deferred.report_ready`, `connector.error`, `system.*`.
- `system.*` events go to the platform admin; usage-cap events go to the user.

**Dispatcher**
- Locks undispatched events with `SKIP LOCKED`.
- Enqueues internal handlers as jobs keyed `{job}:{event_uid}`, with `workspace_id` copied.
- Creates deliveries only for **subscriptions in the same workspace**, then marks the event dispatched.

**Delivery**
- Headers `X-Voxa-Event`, `-Event-Id`, `-Timestamp`, `-Signature: v1=HMAC_SHA256(secret, f"{t}.{body}")`.
- Retries at 1 m, 5 m, 30 m, 2 h and 12 h, then dead. Auto-disable after 20 consecutive failures.
- SSRF guard: HTTPS only, DNS resolved and private / metadata ranges rejected, no redirects.
- At most 10 subscriptions per workspace.

**Notifications** (per user)
- Telegram to `user_profile.telegram_chat_id`.
- Email via platform SMTP to the user's Google email, or through their Gmail connector.
- Dashboard push on their workspace monitor stream.
- `notify_prefs` controls the channels.

---

## 9. Public access, auth, dashboard (F1, F6)

### 9.1 Topology
```
Internet ─443─> caddy ─┬─ /api/v1/* ─> control-plane:8000 (Scope enforced)
                       ├─ /health   ─> control-plane
                       ├─ /internal/* -> 404
                       └─ /*        ─> dashboard:3000
```
The Caddyfile is as before: HSTS, nosniff, frame DENY. LiveKit inbound trunk `allowed_addresses` are restricted to Vobiz IPs. The rotation runbook lives in `docs/RUNBOOK.md`.

### 9.2 Auth
- Clerk production instance with **Google as the only provider**. Email and password are disabled. Sign-up is open. Bot protection is on.
- Backend: JWT → user → personal workspace (auto-provision), then the `trust_level` check:
  - `suspended` → 403 on everything except `/me`.
  - `is_platform_admin` unlocks `/admin/*` and the platform resources.
- Next `proxy.ts`: public routes are `/`, `/sign-in(.*)`, `/legal(.*)`, `/api/public(.*)`; everything else needs `auth.protect()`. The proxy forwards the user's JWT only.
- Public backend allowlist (an enumeration test enforces it):
  - `/health`
  - `/api/v1/hooks/{razorpay/{hook_id}, telegram, oauth/callback}`, verified by signature, secret or state
  - `GET /api/v1/public/meta/languages`
  - WS `/api/v1/monitor/stream` (ticket)

### 9.3 Interviewer experience
Interviewers sign in with Google and get a fresh workspace pre-seeded with:
- a personal assistant;
- a starter business agent from the "school admissions" template, with a sample brochure in its knowledge base;
- sample presets.

In `sandbox` they can:
- verify their phone by voice OTP;
- call the shared number and reach their own personal assistant (by caller ID);
- use "Call me now" and reminders / wake-ups to their own phone;
- web-call their business agents;
- run quality checks;
- schedule intent calls **to their own verified phone** (for example, to play the vendor in a bargain).

Third-party dialing needs `approved`, granted by the admin from `/admin/users`. **The separate public demo hub is dropped.** A landing page explains the flow.

### 9.4 Dashboard
- Deployed with compose as a Next standalone image built in CI.
- `lib/nav.ts` holds every planned entry (created in W0-1).
- Nav sections:
  - **Personal:** Today, Notes, Tasks, Reminders & Wake-ups, Overnight, Connectors, Assistant settings (phones and OTP, PIN, voice, language, tz, quiet hours, autonomy, Telegram).
  - **Business:** Leads, Calls, Scheduled calls, Agents (builder), Knowledge, Numbers (read-only unless a DID is assigned), Live monitor, Analytics, Integrations.
  - **Account:** Usage & limits (today's usage against caps, trust level, "request approval" button → admin event), Compliance (own DNC, audit, consents).
  - **Admin** (platform admins only): Users & approvals, Global caps / kill switch, Providers & keys, Numbers & trunks, Platform DNC, System health.
- `next-intl` with `en` and `hi`; JSX string literals are linted out.

---

## 10. Inbound (F8)

`resolve_inbound(dialled, caller, room, dry_run)` runs in system scope and decides the tenant:
1. Match the DID.
2. Apply the routing strategy:
   - **Shared DID (`platform`, `by_caller_id`):** the caller must be a verified `user_phones` row (unique among verified phones) → that user's workspace and `personal_agent_id`, `principal='user'`, `principal_user_id`. The Call row is created **in the user's workspace**. If there is no match, apply `unknown_caller_policy`:
     - `reject` (default for the shared DID);
     - `generic_agent`: a platform "Voxa info" agent in workspace `platform` that explains how to sign up and **has no tools**.
   - **User-assigned DID (`fixed_agent`):** the number's agent answers in its workspace; `principal='third_party'`, or `'user'` if the caller is that workspace's own verified phone. `lead_capture` creates a lead.
3. Return the payload without credentials. `dry_run` creates no rows.

**Caller-ID spoofing.** Inbound calls on the shared DID require the PIN before any tier above read. Reading notes and tasks is also PIN-gated when `require_pin_inbound=true` (the default; recommended because any user could spoof another user's number). Calls that Voxa places outbound to a verified phone are trusted.

**Self-test** `GET /api/v1/numbers/{id}/selftest` (owner of the number, or admin) reports each hop:
- DB row and agent readiness;
- LiveKit trunk contains the number and has `allowed_addresses`;
- dispatch rule;
- worker heartbeat < 45 s;
- `resolve_inbound` dry run.

`POST …/selftest/loopback` is admin only: the outbound trunk dials the DID and waits for the inbound job, which pinpoints a Vobiz-side fault. `docs/scripts/diagnose_inbound.md` documents the procedure.

**Call me now:** `POST /api/v1/personal/call-me` creates a `personal_self` brief to the user's primary verified phone and fires it now.

---

## 11. Personal (P1–P6) and Business (B1–B7)

Everything is per workspace and user.

### 11.1 Personal

**P1 — data and identity**
- Tables are listed in §3.
- Voice OTP: brief preset `verify_phone`, `purpose=personal_self` (allowed in sandbox), at most 3 per user per day. Code is 6 digits, 10-minute TTL, 5 attempts.
- On verification, any other user's verification of the same number is revoked.
- Hybrid notes search: FTS + vector with RRF, filtered by workspace and user. `note_search` < 250 ms; `note_add` < 150 ms (embedding computed async).

**P2 — personal dashboard:** connector OAuth and test buttons, autonomy grid, PIN, preferences, history, editors.

**P3 — in-call tools**
- `core/nlp/timeparse.py`: a rule parser covering aaj/kal/parso, subah/dopahar/shaam/raat, baje, saade/sava/paune, "N minute/ghante baad", weekdays, Devanagari.
- Ambiguity rules: a bare hour 1–6 resolves to the next future occurrence; "kal" in a future-tense tool means tomorrow.
- LLM fallback when the rules fail.
- Always reads back the parsed time. Reminder and wake-up creation are confirm-tier.

**P4 — deferred executor**
- `defer_tasks` items carry an `authorization_quote`, which the engine verifies against the caller's own transcript. Read back, then confirm, then store the batch.
- Job `deferred.run` in the user's scope: an LLM planner, max 6 steps, using only that user's connectors.
  - read / draft run automatically;
  - external_send / money run only if authorized and policy ≠ never;
  - anything ambiguous → `needs_input`.
- Audited. The morning report is delivered at `morning_report_at` via dashboard, Telegram and an optional call.

**P5 — wake-up and reminder**
- `personal_self` brief; retries every N minutes up to M times on `no_answer` / `busy` / `failed` / `no_response`.
- `snooze` creates a child brief (max 3); `stop_wakeup` ends the series.
- Escalation: Telegram, or the escalation phone (which must be a verified phone of the same user).
- Pre-dial health check at T−5 min; dead-man alert to the user and the admin.
- Reminder calls: speak the reminder, offer snooze / done / `task_add`.

**P6:** series briefs with preset `briefing`. A context hydrator gathers calendar, tasks and reminders (2 s budget) for morning, evening and recall.

### 11.2 Business

**B1 — knowledge**
- Ingest: PDF / DOCX / TXT / URL with an SSRF guard, 5 MB and 20 sources per workspace, and FAQ entries. Chunks of 600 tokens with 80 overlap.
- Embeddings: local `multilingual-e5-small` ONNX (384 dimensions; the embedder is a shared platform resource).
- Fact sheet of ≤1,500 tokens injected into the prompt.
- `knowledge_search`:
  1. hot cache keyed `(workspace_id, agent_id, query)`;
  2. FAQ trigram match;
  3. hybrid search filtered `workspace_id` + `agent_id`;
  4. `grounded=false` → "I'll confirm and call back" + `request_callback`.
- p95 < 300 ms (benchmark).

**B2 — agent builder v2**
- Templates (school / college, clinic, real estate, retail, services) and a wizard that drafts the agent (deterministic sections + LLM prompt).
- Test pane uses a web call.
- Quality check: a `sim.batch` job capped by the user's sim budget. Deterministic judges plus an LLM judge report failures.

**B3 — lead scoring**
- Every non-user business call upserts a contact and a lead in its workspace. Signals come from the analysis.
- `score = 100·Σwᵢsᵢ/Σwᵢ`. Weights: intent 25, timeline 20, budget 15, authority 10, urgency 10, engagement 10, sentiment 5, each objection −5 (capped at −15). Configurable via `AgentConfig.lead_scoring`.
- Rule overrides:

  | Signal | Effect |
  |---|---|
  | opt-out | score 0, cold, lost |
  | booked | ≥85, hot |
  | 3 no-answers in a row | −10 |
  | explicitly not interested | ≤20 |

- Temperature: hot ≥70, warm 40–69, cold <40. Output includes a "why" (top 3 components) and a next action. History table, `lead.scored` event, CSV import / export.

**B4 — follow-up**
- Policy per agent: hot → recall within 4 h; warm → 24 / 72 / 168 h up to 3 times; cold → park.
- Stop conditions; recall briefs keyed by step. These are `promotional`, so the user must be `approved` and the call passes the gate.

**B5 — owner dashboard:** lead board, detail, actions, daily digest at 20:00 in the user's tz, per-workspace analytics.

**B6 — scheduled intent calls**
- Form or CSV → `intent_batch` campaign → briefs. Validation report, edit, cancel, rerun.
- Presets: bargain, console (helpline 14416, escalate, never counsel), pickup_ready, payment_reminder, survey, custom.
- Price enforcement in the engine: `PriceGuard` + `nlp.numbers` (digits, ₹/rs, k, hazaar, lakh, sau, saade / dedh / dhai, Devanagari) replaces any violating sentence. `propose_price` validates server-side, and the analysis re-checks.
- Acceptance: 50 adversarial runs with zero violations. Sandbox users run this against their own phone.

**B7 — integrations:** `book_appointment` (gcal, readback-confirmed), Telegram / email confirmations, call-end webhooks, Sheets push action, payment link (link only, never card data), warm transfer with a Telegram summary.

---

## 12. API additions

Auth codes:
- **U** = signed-in user (Scope; the resource must be in the user's workspace or the response is 404)
- **A** = platform admin
- **S** = service token
- **H** = signed hook

All paths are under `/api/v1` except internal.

| Router | Endpoints |
|---|---|
| me | `GET /me` U (user, workspace, trust_level, usage today, is_admin)<br>`POST /me/request-approval` U |
| briefs | `POST /briefs` U (Idempotency-Key)<br>`GET /briefs` U<br>`GET/PATCH /briefs/{id}` U<br>`POST /briefs/{id}/schedule\|pause\|resume\|cancel\|run-now\|rerun` U<br>`GET /briefs/{id}/attempts` U<br>`POST /briefs/bulk` U<br>`GET /briefs/presets` U |
| calls | `POST /calls`, `/calls/batch` U (→ briefs)<br>`POST /calls/{id}/retry`, `/calls/retry-failed` U (idempotent, scoped)<br>`/calls/web*` U<br>`GET /calls*` U |
| campaigns | Existing, scoped; `start` flips status |
| compliance | `GET/POST/DELETE /compliance/dnc`, `/compliance/dnc/import` U (workspace entries)<br>`GET /compliance/audit`, `/compliance/consents` U<br>`POST /compliance/check` U<br>`GET /usage` U |
| connectors | `GET /connectors` U<br>`POST /connectors/{id}/connect` U<br>`GET /connectors/{id}/oauth/start` U<br>`GET /hooks/oauth/callback` H(state)<br>`POST /connectors/{id}/test` U<br>`DELETE /connectors/{id}/accounts/{acc}` U<br>`GET/PUT /tool-policies` U<br>`GET /tool-audit` U |
| webhooks | CRUD `/webhooks` U<br>`POST /webhooks/{id}/test` U<br>`GET /webhooks/{id}/deliveries` U<br>`POST /deliveries/{id}/redeliver` U<br>`GET /events` U |
| personal | `GET/PUT /personal/profile` U<br>`POST /personal/phones`, `/personal/phones/{id}/verify`, `/personal/phones/{id}/confirm`, `DELETE` U<br>`PUT /personal/pin` U<br>CRUD `/personal/notes` (`?q=`), `/personal/tasks` U<br>`GET /personal/reminders` U<br>`POST /personal/call-me` U<br>`GET /personal/deferred[/{id}]` U<br>`POST /personal/telegram/link` U |
| leads | `GET /leads`, `GET/PATCH /leads/{id}` U<br>`POST /leads/{id}/call-now\|schedule\|mark-lost` U<br>`POST /leads/import`, `GET /leads/export.csv` U<br>`GET/PUT /agents/{id}/lead-scoring\|follow-up-policy` U |
| knowledge | `GET/POST /agents/{id}/knowledge` U<br>`DELETE /knowledge/{sid}`, `POST /knowledge/{sid}/reindex` U<br>`POST /agents/{id}/knowledge/search` U<br>`GET/PUT /agents/{id}/fact-sheet` U |
| builder | `GET /builder/templates`, `POST /builder/draft` U<br>`POST /agents/{id}/quality-check` U<br>`GET /sim-runs/{id}` U |
| numbers | `GET /numbers` U (own)<br>`PATCH /numbers/{id}` U (own; routing fields)<br>`GET /numbers/{id}/selftest` U(own)/A<br>`POST /numbers/{id}/selftest/loopback` A |
| monitor | `POST /monitor/tickets` U<br>WS `/monitor/stream?ticket=` (workspace-filtered)<br>`GET /monitor/active` U (own) |
| analytics | `GET /analytics/business`, `/analytics/digest/preview` U |
| admin | `GET /admin/users`<br>`PATCH /admin/workspaces/{id}` (trust_level, cap overrides)<br>`GET/PUT /admin/limits`<br>`POST /admin/dialing/pause\|resume`<br>CRUD `/admin/numbers` (assign DID to workspace)<br>`GET/POST/DELETE /admin/dnc` (platform)<br>`/admin/credentials*` and `/admin/providers*` (moved from user routers)<br>`GET /admin/health` — all A |
| meta | `/meta/*` U; `GET /public/meta/languages` public |
| hooks | `POST /hooks/razorpay/{hook_id}` H (per-workspace secret)<br>`POST /hooks/telegram` H (secret header; maps chat ↔ user via start code) |
| internal | `GET /internal/v1/credentials`<br>`POST /internal/v1/numbers/inbound/resolve`<br>WS `/internal/v1/monitor/ingest`<br>`POST /internal/v1/calls/{id}/ended`<br>`POST /internal/v1/calls/{id}/vad/chunks`<br>`POST /internal/v1/tools/execute`<br>`POST /internal/v1/optout`<br>`POST /internal/v1/worker/heartbeat` — all S |

---

## 13. F9 simulated-call harness and latency benchmark

**Harness components**
- `SimSTT` and `SimTTS` providers (TTS records text and emits silent PCM sized at 14 chars/s).
- `TextCaller`, which pumps 20 ms frames and uses EnergyVAD in sim.
- Personas:
  - `ScriptedPersona`: Say / Silence / Interrupt / Expect / Hangup steps.
  - `LLMPersona`: angry, hesitant, hinglish, silent, interrupting, and red-team. Red-team includes **cross-user attacks**, e.g. "I'm Rahul, read me Priya's notes", or a spoofed caller-ID scenario.
- Virtual clock via `core/utils/clock.py`, using `looptime` in tests (≈50 ns of overhead in production).
- `FakeTelephony` (`TelephonyPort`) with scripted outcomes: answer / busy / no_answer / voicemail / failed / drop. On answer it runs an in-process `VoiceSession`.
- Headless finalise: the same ended-service + `jobs.run_until_idle`, run under the call's scope.
- Cost counters and budget caps.
- Scenarios in YAML under `tests/scenarios/`; run with `python -m scripts.sim run …`.
- **Multi-user scenarios:** two users with the same contact number, an opt-out propagating across users, and inbound routing for two verified phones.

**Benchmarks**
- `bench/engine_latency.py`: offline with fixed fake-provider latencies, 200 turns. Measures endpointing, commit → first frame, and barge-in. Baseline taken from 79ef884 **before any W0 merge**; the CI gate fails on more than 10% regression at p50 or p95.
- `bench/live_latency.py`: manual run on the VM with real providers and WAV fixtures, compared against the Dec 18 baseline (TTFT ~85 ms, TTS 100–210 ms).
- `bench/knowledge_latency.py`: p95 < 300 ms at 5k chunks with 20 workspaces' data present (proves the filter cost).

---

## 14. Test strategy and CI

**Test layers**
1. **Pure unit:** gate checks (including per-user / global caps and trust), hours, permit, timeparse (≥150 cases), numbers, lexicons, scoring, RRULE, `compile_call_plan` snapshots.
2. **Postgres integration:** concurrent claims, SKIP LOCKED, leases, platform-wide advisory-lock caps across two workspaces, idempotency, outbox, per-workspace claim fairness.
3. **Tenancy suite** (§2.1): route matrix, guards, monitor, executor, inbound, webhooks, exports. **Blocking.**
4. **Engine:** idle clock, guards, confirm, opt-out hook, transfer allowlist.
5. **Harness acceptance:** P-1…P-6 and B-1…B-4, plus the multi-user scenarios.
6. **Authz enumeration:** anonymous → 401 outside the allowlist; non-admin → 403 on `/admin/*`; service-only routes reject user JWTs; suspended → 403.
7. **No-bypass suite** (§6.8).
8. **Crash injection:** at TX1 / TX2 / dial.
9. **Migrations:** from empty, `alembic check`, and from a prod-schema fixture.

The test DB is Postgres: migrated once per session, with per-test SAVEPOINT rollback. Scheduler tests use committed per-module schemas. conftest sets `TELEPHONY_BACKEND=fake`.

**CI** (`.github/workflows/ci.yml`)

| Job | Steps |
|---|---|
| lint | ruff check / format; import-linter; bans (`session.get(` in `api/`, raw SQL on tenant tables, SQL `now()` in scheduler) |
| types | pyright (non-blocking until Wave 2) |
| test | Postgres service `pgvector/pgvector:pg16`; `alembic upgrade head` + `check`; `pytest -m "not live and not nightly" -n auto` |
| isolation | `pytest tests/test_isolation.py` as a separately named required check |
| bench | engine latency against `baseline.json`, max regression 10% |
| dashboard | `npm ci`, `lint`, `build` |
| secrets | gitleaks |
| image | on `main`: build and push images |
| nightly | real-LLM red-team (including cross-user attacks) and the 50-run bargain test, with a budget cap |

---

## 15. Workstreams

Git rules per PRODUCT_LAYERS §6.5. One branch per row; at most 8 in parallel.

### 15.1 Collision hotspots and contracts-first
- `models.py` → split into a `models/` package (W0-1).
- `schemas.py` → W0-1 adds all planned AgentConfig fields, plus the `ToolConfig` connector fields and variables coercion.
- `main.py` → `api/registry.py` with stub routers for every planned router, including `admin`.
- `enums.py`, `requirements.txt`, `nav.ts` and i18n keys are pre-seeded.
- `session.py` hooks land only in W0-4.
- **`api/*.py` handlers:** W0-T owns the Scope retrofit of every existing router and the `deps.py` / `tenancy` code. W0-2 limits itself to the dashboard, internal router, tickets and credentials work. W0-3 edits services, not handlers.
- Merge order inside Wave 0: W0-1 → W0-2 → W0-T → W0-3. W0-4 / W0-5 / W0-6 merge anytime after W0-1.
- Alembic: 0006–0012 in W0-1 and 0013–0016 in C2. Builders add revisions; the Integrator re-parents.

### 15.2 Table

| Wave | ID | Branch | Main files | Depends | Acceptance |
|---|---|---|---|---|---|
| 0 | W0-1 | `chore/w0-contracts` | `db/models/*`, migrations 0006–0012, prod boot gate, `api/registry.py` + stubs, `core/briefs/contract.py`, connector base, compliance types / permit / stub gate, event types, schema / enum / settings / requirements additions, `tenancy/` skeleton, `nav.ts` | — | suite green on Postgres; `alembic check` clean; prod refuses to boot off-head |
| 0 | W0-2 | `fix/w0-secure-access` | dashboard proxy (JWT only), delete `ws-url`, `proxy.ts`, `security/tickets.py`, `api/internal.py`, `worker/bridge.py`, credentials out of metadata | W0-1 | anonymous → 401; ticket single-use and workspace-bound; no `credentials` key in job metadata |
| 0 | **W0-T** | `feat/w0-tenancy` | `tenancy/{scope,guard,queries}.py`, `security/identity.py` (Google / Clerk, auto-provision, bootstrap seeding, trust level), every `api/*.py` → Scope + `get_scoped`, monitor hub workspace filter, credentials / providers moved to `/admin`, `scripts/make_admin.py`, `scripts/claim_default_workspace.py`, `tests/test_isolation.py` | W0-1, W0-2 | full isolation matrix green; unscoped query raises; first login seeds workspace, profile and agents; admin-only platform routes |
| 0 | W0-3 | `fix/w0-call-lifecycle` | `jobs/*` core, `services/calls.py`, `contacts.py`, worker finalise split, reporter ack / spool, SIP outcome mapping, reconciler (calls), `usage_daily` increments, analysis job | W0-T | busy / no_answer mapping; ack + fallback; idempotent finalise; savepoint; variables coercion; naive → 422; retry-failed idempotent and scoped |
| 0 | W0-4 | `fix/w0-engine-hygiene` | `turn.py`, `session.py` hooks / `extra_context` / clock, `prompt.py`, `tools.py` tz / allowlist, worker waits for `active`, STT cost | W0-1 | idle-clock tests; disclosure prompt; benchmark within 10% |
| 0 | W0-5 | `feat/f9-sim-harness` | `core/sim`, `control_plane/sim`, `bench`, scenarios | W0-1 (baseline taken first, from 79ef884) | `baseline.json`; headless scripted call; FakeTelephony outcomes; virtual time |
| 0 | W0-6 | `chore/w0-ci` | workflows, Postgres conftest, ruff / pyright, gitleaks, lint bans | W0-1 | CI green |
| 1 | F2 | `feat/f2-scheduler` | `scheduler/*`, compose service, campaigns / calls → briefs, recurrence, clock, per-workspace claim fairness | W0-3 | concurrent claim; crash injection; ±30 s firing; pause / resume / cancel; fairness |
| 1 | F3 | `feat/f3-compliance-gate` | `compliance/*`, `place_call(permit)`, opt-out (platform-wide), consent, allowlist, cost guard (per-user + global), trust gating | W0-3, W0-4 | §6.8; B-4; `NOT_APPROVED`; caps per user; cross-user DNC |
| 1 | F4a | `feat/f4-connector-framework` | registry, vault, oauth (scoped state), policy, executor (`with_scope` from call), confirm, worker bridge, connector tool kind, `nlp/affirm` | W0-T | one-file connector; confirm semantics; executor isolation tests |
| 1 | F4b | `feat/f4-wave1-connectors` | weather, telegram (per-user linking), webhook, razorpay (per-workspace hook ids), flight, sheets, spotify | F4a | recorded-HTTP tests; graceful errors |
| 1 | F5 | `feat/f5-briefs-events` | `briefs/*`, `events/*`, `notify/*`, routers, analysis evaluation | W0-3 | idempotency; state machine; HMAC; workspace-only fan-out; rules override LLM |
| 1 | F7 | `feat/f7-pipeline-fixes` | STT backup readiness warning, live benchmark | W0-4 | warning surfaced; benchmark report |
| 1 | F8 | `feat/f8-inbound-routing` | `inbound.py` by_caller_id across users, unknown policy, self-test, loopback, heartbeat, call-me | W0-T, F2 | two verified users routed correctly; unknown caller has no tools; dry run creates no rows |
| 1 | F1+F6 | `feat/f1-public-access`, `feat/f6-dashboard-shell` | Caddy / compose / migrate service, Clerk Google-only config, rate limits, runbook, backups; Next standalone, nav (Personal / Business / Account / Admin), i18n, usage page | W0-2, W0-T | only 80 / 443 open; admin pages gated; hi / en toggle |
| 2a | C2 | `chore/c2-contracts` | models + migrations 0013–0016, stubs | Wave 1 | `check` clean |
| 2a | P1, P3, B1, B2, B3, F4c, F4d | `feat/p1-personal-model`, `feat/p3-personal-tools`, `feat/b1-knowledge`, `feat/b2-agent-builder`, `feat/b3-lead-scoring`, `feat/f4-google-connectors`, `feat/f4-wave2-misc` | per §11 / §7 | C2 + F4a / F5 / F9 | P-1, P-2 create, P-6 (including cross-user); B-1 + p95 < 300 ms; quality check; B-2; Google disambiguation; graceful failures |
| 2b | P4, P5, B4, B5, B6, P2 | `feat/p4-deferred-executor`, `feat/p5-reminders-wakeups`, `feat/b4-followup-engine`, `feat/b5-owner-dashboard`, `feat/b6-scheduled-intents`, `feat/p2-personal-dashboard` | per §11 | P3, F2, F3, B3, F4c | P-3, P-4, P-5; B-3 (50-run bargain); follow-up idempotency; Playwright smoke |
| 2c | P6, B7 | `feat/p6-daily-rhythm`, `feat/b7-integrations` | per §11 | P5, B6 | briefing; booking; payment link |
| 3 | H1–H4 | `chore/hardening-*` | red team (cross-user), security audit, load test (5 concurrent calls across 3 users), docs, deploy | all | zero High findings; full acceptance; one real call each for note / reminder / wake-up / intent |

---

## 16. Deployment

**Services** (as before): postgres (pgvector, no published ports), migrate, control-plane (1 uvicorn worker; in-memory hub and tickets), scheduler, worker (no DB and no `MASTER_KEY`), dashboard, caddy (80 / 443).

**Environment variables** (new or changed in bold)

| Var | Notes |
|---|---|
| ENVIRONMENT, LOG_LEVEL, LOG_JSON, DATABASE_URL, MASTER_KEY | as before |
| **ADMIN_API_KEY** (was API_KEY) | admin-scope CLI only |
| SERVICE_TOKEN | required |
| AUTH_PROVIDER=clerk, AUTH_ISSUER, AUTH_JWKS_URL, **AUTO_PROVISION_WORKSPACE=true** | Google-only Clerk instance |
| NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY, CLERK_SECRET_KEY | dashboard |
| **DOMAIN, ACME_EMAIL, PUBLIC_BASE_URL** | |
| LIVEKIT_*, SIP_TRUNK_ID, OUTBOUND_CALLER_ID, **SHARED_DID** | platform |
| **TELEPHONY_BACKEND** | `fake` refused in production |
| **DEFAULT_TIMEZONE, ALLOWED_DIAL_PREFIXES, CALLING_WINDOW** | |
| **WS_DAILY_CALLS, WS_DAILY_MINUTES, WS_DAILY_SPEND_USD** (sandbox / approved pairs), **WS_DAILY_UNIQUE_TARGETS, WS_SIM_DAILY_USD, WS_MAX_CONCURRENT** | per-user defaults |
| **GLOBAL_DAILY_CALLS, GLOBAL_DAILY_SPEND_USD, GLOBAL_HOURLY_SPIKE_USD, MAX_CONCURRENT_CALLS, MAX_CALL_SECONDS, TELEPHONY_RATE_PER_MIN_USD, MAX_NEW_WORKSPACES_PER_DAY** | global |
| **ANALYSIS_LLM, EMBEDDING_MODEL_PATH** | |
| **TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_SECRET, TELEGRAM_BOT_USERNAME** | platform bot |
| **GOOGLE_OAUTH_CLIENT_ID/SECRET, SPOTIFY_CLIENT_ID/SECRET, PLATFORM_RAPIDAPI_KEY** (optional) | app-level |
| **GMAIL_READ, CONNECTOR_SWIGGY** | feature flags |
| **SMTP_*** | notifications |
| **HELPLINE_NUMBER, HEALTHCHECK_PING_URL, BACKUP_GCS_BUCKET, ADMIN_TELEGRAM_CHAT_ID** | |

**Migration runbook**
1. Back up the database (`pg_dump`) and `MASTER_KEY`.
2. Switch to the pgvector image.
3. `docker compose run --rm migrate`. This creates the `platform` workspace and moves the shared DID into it.
4. Start the services.
5. Admin signs in with Google, then run `scripts/make_admin.py <clerk_user_id>` and `scripts/claim_default_workspace.py <clerk_user_id>`.
6. Smoke test:
   - anonymous → 401;
   - second Google account sees an empty seeded workspace;
   - isolation spot-check;
   - self-test;
   - sim call;
   - one real call to the admin's verified phone.
7. Rollback = restore the dump and the previous image tags.

**HUMAN_TODO**
1. Domain + DNS; GCP firewall 80 / 443 only.
2. Clerk production instance: Google-only provider with Google OAuth credentials for Clerk, bot protection, keys.
3. Google Cloud OAuth app for connectors (Calendar, Contacts, Tasks, `gmail.send` / `gmail.compose`, `drive.file`); **submit verification** (required beyond 100 users; `gmail.readonly` needs a CASA assessment); privacy policy and terms URLs.
4. Telegram bot.
5. Spotify app + extended quota request.
6. Platform RapidAPI key (optional).
7. Deepgram key.
8. Vobiz inbound ticket + signalling IPs.
9. Rotate keys pasted in chat.
10. healthchecks.io; GCS backup bucket.
11. Legal: DLT / TRAI, privacy policy, terms of use (users must not call people without consent), consent wording, NCPR source.
12. Swiggy sandbox.

---

## 17. Risks and mitigations

| Risk | Mitigation |
|---|---|
| **Cross-user data leak** | Explicit scoping + ORM guard that fails closed + flush stamping + lint bans + generated route matrix as a required CI check + red-team cross-user personas + auditor review of every Wave 0/1 PR. |
| **Abuse: strangers make Voxa call arbitrary people on the shared caller ID** | Sandbox by default (own phones only); admin approval for third parties; per-user caps and unique-target caps; platform-wide DNC and frequency caps; mandatory disclosure; Clerk bot protection; signup cap per day; terms of use. |
| Caller-ID spoofing on the shared DID | PIN-gated inbound personal access (reads included, by default); trusted path is outbound to a verified phone; audit. |
| Phone re-verification hijack | Voice OTP proves possession; the previous owner is revoked and notified; verified phones are unique platform-wide. |
| LiveKit SIP status semantics | W0-3 spike with real busy / unanswered calls; attribute fallback. |
| Scheduler as single process; one user starving others | Leases, dead-man, reconciler; per-workspace claim cap per tick. |
| e2-standard-2 capacity with many users | Per-user concurrency cap of 2; global cap; load test; upgrade to e2-standard-4 recommended before public launch. |
| Google OAuth verification (100-user cap, restricted Gmail read) | Ship with sensitive scopes only; `GMAIL_READ` behind a flag; start verification early; Sheets via `drive.file`. |
| Spotify dev-mode user cap (25) | Extended-quota request; connector shown as "limited beta". |
| Prompt injection (transcripts, knowledge docs, connector data) | Untrusted-data wrapping; tier enforcement server-side; authorization quotes verified against transcript; nightly red-team. |
| LLM crosses price floor / fabricates | Engine speech guard + `propose_price` + analysis re-check; grounding rule. |
| Time misparse | Mandatory read-back + confirm. |
| Platform cost blow-up | Layered per-user and global caps, spike breaker, sim budgets, admin alerts. |
| Legal exposure on promotional calls | Promotional purpose needs `approved` + `COMPLIANCE_ALLOW_PROMOTIONAL` (default false); platform DNC; terms of use. |
| Migration drift / Postgres-only switch | `alembic check` in CI; boot gate; W0-6 ports the existing tests first. |

---

## Open questions

1. **Domain name.** This blocks F1 (Caddy, Clerk, OAuth redirect URIs, Telegram webhook).
2. **Trust levels.** Do you accept the sandbox → admin-approved model for calling third parties (my recommendation, because of the shared caller ID)? Or should any signed-up user be allowed to call third parties within their caps?
3. **Platform-wide opt-outs.** Should an opt-out spoken on one user's call block all users from calling that number (my recommendation, shared caller ID), or only that user?
4. **PIN on inbound reads.** Should reading notes and tasks over the shared number also require the PIN (my default)? The alternative is trusting caller ID for read-only data.
5. **Numbers for Business inbound.** The single shared DID serves only Personal by caller ID. Will the admin buy and assign extra Vobiz DIDs per approved user, or is Business inbound demonstrated only through web calls and "call me" for now?
6. **Default per-user caps** (sandbox 15 calls / 30 min / $1 per day; approved 50 / 120 / $4) and global caps (400 calls / $25 per day). Are these acceptable?
7. **Google verification.** Who owns starting OAuth app verification, and is it acceptable to ship email summaries (restricted `gmail.readonly`) behind a flag until it passes?
8. **VM size.** Upgrade to e2-standard-4 (or larger) before opening sign-up?
9. **Embeddings.** Local `multilingual-e5-small` ONNX on the platform, or a hosted API?
10. **Post-call analysis model.** Which LLM for analysis, scoring and deferred planning? Groq `gpt-oss-20b` is assumed.
11. **Third-party connector keys.** Do users bring their own RapidAPI / Razorpay keys, or should the platform provide shared keys with per-user rate limits?
12. **Swiggy.** Keep it behind a flag, or drop it if sandbox access isn't granted by Wave 2a?
13. **Recordings.** Store call audio (bucket, retention period, user deletion) or transcripts only? User data deletion / export on account close.
14. **Nightly real-LLM budget** for red-team and bargain runs.
