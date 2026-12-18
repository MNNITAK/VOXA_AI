# Changelog

Newest first.

## Unreleased

### Added (W0-4 engine follow-ups)
- engine: `VoiceSession(await_answer=)` with `mark_answered()` / `answered_at`.
  While the phone rings nothing is spoken, heard or timed.
- engine: `VoiceSession(first_message_interruptible=, extra_context=)`,
  `set_pin_capture()`, `add_system_note()`; events `call.answered` and
  `disclosure.completed`.
- engine: STT cost, by audio streamed (`cost.stt`, `stt_audio_s`).
- tools: `ToolConfig.json_schema` and `ToolConfig.connector_tool`. Tool names
  that LLM APIs reject (`calendar.create_event`) are mapped to safe ones.
- briefs: `CallPlan.from_wire()` for workers.

### Changed (W0-4 engine follow-ups)
- prompt: a `# Non-negotiable` section (AI honesty, no invented facts) always
  comes last and cannot be overridden. System notes are part of the system
  message instead of the caller's turns.
- briefs: constructing a `CallPlan` rejects unknown fields. Only non-default
  guards are serialised.
- tools: `get_current_time` answers in the call's time zone (contact, else
  workspace, else `DEFAULT_TIMEZONE`) instead of UTC.
- metrics: `endpoint_ms` runs from the caller's last voiced frame, so it now
  includes the VAD hangover and is larger than before.
- deps: pydantic >= 2.12.

### Fixed (W0-4 engine follow-ups)
- engine: a hangup for silence or maximum duration closes the STT stream and
  emits `session.ended`. The monitor loop used to cancel itself mid-teardown.
- engine: the caller can interrupt a reply that is fully synthesised but still
  playing.
- engine: a backchannel ("haan") while the agent speaks no longer commits a
  turn that cuts the agent off.
- engine: a non-interruptible line could still be interrupted.
- calls: `overrides.variables` was dropped by `launch()`. Precedence is agent,
  contact, per-call, override, and each source is coerced on its own. Inbound
  calls store coerced variables.

### Changed (W0-1 contracts)
- db: **Postgres 16 + pgvector only**; SQLite support removed (`aiosqlite`
  dropped). The default `DATABASE_URL` is now
  `postgresql+asyncpg://voiceos:voiceos@127.0.0.1:5432/voiceos`, the docker
  compose `postgres` service, which now always runs and is published on
  loopback only. **Existing SQLite data is not copied**: `data/voiceos.db` is
  left untouched and unread, and a `DATABASE_URL` pointing at it fails at
  startup.
- db: Alembic is authoritative. `create_all` and the ad-hoc column patching
  are gone. Outside production, startup runs `alembic upgrade head`. In
  production the app refuses to boot unless `alembic_version` is at head
  (`control_plane/db/migrate.py`); run `docker compose run --rm migrate` first.
  A database created before Alembic (tables, no `alembic_version`) is refused
  with a pointer to the stamp-verify procedure, never stamped automatically.
- db: `scripts/db/bootstrap_roles.sql` creates the `voxa_owner` / `voxa_app`
  role split (ARCHITECTURE §16.3).
- docker: the image now contains the migrations. CI builds it and boots it
  against Postgres (`scripts/smoke_image.sh`). The worker has its own
  healthcheck on port 8081.
- scripts: `check_call` reads `DATABASE_URL` instead of the SQLite file.
- db: `models.py` is now the `control_plane/db/models/` package (same names
  re-exported). `workspace_id` has no Python or server default; every insert
  sets it explicitly.
- engine: `core/engine/tools.py` is now a package with one module per builtin
  tool. Behaviour is unchanged.
- api: routers are mounted from `control_plane/api/registry.py`. Every planned
  router of ARCHITECTURE §12 is stubbed and answers 501.
- calls: the legacy `launch()` asks the compliance gate before dialing. The
  W0-1 stub gate allows every call and writes a `compliance_audit` row.
- tests and CI run on Postgres. Each pytest process creates and drops its own
  database (`TEST_DATABASE_URL`, default port 55432) and builds it with
  `alembic upgrade head`. `alembic check` runs as a test.

### Added (W0-1 contracts)
- migrations 0006–0013:
  - 0006: idempotent reconcile of create_all-built schemas.
  - 0007: new columns on existing tables, child `workspace_id`, and the
    `platform` workspace.
  - 0008: jobs, rate limits, system flags and the usage ledger.
  - 0009: briefs and attempts. Scheduled calls and queued campaign contacts
    become draft briefs.
  - 0010: compliance audit, DNC, DND and consent, plus role grants.
  - 0011: events and webhooks.
  - 0012: connectors, tool policy and audit.
  - 0013: pgvector, personal profile, phones, notes, tasks and deferred runs.
- contracts:
  - brief spec and state machine (`core/briefs/contract.py`);
  - `CallPlan` (`core/briefs/plan.py`);
  - `DialPermit` + `AttemptJournal` (`compliance/permit.py`);
  - `can_dial` / `can_transfer` + `ReasonCode` (`compliance/gate.py`);
  - frozen `place_call(permit, plan, journal)` (`services/telephony.py`);
  - `MeteredLLM` and the usage-ledger upsert (`metering/`);
  - `Scope` / `SystemScope` / `platform_read` (`tenancy/`);
  - the connector base (`connectors/base.py`);
  - `EventType` and `emit()` (`events/`);
  - `compile_call_plan` (`briefs/compile.py`);
  - `Clock` (`core/utils/clock.py`);
  - the isolation registry skeleton (`tests/isolation/registry.py`);
  - dashboard nav data (`dashboard/lib/nav.ts`).
- settings: beta access, pools, caps, verification, connector and ops
  variables (ARCHITECTURE §16.2; see `.env.example`).
- `TELEPHONY_BACKEND=fake` refuses real dials. It is always on under pytest.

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
