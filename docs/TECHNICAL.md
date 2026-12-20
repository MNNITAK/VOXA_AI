# Voxa: technical overview

For developers. The product page is the [README](../README.md).

A self-hosted AI phone agent that answers your calls **and keeps the CRM** —
the orchestration layer a product like Vapi sells, running on your own
infrastructure with your own provider accounts.

Pick what your business does, answer five questions, point a phone number at it.
Every call becomes a contact with the details captured for you.

---

## What this is

Three processes and a shared kernel:

```
                   ┌──────────────────────────────────────────┐
                   │  dashboard/     Next.js control hub       │
                   │  contacts · calls · agents · numbers      │
                   └───────────────────┬──────────────────────┘
                                       │ REST + WebSocket
                   ┌───────────────────▼──────────────────────┐
                   │  control_plane/  FastAPI                  │
                   │  CRM · encrypted vault · call records     │
                   └───────────────────┬──────────────────────┘
                                       │ dispatch (out) / resolve (in)
                   ┌───────────────────▼──────────────────────┐
                   │  worker/         voice agent worker       │
                   │  LiveKit media bridge → our engine        │
                   └───────────────────┬──────────────────────┘
                                       │
                   ┌───────────────────▼──────────────────────┐
                   │  core/           the shared kernel        │
                   │  engine · providers · config · telemetry  │
                   └──────────────────────────────────────────┘
```

**The conversation loop is ours.** LiveKit carries audio (WebRTC and SIP) and
nothing else. Turn detection, barge-in, provider failover, context management
and instrumentation are all written here, not delegated to an agent framework —
which is what makes sub-400 ms response latency and per-stage cost attribution
possible at all.

---

## Quick start

```bash
# 1. Install
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. Configure
cp .env.example .env
python -m scripts.generate_key        # writes MASTER_KEY

# 3. Load demo agents and sample history (optional)
python -m scripts.seed

# 4. Run the control plane
uvicorn control_plane.main:app --reload --port 8000

# 5. Run the dashboard (separate terminal)
cd dashboard && npm install && npm run dev
```

Open <http://localhost:3000>, add at least one STT, one TTS and one LLM key on
the Credentials page, then create your first agent from a template.

### To take real calls

```bash
# LiveKit credentials in .env (free at https://cloud.livekit.io), then:

# Outbound — dial out from your own number
python -m scripts.sip_trunk create --address sip.carrier.com \
    --username USER --password PASS --number +14155551234

# Inbound — answer calls to your number
python -m scripts.sip_trunk inbound --numbers +14155551234 \
    --allowed-addresses 203.0.113.10

# Then start the worker
python -m worker.agent start
```

Works with any carrier — Twilio, Telnyx, Plivo, Vonage, Exotel, Vobiz or
self-hosted. See [`docs/TELEPHONY.md`](TELEPHONY.md).

---

## Features

### 1. Inbound calling — the AI receptionist

A caller dials your number. LiveKit's dispatch rule spawns a worker, which asks
the control plane who should answer, and the agent picks up.

- **Number → agent routing.** Each DID maps to exactly one agent. Multiple
  numbers, multiple agents, one deployment.
- **Private room per caller.** Two simultaneous callers never land in the same
  conversation.
- **Unroutable numbers are refused, not improvised.** A number with no agent
  assigned drops the call rather than answering with an arbitrary agent —
  answering would leak one customer's agent to another customer's caller.
- **Callers are recognised.** Caller ID resolves to an existing contact, and
  their known details reach the prompt, so a returning caller can be greeted by
  name with no configuration.

Setup surfaces the two ways this fails silently: a trunk with no dispatch rule
(caller hears one ring, then nothing) and a number with no agent. Both are shown
on the Numbers page rather than left to the logs.

### 2. The CRM

Every call has a subject. Contacts are identified by
`(workspace, phone number)` — the only key a phone system actually has at the
moment a call arrives.

| | |
|---|---|
| **Contacts** | Name, email, company, tags, stage, notes, custom fields, do-not-call |
| **Timeline** | Every call with this person — transcript, outcome, sentiment, captured facts — newest first |
| **Pipeline** | `new → contacted → qualified → booked → won`, advanced automatically from call outcomes |
| **Suppression** | A do-not-call contact is refused *before* dialling, not after |
| **Follow-ups** | The post-call analysis writes a next action onto the contact |

Contacts build themselves. There is nothing to import — the first time someone
calls you, or you call them, the record appears. Existing call history is
backfilled on first boot.

Two rules the write path holds, both learned the hard way in systems like this:

1. **A guess never overwrites a known value.** A caller who mumbles their name
   on call three does not clobber the spelling they gave on call one.
2. **Resolution is idempotent under concurrency.** Two calls from the same
   number can land at once; the unique-constraint race is handled rather than
   surfaced as a 500.

### 3. Capture fields — the CRM shapes itself around the agent

This is the part that makes the CRM *personalised* rather than generic.

An agent declares what it should learn:

```python
capture_fields = [
    {"name": "patient_name",     "type": "string",  "maps_to": "name"},
    {"name": "reason_for_visit", "type": "enum",
     "options": ["checkup", "cleaning", "pain", "emergency"]},
    {"name": "preferred_date",   "type": "date"},
    {"name": "is_new_patient",   "type": "boolean"},
]
```

Those become the CRM's columns. Post-call analysis is asked for exactly those
keys, the result is **coerced to those types**, and the values land on the
contact:

| Model returned | Stored |
|---|---|
| `"  Priya Sharma "` | `"Priya Sharma"` |
| `"Cleaning"` | `"cleaning"` (matched to the enum) |
| `"9:30"` | `"09:30"` |
| `"yes"` | `true` |
| `"not-an-email"` | *dropped* |
| `"favourite_colour"` | *dropped — not requested* |

A value that cannot be coerced is discarded rather than stored wrong. A blank
field in a CRM is recoverable; a plausible-looking wrong one is not.

Types: `string`, `number`, `boolean`, `date`, `time`, `datetime`, `email`,
`phone`, `enum`. Fields with `maps_to` promote to first-class contact
attributes, so a dental agent's `patient_name` becomes the contact's `name`
without the CRM knowing anything about dentistry.

Agents with no capture schema fall back to unconstrained extraction, so nothing
that worked before stops working.

### 4. Templates and the setup wizard

`/agents/new/wizard` — choose an industry, answer five plain-English questions
(two required), get a working agent. The template carries the whole thing:
persona, greeting, conversation instructions, turn-taking tuned for the vertical,
provider chains, and the capture schema.

Shipping today: **Dental / medical clinic**. Adding a vertical is a data change
in [`core/config/templates.py`](../core/config/templates.py) — the wizard renders
entirely from the API, so there is no UI work.

The template pins the provider chains it actually needs rather than inheriting
defaults, because an agent that refuses to dial on day one defeats the point of
a ten-minute setup.

### 5. Outbound calling and campaigns

- **Single calls** with per-call variable substitution and config overrides
- **Batch** from a pasted list or CSV, bounded by a concurrency semaphore
- **Campaigns** with contact lists, pacing, retry policy and attempt limits
- **Scheduled calls** and automatic retries on no-answer / busy / failed

### 6. Provider abstraction — [`core/providers/`](../core/providers/)

Eighteen adapters behind three interfaces. Nothing above this layer knows a
vendor name.

| Modality | Providers |
|---|---|
| **STT** | Sarvam (streaming), Deepgram, AssemblyAI, OpenAI, Google, Azure |
| **TTS** | ElevenLabs, Cartesia, OpenAI, Deepgram, Azure, Sarvam, Rumik |
| **LLM** | OpenAI, Anthropic, Gemini, Groq, OpenRouter, Azure OpenAI |

Interfaces are exactly as specified: `start_stream()` / `stop_stream()` /
`transcribe()` for STT, `synthesize()` / `stream()` for TTS, `generate()` /
`stream()` for LLM.

Adding a provider is self-contained — write the adapter, decorate it with
`@register`, add one import line. It then appears in the dashboard's pickers,
the credential vault and the failover builder automatically, because all three
enumerate the registry rather than a hardcoded list.

### 7. Failover — [`core/providers/chain.py`](../core/providers/chain.py)

Every modality is an ordered ladder:

```
Deepgram  ──fails──▶  AssemblyAI  ──fails──▶  OpenAI Whisper
```

- **Circuit breakers are process-wide.** A provider that fails on one call is
  already benched for the next — the hundredth concurrent call does not
  rediscover the outage.
- **Streaming fails over before the first token is committed.** Once the caller
  is hearing audio, switching would splice two different generations together;
  a mid-stream failure truncates the turn instead.
- **Sticky failover.** After switching, the fallback serves the rest of the
  call. Re-probing a dead primary costs a full timeout every turn, and the
  caller hears it.
- **Per-link budgets.** A three-link chain with 8-second timeouts must not take
  24 seconds to fail.

The Providers page shows live breaker state, and **Test chain** exercises every
link against its real API — so a fallback can be proven before a live call
depends on it.

### 8. Readiness — no call connects to silence

An agent whose chains have no configured credential cannot work. Rather than
discovering that when a customer picks up, it is caught in four places:

- agent cards show a **no credentials** badge with the specific gap
- `GET /agents` returns `ready` and `missing_credentials`
- the launcher refuses with an actionable message before any call record exists
- inbound resolution refuses, and the engine aborts with a fatal event

### 9. Voice engine — [`core/engine/`](../core/engine/)

```
audio in ─▶ VAD ─▶ STT ─▶ turn detection ─▶ LLM ─▶ sentences ─▶ TTS ─▶ audio out
             │                                                            │
             └──────────────────── barge-in ──────────────────────────────┘
```

| Concern | Where |
|---|---|
| Voice activity detection | [`silero.py`](../core/engine/silero.py) — Silero ONNX, onnxruntime only, no torch; [`vad.py`](../core/engine/vad.py) is the energy fallback |
| Turn detection | [`turn.py`](../core/engine/turn.py) — provider endpoint + silence timer + sentence completeness |
| Barge-in | [`turn.py`](../core/engine/turn.py) — sustained-speech gate, multilingual backchannel filter |
| Session orchestration | [`session.py`](../core/engine/session.py) — generation guarding, cancellation, recovery |
| Sentence chunking | [`text.py`](../core/engine/text.py) — overlaps synthesis with generation |
| Conversation state | [`context.py`](../core/engine/context.py) — token-budget windowing, interruption records |
| Post-call analysis | [`analysis.py`](../core/engine/analysis.py) — summary, outcome, sentiment, schema-driven capture |
| Tools | [`tools.py`](../core/engine/tools/) — builtin call control + operator webhooks |
| Events | [`events.py`](../core/engine/events.py) — fire-and-forget bus feeding the live monitor |
| Telemetry | [`telemetry/metrics.py`](../core/telemetry/metrics.py) — per-stage latency, per-modality cost |

Three invariants hold throughout:

1. **One response in flight.** Every generation carries an id; a task that
   finishes after being superseded discards its output rather than bleeding
   audio into the next turn.
2. **The audio path never blocks.** `push_audio` does VAD and a non-blocking
   socket write. All provider I/O is on separate tasks.
3. **Cancellation is always safe.** Barge-in can land between LLM tokens,
   mid-TTS, or during a tool call, and each unwinds without corrupting state.

Measured on live calls: **1,655 ms → 371 ms p50** response latency across six
instrumented runs. The largest single win was replacing Deepgram's REST TTS with
a pooled WebSocket implementation (1,141 ms → 355 ms time-to-first-byte).

### 10. Multilingual — [`core/config/languages.py`](../core/config/languages.py)

Forty-one locales: all **22 scheduled Indian languages plus Indian English**,
and Mandarin (Simplified and Traditional), Cantonese, Arabic (MSA and Gulf),
Spanish, French, German, Japanese, Korean, Vietnamese, Thai and others.

**The default stack is built for India.** Templates and new agents use:

| | Provider | Covers |
|---|---|---|
| STT | **Sarvam Saaras v4** (streaming), then **Deepgram Nova-3** as fallback | Sarvam: all 23 Indian locales, auto-detect, Hinglish-style code-mixing. Deepgram backs up Hindi, Bengali, Marathi, Tamil, Telugu, Kannada and Indian English |
| TTS | **Sarvam Bulbul v4-flash** only — no fallback | Hindi, Indian English, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil, Telugu |

Agents open in Indian English and follow the caller into whichever Indian
language they speak. The twelve languages Sarvam understands but cannot speak
(Assamese, Urdu, Nepali, Konkani, Kashmiri, Sindhi, Sanskrit, Santali,
Manipuri, Bodo, Maithili, Dogri) are **understood and answered in Hindi**:
`LanguageSpec.speaks_as` records the substitute, the prompt and the mid-call
language directive tell the model, and TTS is asked for Hindi. Barge-in ignores
Indian acknowledgements ("haan", "achha", "theek hai", "சரி", "సరే" …).

Needs `SARVAM_API_KEY` (and `DEEPGRAM_API_KEY` for the STT fallback).

The registry is data, not code. Each entry carries the per-provider language
code — every vendor spells the same language differently (`zh-CN` for Deepgram,
`cmn-Hans-CN` for Google, `zh` for ElevenLabs) — plus which providers actually
handle it well. That drives **Use recommended**, which prevents the most common
multilingual mistake: pointing a Mandarin agent at an English-optimised stack
and only finding out on a live call.

Adding a language is one entry in `LANGUAGES`. No engine, API or dashboard
change.

### 11. Credential vault — [`control_plane/crypto.py`](../control_plane/crypto.py)

Provider keys are encrypted at rest with Fernet (AES-128-CBC + HMAC-SHA256),
keyed by `MASTER_KEY`. **There is no endpoint that returns a stored secret** —
the API serves a masked hint and nothing else. Losing a key means rotating it at
the provider, which is the correct answer anyway.

Nothing is hardcoded. The env vars in `.env.example` are a bootstrap fallback
for standalone worker runs; the vault takes precedence wherever both exist.

### 12. Workspaces

Customers share one deployment. Every tenant-owned row carries a `workspace_id`,
and each workspace has its own rate, concurrency ceiling and optional monthly
minute cap.

Workspaces are created by hand — there is deliberately no signup flow yet. This
is the concierge stage: you onboard each customer and invoice them directly.

---

## Dashboard

| Page | What it does |
|---|---|
| **Dashboard** | Live calls, 7-day KPIs, volume and latency trends |
| **Live Monitor** | WebSocket stream: transcript as it happens, active providers, running cost, latency, tool calls; hang up from the browser |
| **Calls** | Filterable history; per-call transcript, event timeline, latency breakdown, cost attribution |
| **Contacts** | The CRM. Clickable pipeline, search by name/phone/email/company, follow-up filter |
| **Contact detail** | One person's full timeline, editable details, everything the agent captured |
| **Campaigns** | Contact lists, pacing, automatic retries |
| **Agents** | Template wizard, full configuration editor, prompt preview, failover builder |
| **Numbers** | DID → agent routing, with inbound provisioning warnings |
| **Voices** | Live voice catalogue per provider |
| **Analytics** | Outcomes, sentiment, languages, per-agent performance, per-stage latency |
| *Admin* | Providers (breaker health), Credentials, Logs, Settings |

Operator surfaces live under **Admin** rather than as peers of Calls and
Contacts — a business owner never needs them, and having them first-class made
the product read like an SRE console.

Every dropdown is populated from the backend (`/meta/enums`, `/meta/languages`,
`/meta/defaults`, `/meta/templates`, `/providers`), so a new role, language,
provider or template appears in the UI with no frontend change.

Chart colours are **validated, not chosen by eye** — the palette clears
lightness-band, chroma, colour-blind separation and contrast gates against the
dark surface. An earlier hand-picked set failed: its rose and emerald sat ΔE 4.6
apart under deuteranopia, indistinguishable to roughly 6% of men.

---

## Testing

```bash
pytest -q                        # 260 tests, ~70s, no credentials required
pytest tests/test_engine.py -q   # engine integration only
pytest tests/test_core.py -q     # pure logic: audio, chunking, breakers, vault
```

| Suite | Covers |
|---|---|
| `test_core.py` | Resampling, playback buffering, sentence chunking, endpoint heuristics, circuit breakers, credential encryption, language registry |
| `test_engine.py` | A real `VoiceSession` driven end to end against in-memory providers |
| `test_api.py` | Control-plane REST, CRM and inbound routing against a throwaway database |

The engine suite exercises the hard parts rather than mocking them away:

- provider failover switching mid-call, and circuit breakers benching a dead one
- **barge-in truncating history to what the caller actually heard** —
  reconstructed from real per-segment audio durations, not a flat proportion
- a superseded generation not leaking audio into the next turn
- tool-call round trips with filler phrases
- language switching mid-conversation
- total STT outage failing cleanly instead of hanging

The API suite covers the CRM and inbound paths:

- an inbound call routing to the assigned agent and creating a linked record
- an unassigned number being **refused**, not answered by a fallback agent
- three calls from one number resolving to one contact with a three-entry timeline
- a do-not-call contact refusing the dial before telephony is touched
- partial contact edits merging rather than dropping agent-captured fields
- the dental template producing an agent whose prompt has no placeholders left

Real bugs found this way and fixed:

1. STT reported end-of-utterance but our VAD never registered the speech (quiet
   caller, upstream noise suppression) — the turn never committed and the agent
   went **permanently silent** for the rest of the call.
2. A barge-in during the agent's *first* sentence recorded nothing in history,
   so the model believed it had said nothing at all.
3. `preview-prompt` returned the greeting **unsubstituted** — the one screen
   whose job is showing exactly what will be said displayed `{{business_name}}`.
4. `create_agent` returned `ready: true` from a schema default without computing
   it, so the UI showed a healthy agent right up until someone dialled it.
5. Phone-number validation ran *after* the readiness check, so a typo'd number
   reported missing credentials instead of a bad number.

---

## Deployment

```bash
docker compose up --build
```

Runs the control plane, the worker and the dashboard together. Configure `.env`
first — the compose file reads from it. All ports are published on this machine
only.

**On a server, follow [docs/DEPLOY.md](DEPLOY.md).** It uses
`docker-compose.prod.yml`: Caddy with HTTPS as the only public entry, resource
limits, migrations, backups and rollback. In short, production needs:

- Set `MASTER_KEY` and back it up.
- Set `ENVIRONMENT=production`. The control plane then refuses to start until
  `AUTH_PROVIDER=clerk`, `AUTH_ISSUER`, `AUTH_AUTHORIZED_PARTIES`,
  `SERVICE_TOKEN` and `PROXY_SECRET` are set, and lists what is missing.
- Give the dashboard `CLERK_SECRET_KEY`, `PROXY_SECRET` and, when building its
  image, `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`.
- Deploy the control plane and the worker together, with no calls in progress.
  `SERVICE_TOKEN` must be the same for both.
- Point `DATABASE_URL` at Postgres (`postgresql+asyncpg://…`); no code change.
- Set `LOG_JSON=true` for structured logs.
- Run several workers against one control plane. Circuit-breaker state is
  per-process, which is the correct granularity — each worker learns about
  outages from its own traffic.

### Schema changes

Alembic owns the schema (`migrations/`). Outside production the API upgrades the
database when it starts; in production the `migrate` service does, and the API
refuses to start until the schema is current.

---

## Layout

```
core/                     shared kernel — no LiveKit dependency
  config/                 enums, languages, schemas, prompt, templates
  providers/              provider abstraction + 18 adapters
    stt/  tts/  llm/
  engine/                 the voice loop
  telemetry/              latency and cost
control_plane/            FastAPI: DB, vault, CRM, REST, monitor WebSocket
  api/  db/  services/
worker/                   LiveKit media bridge, inbound resolution
dashboard/                Next.js control hub
scripts/                  key generation, seeding, SIP trunk management
tests/                    engine + API suites with in-memory providers
docs/                     architecture notes
```

`core/` deliberately does not import LiveKit. The engine and control plane run
and are testable without a media transport installed, which is what makes the
test suite fast and the architecture portable.

---

## Not built yet

Stated plainly so nobody discovers it in a demo:

- **Calendar booking.** No `check_availability` / `book_appointment` tool. The
  agent can agree a time and record it, but nothing writes to a calendar.
- **SMS.** No missed-call text-back, booking confirmation or owner alert.
- **Hands-free campaigns.** Scheduled calls are placed by the `scheduler` process,
  but a human still clicks **Start** for a campaign's next batch and its retries.
- **Self-serve signup and billing.** Workspaces are created by hand and invoiced
  manually. There is no auth principal per workspace yet, so scoping is
  structural rather than enforced at the door.
- **Outbound integrations.** No call-end webhook, Zapier, or CRM push.

---

## Documentation

- [`docs/ENGINE_DESIGN.md`](ENGINE_DESIGN.md) — design decisions behind the
  engine, the failover model, and the deliberate limitations.
- [`docs/TELEPHONY.md`](TELEPHONY.md) — SIP trunk setup for Twilio,
  Telnyx, Plivo, Exotel and self-hosted carriers, plus troubleshooting.
