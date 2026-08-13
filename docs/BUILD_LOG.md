# Build log — SaaS productization

A running record of every change made while turning the self-hosted platform into
a multi-tenant service, kept because the work is reviewed and committed as one
piece at the end rather than per step.

**Two rules held throughout:**

1. **Nothing is removed.** Every change is additive. Where something moves, it is
   re-parented, not rewritten.
2. **The existing test suite is the gate.** It must be green after every step,
   with no edits to existing tests. It started at 84 passing.

Milestone plan: **A** tenancy/auth → **B** credits + number inventory →
**C** RAG → **D** two panels → **E** public funnel → *gateway integration
deferred to its own later milestone*.

---

## Milestone A — Tenancy & identity

### A1 · Postgres + Alembic baseline — ✅ done

Tests: **85 passed** (84 original untouched, 1 added). Verified against live
PostgreSQL 16.14.

The README claimed pointing `DATABASE_URL` at Postgres needed "no code change."
That was wrong in three ways, each of which would have failed on the *first*
Postgres boot — precisely when production data is being migrated.

| File | Change | Why |
|---|---|---|
| `requirements.txt` | added `asyncpg>=0.30`, `alembic>=1.14` | only `aiosqlite` was present, so `postgresql+asyncpg://` failed at import |
| `control_plane/db/session.py` | `_scalar_default()` takes an optional `dialect` | it rendered `DEFAULT 1` for booleans; Postgres types the column `BOOLEAN` and rejects an integer literal outright |
| `control_plane/db/session.py` | seed INSERT binds `is_active` instead of inlining `1` | same boolean/integer mismatch in `_seed_default_workspace` |
| `docker-compose.yml` | added profile-gated `postgres` service | uses `pgvector/pgvector:pg16` — identical to plain Postgres for normal use, but already carries the extension Milestone C needs |
| `docker-compose.yml` | `DATABASE_URL` now overridable, SQLite default preserved | `docker compose up` behaves exactly as before |
| `migrations/`, `alembic.ini` | new — async template, baseline `fa07fe268cf6` | `env.py` reads the URL from app settings so migrations cannot drift from where the app points |
| `tests/test_core.py` | added `test_boolean_column_default_renders_per_dialect` | locks the fix in without needing a live server |

**SQLite output is byte-identical to before** — still `DEFAULT 1`. Only
non-SQLite dialects get `TRUE`/`FALSE`, so no existing self-hosted database sees
different DDL.

**Alembic coexists rather than taking over.** `create_all` + `_ensure_schema()`
keep handling additive changes, so `docker compose up` still just works. Alembic
is reserved for what they cannot express: renames, type narrowing, backfills, and
the pgvector indexes Milestone C needs. Documented in `migrations/env.py`.

Proof the bugs were real, not theoretical — run against the live server:

```
ERROR:  column "is_active" is of type boolean but expression is of type integer
HINT:  You will need to rewrite or cast the expression.
```

And after dropping the column and re-booting, `_ensure_schema` restored it
correctly as `boolean | not null | true`.

| Verification | Result |
|---|---|
| `init_db()` on live Postgres | 9 tables, workspace seeded, `is_active = True` |
| old literal-`1` INSERT | fails exactly as predicted |
| `_ensure_schema` ADD COLUMN on a real boolean | `DEFAULT TRUE`, column restored |
| `alembic upgrade head` — clean Postgres | applies, **zero drift** |
| `alembic upgrade head` — clean SQLite | applies, **zero drift** |
| full suite (SQLite) | 85 passed |

The baseline applying to *both* backends with no drift is the important one: the
migration is genuinely dialect-portable, not SQLite-shaped.

#### Note on test strategy

Tests stay on SQLite by design — `tests/test_api.py:19` sets `DATABASE_URL`
before import. That is correct: fast, no external dependency, no Docker needed to
run the suite. Postgres compatibility is instead locked in by the new dialect
test, which needs no server.

---

### A2 · users table, clerk_org_id, JWT stub adapter — ✅ done

Tests: **105 passed** (85 carried forward untouched, 20 added). Schema verified on
SQLite and live Postgres.

**Default behaviour is unchanged.** `AUTH_PROVIDER` defaults to `none`, so a
self-hosted install has no user identity and keeps authenticating with the
workspace API key exactly as before. Identity is opt-in.

| File | Change |
|---|---|
| `control_plane/db/models.py` | new `User` table; `Workspace.clerk_org_id` (nullable, indexed) |
| `core/config/settings.py` | `auth_provider`, `auth_issuer`, `auth_jwks_url`, `auth_audience`; `auth_mode` property |
| `control_plane/auth/base.py` | new — `AuthProvider` contract, `AuthIdentity`, `AuthError` |
| `control_plane/auth/stub.py` | new — unsigned-token provider for development |
| `control_plane/auth/clerk.py` | new — JWKS-based JWT verification |
| `control_plane/auth/__init__.py` | new — provider factory from settings |
| `control_plane/db/session.py` | `_stamp_alembic_head()` after `create_all` |
| `requirements.txt` | `pyjwt[crypto]>=2.9` declared explicitly |
| `migrations/versions/a2f124b82612_*.py` | new — users table + `clerk_org_id` |
| `tests/test_auth.py` | new — 20 tests |

#### Design decisions worth knowing

**Membership is not stored.** `User` holds no organisation column. Which org a
person belongs to arrives in the request token, because that is the only copy
that cannot be stale — a cached membership row that disagrees with the provider
fails in the dangerous direction, letting access outlive its revocation.

**`is_platform_admin` is a column, not a token claim.** Revoking platform-staff
access takes effect immediately rather than at the next token refresh.

**Identity-off is `None`, not a null-object provider.** Routes must be able to
distinguish "identity is disabled, fall back to the API key" from "identity is on
and this caller failed it". Collapsing them would let a misconfiguration read as
a successful anonymous sign-in.

**Two fail-closed guards.** `AUTH_PROVIDER=stub` degrades to `none` in
production (it accepts unsigned tokens, so it is a total authentication bypass),
and `clerk` with no issuer configured disables identity rather than accepting
everything. Both log loudly.

**Nothing above the adapter is Clerk-specific** beyond claim names, so another
OIDC provider is a settings change.

#### The `create_all` / Alembic collision

`create_all` and Alembic describe the same schema by two routes, so a database
built by the former and handed to `alembic upgrade head` would try to create
tables that already exist. `_stamp_alembic_head()` closes it: the schema
`create_all` just produced *is* head, so recording that makes a later upgrade a
no-op. It only ever writes when no version is present, so an operator part-way
through a migration is never overwritten.

Verified: after `init_db()`, `alembic current` reports head and `upgrade head` is
a clean no-op.

#### On testing the JWT verifier

The Clerk provider is tested against a **locally generated RSA key**, not mocked,
so signature verification, expiry, issuer checks and algorithm pinning are
genuinely exercised without a provider account. Only the JWKS HTTP fetch is
stubbed.

Both algorithm-confusion attacks are covered:

- `alg: none` — an unsigned token asking to be trusted
- `alg: HS256` signed with the **public key as the HMAC secret** — signing keys
  are public, so a verifier that honours the token's own `alg` can be forged
  against. This token is assembled by hand, because PyJWT refuses to *encode*
  it — a guard on its side that does nothing to protect a permissive verifier.

Also covered: an unknown key id triggers at most one JWKS refetch. Without that
cooldown, a stream of tokens carrying a bogus `kid` turns this service into a
request amplifier against the identity provider, and being rate-limited there
would break real sign-ins.
### A3 · three principals alongside `require_api_key` — ✅ done

Tests: **133 passed** (105 carried forward untouched, 28 added).

**Nothing is wired to a route yet, and that is the intended end state for A3.**
This step builds the principal and proves it; A4 migrates routers onto it one at
a time. `require_api_key` is untouched and still guards every router, so the
dashboard, the worker and every existing deployment behave exactly as before.
Finding #1 below therefore stays open — the lock is cut, the doors are not yet
fitted.

| File | Change |
|---|---|
| `control_plane/api/deps.py` | new `TenantScope`, `resolve_scope`, `require_platform_admin`, `require_service_token`, `Scope`/`AdminScope` aliases |
| `control_plane/crypto.py` | new `hash_api_key` |
| `core/config/settings.py` | `service_token` |
| `control_plane/services/users.py` | new — `resolve_user`, `workspace_for_org` |
| `tests/test_scope.py` | new — 28 tests |

No migration: `Workspace.api_key_hash` has existed since the baseline. A3 is the
first code to read it.

#### Design decisions worth knowing

**Resolution is ordered by specificity, and the order is a security property.**
Identity → workspace key → global key → open. Identity comes first so that once
a customer signs in, a stray `API_KEY` in an environment variable cannot
silently widen their scope to the operator's workspace. Tested directly.

**`TenantScope` is frozen.** A handler cannot widen its own scope part-way
through a request.

**Scope records *how* it was decided,** not just which workspace — `identity`,
`workspace_key`, `global_key`, `unauthenticated`. "Which tenant" and "on what
basis" are different questions, and the second is the one an audit log needs.

**Platform admin is its own dependency, not a flag inside a tenant handler.** A
route either filters by workspace or it does not, and that stays visible in its
signature. Conflating the two is how an admin bypass becomes a tenant bypass.

**Unmapped organisations are refused, never defaulted.** A signed-in customer
whose org has no workspace gets 403. Falling back to the default workspace would
land every new signup inside the one holding existing customer data. The single
exception is a platform admin, who legitimately has no org and relies on the
admin dependency for cross-tenant reads.

**Token rejections do not say why.** "Expired" vs "bad signature" vs "wrong
issuer" helps someone probing the setup and helps a legitimate client not at all
— it can only re-authenticate either way.

**Keys are hashed with unsalted SHA-256, deliberately.** These are long random
tokens, not passwords, so there is no dictionary to defend against, and an
unsalted digest is what makes the indexed `WHERE api_key_hash = …` lookup
possible. The alternative is bcrypt-comparing against every workspace row on
every request.

**`service_token` falls back to `api_key` while unset,** because that is what
the worker sends today and A3 must not break it. A5 introduces the dedicated
token and moves the worker across; the test already locks in that once a
dedicated token exists, the tenant-facing key stops working on internal routes.

#### Known gaps, carried into A4

- **No route consumes `Scope`.** Every handler still queries unfiltered.
- **Nothing issues a workspace API key.** `api_key_hash` can only be populated
  by hand or by a seed script — there is no endpoint, so workspace-key auth is
  reachable in tests and by an operator, not yet by a customer.
- **`Credential` is global, not per-tenant.** No `WorkspaceMixin`, and
  `provider` is `unique=True` across the whole table, so one Deepgram key serves
  every workspace. Scoping it needs a composite `(workspace_id, provider)`
  constraint and a backfill — a migration, not a query filter. New finding #7.

### A4 · scoped repository layer, router by router — pending
### A5 · service token, then close the monitor auth hole — pending
### A6 · cross-tenant test matrix — pending
### A7 · UTC timestamps + `simulate_call` help text — pending

---

## Open findings not yet addressed

Carried forward so they are not lost between milestones.

| # | Finding | Where | Planned fix |
|---|---|---|---|
| 1 | **No tenant isolation.** ~~`deps.py` has one global API key and returns no principal~~ — A3 added the principal and `api_key_hash` is now read. Still open: no handler passes `workspace_id`, so everything lands in the default workspace. | `control_plane/api/deps.py`, `db/models.py:98` | ~~A3~~, A4, A6 |
| 2 | **Monitor router has no auth.** Mounted without `dependencies=_protected`. `/monitor/active` streams live transcripts; `/monitor/ingest/event` is writable. | `control_plane/main.py:108` | A5 |
| 3 | **Naive UTC timestamps.** Serialized without `Z`/offset, so browsers parse them as local — a call 3 minutes old rendered as "5h ago" (the IST offset). | serialization boundary | A7 |
| 4 | `simulate_call --agent-id` help says "name" but the value goes straight into the FK column; a name crashes with `IntegrityError`. | `scripts/simulate_call.py` | A7 |
| 5 | **Nothing polls `due_scheduled_calls()`.** Scheduled calls and campaign retries are stored and selectable but never fire. | `control_plane/services/calls.py:402` | Milestone F |
| 6 | Seeded demo agents are not ready — their TTS chains pin ElevenLabs/Cartesia/Sarvam/Azure, and only Deepgram + Rumik TTS are configured. Not a bug; chains need swapping. | agent configs | operator action |
| 7 | **The credential vault is global.** `Credential` has no `workspace_id` and `provider` is `unique=True` table-wide, so every workspace shares one key per provider. Blocks per-tenant credentials, and A4 will hit it mid-flight. Needs a composite `(workspace_id, provider)` constraint plus a backfill. | `db/models.py:187-197` | A4 (design first) |
| 8 | **No way to issue a workspace API key.** A3 can authenticate one, but `api_key_hash`/`api_key_hint` are only settable by hand or seed — no endpoint, so customers cannot obtain the credential that scopes them. | `control_plane/api/` | A4 |
