# Voxa AI — Product Layers (spec, 18 Dec 2026)

Source: Voxa Claude Code Playbook, Part B. Baseline: [CURRENT_STATE.md](CURRENT_STATE.md).

### 0. Vision

Voxa AI = a calling platform with two layers over one voice engine.

- **Section 1 — Voxa Personal**: a personal call-based manager. You call (or it calls you); no app, no AI website. Configure connectors once in a dashboard.
- **Section 2 — Voxa Business**: for venture owners. Inbound and outbound calling agents with business knowledge, an autonomous lead CRM with scoring and auto re-calls, and scheduled one-off calls with per-call intent.

Both sections share one foundation. Build the foundation once.

### 1. The unifying concept: CALL BRIEF

Every call that is not a plain inbound answer is created from a **Call Brief** (new table + schema). This is what lets "bargain on this product", "console this person", "your product is ready", "wake me up at 7", and "re-call this hot lead" all be one mechanism.

```
CallBrief {
  id, workspace_id, created_by, kind: reminder | wakeup | followup | scheduled_intent | recall | campaign
  target: { phone, contact_id?, name?, language? }
  agent_id (or persona override)
  objective: free text (the intent)
  context: free text + structured facts (business details, prior call summaries, product, price)
  constraints: { max_duration, must_not_say[], floor/ceiling values (e.g. bargain limit), escalate_when[],
                 tone, disclose_ai: true (default, mandatory for third parties) }
  success_criteria: what counts as done; fields to capture
  schedule: { run_at (tz-aware), window, retries: {max, backoff, only_if: no_answer|busy|failed}, stop_conditions }
  on_complete: [ actions ] (update CRM, create task, send webhook, notify owner, schedule next brief)
  status: draft | scheduled | dialing | in_progress | done | failed | cancelled
}
```

The worker receives the brief as call context (system prompt block + variables). Post-call analysis evaluates success_criteria and writes a structured result back to the brief. A brief may spawn a child brief (e.g. recall).

### 2. Foundation (shared) — Phase 1 workstreams

| ID | Workstream | Scope and acceptance |
|---|---|---|
| F1 | Public access and security | Domain + HTTPS reverse proxy (Caddy/nginx) in front of API and dashboard. Real auth (finish Clerk, workspace scoping on every query, API keys per workspace, rate limits). Restrict LiveKit inbound trunk to Vobiz IPs. Key-rotation runbook. Secrets scan in CI. Acceptance: no endpoint reachable without auth except health and provider webhooks (signed). |
| F2 | Durable scheduler and job engine | Postgres-backed queue (`FOR UPDATE SKIP LOCKED`), leases, heartbeats, idempotency keys, exactly-once dialing per brief attempt, timezone-aware recurrence (default Asia/Kolkata), missed-run recovery after restarts, dead-job alerts. Fires within +-30s of run_at. Handles retries/backoff, pause/resume, cancellation. Acceptance: kill the worker mid-run, restart, no double-dial and no lost call. |
| F3 | Compliance gate | Single choke point `can_dial(brief)`: DND/NCPR scrub hook, calling-hours window (default 09:00-21:00 recipient local for promotional/business calls), per-number frequency caps, opt-out/do-not-call list, AI-disclosure line enforced for third-party calls, recording-consent line, consent record storage (who/when/how), audit log. Personal-reminder calls to the user's own verified number are exempt from windows but still logged. Acceptance: unit tests prove no code path dials without passing the gate. |
| F4 | Connector framework | `Connector` interface: `auth` (OAuth2 / API key, stored in the encrypted vault), `tools[]` (JSON-schema tool definitions exposed to the in-call LLM), `scopes`, `risk_tier` per tool (read / draft / write / external-send / money), health check, token refresh. Registry + per-workspace/per-user enablement. Build the connectors in the catalog below (Appendix F4-A), waves in order. No WhatsApp/SMS connector in this milestone: Telegram is the messaging channel. Acceptance: adding a new connector needs one file + registry line. |
| F5 | Call Brief + post-call pipeline + events | Brief tables/APIs, brief -> worker context injection, post-call analysis extended with success-criteria evaluation, outcome, lead signals, next-action suggestion. Internal event bus + outbound webhooks (call.started/ended/analyzed, lead.updated, brief.done) with HMAC signatures and retries. |
| F6 | Dashboard deployment shell | Deploy the existing Next.js app behind HTTPS with auth, workspace switcher, responsive layout, design system, i18n-ready (Hindi/English UI), and the navigation skeleton for both sections. |
| F7 | Pipeline bug fixes | "Are you still there?" firing right after greeting (turn-detection grace period after greeting), call duration not recorded, STT backup (add Deepgram or another provider adapter behind the existing failover chain; key optional), readiness check surfaces missing STT backup as a warning. Benchmark latency before/after. |
| F8 | Inbound routing upgrade + diagnosis | New routing strategies for a number: `fixed_agent` (today), `by_caller_id` (look up caller phone -> user/workspace -> agent; needed for Section 1 with one shared number), `ivr_menu` (optional). Unknown caller policy: reject, generic agent, or lead-capture agent. Add `scripts/diagnose_inbound.md` + a self-test endpoint that reports every hop (trunk, dispatch rule, worker registration) so the Vobiz-side fault can be pinned down quickly. Also add a **"Call me now"** dashboard/API action so Section 1 works end-to-end even while inbound is blocked. |
| F9 | Simulated-call test harness | Text-mode "caller" that drives the same agent loop (LLM + tools + post-call analysis) with scripted and LLM-driven personas (angry, hesitant, Hinglish, silent, interrupting). Fake telephony adapter with controllable answer/busy/no-answer/voicemail outcomes, fake clock for scheduler tests, cost counters. Used by every other workstream. Build this FIRST. |

Order inside Phase 1: F9 and contracts first; then F2, F3, F4, F5 in parallel; F1, F6, F7, F8 in parallel with them.

#### Appendix F4-A — Connector catalog (build these, in waves)

Wave 1 — easy (hours to a day each):
1. UPI payment links (Razorpay or Cashfree Payment Links API; webhook on payment success) — risk tier: external-send (sends a link, never moves money itself)
2. Telegram (official Bot API; onboarding step: user must Start the bot once) — tiers: external-send
3. Weather — read
4. Flight status (AviationStack or Amadeus) — read
5. Generic Webhook (HMAC-signed, user-defined) — write/external-send per endpoint config
6. Google Sheets (append row, read range) — read/write
7. Spotify (OAuth; queue/playback via Spotify Connect; Premium + active device required, degrade gracefully) — write

Wave 2 — medium (a few days each; all Google connectors share ONE OAuth app and one verification pass — do them as a single batch):
8. Google Calendar — read/write
9. Gmail (read summaries, draft, send; send is external-send tier, always read-back confirm) — read/draft/external-send
10. Google Contacts (resolve "call Rahul" -> number/email; disambiguation flow when multiple matches) — read. Keystone for P3; build before Gmail send.
11. Google Tasks or Todoist (pick one) — read/write
12. IRCTC PNR / train running status (unofficial aggregator, e.g. RapidAPI rail providers; flaky — must fail gracefully with "I couldn't fetch that right now") — read
13. Notion — read/write
14. Slack (send message, post update) — external-send
15. Swiggy agentic ordering (public MCP specs on Swiggy's GitHub; startup sandbox free to 10k calls/month; account linking + user payment approval required) — money tier, always confirm-on-call

Explicitly OUT of this milestone: WhatsApp Business API and SMS (removed by decision), Uber/Ola ride booking (API access gated), YouTube Music (no official API), Zomato (no third-party ordering API). Messaging = Telegram; user-facing notifications = Telegram, email, dashboard push, or a Voxa call itself.

### 3. SECTION 1 — Voxa Personal (call-based manager)

**Experience**: one number. The user calls it from their registered phone; the assistant knows who they are from caller ID. It also calls the user. Everything is spoken, in Hindi/English/Hinglish (existing 11 spoken languages available).

**Identity and safety**
- User verifies their phone via OTP at signup. Caller-ID match = recognized. Sensitive actions (sending email, anything external or money-related) need either a spoken PIN set in the dashboard or an explicit in-call confirmation with read-back ("Send this to Rahul, subject X, body Y — confirm?").
- Autonomy policy per user and per tool risk tier, configured in the dashboard: auto / confirm-on-call / never.

**Workstreams**

| ID | Workstream | Scope |
|---|---|---|
| P1 | Personal workspace and data model | `users`, verified phones, preferences (language, voice, timezone, wake-word-free greeting style), personal memory store (notes, tasks, reminders, facts), full-text + semantic search over notes. |
| P2 | Personal dashboard | Connector setup (OAuth flows, test button per connector), autonomy/risk policy, PIN, voice and language, timezone, quiet hours, history of calls with transcripts/summaries, notes/tasks/reminders viewer and editor. |
| P3 | In-call personal tools | `note.add`, `note.search`, `task.add/list/complete`, `reminder.create` (-> Call Brief kind=reminder), `wakeup.create/cancel`, `email.draft/send`, `calendar.add/list`, `message.send` (Telegram), `contact.resolve` (Google Contacts with disambiguation), `defer_task` (see P4). Natural-language time parsing in Hindi/English/Hinglish ("kal subah saat baje", "in 20 minutes"), always read back the parsed time for confirmation. |
| P4 | Deferred-task executor ("I'm going to sleep, do these for me") | User dictates a list in a call -> stored as tasks with per-task authorization captured ("go ahead and send"). Background agentic executor runs them via connectors with risk-tier rules: reads and drafts happen automatically; sends happen only if authorized in the call; anything ambiguous is held. Produces a **morning report** (dashboard + optional call/Telegram) listing done / needs-your-input / failed, with links to drafts. Full audit trail. |
| P5 | Reminder and wake-up engine | Built on F2. Wake-up calls: retry every N minutes up to M attempts until answered, speak-to-snooze ("5 minute aur"), speak-to-stop, escalation (optional second number or message), pre-dial health check minutes earlier, dead-man alert if the scheduler missed a fire. Reminder calls: say the reminder, offer snooze/done, create follow-up tasks. |
| P6 | Daily rhythm (optional, after core works) | Morning briefing call (calendar + tasks + reminders), evening wrap-up, "what did I note about X?" recall by voice. |

**Acceptance (all verified in the simulated harness; then ONE real call to the test number)**
1. "Note these three points..." -> notes saved, visible in dashboard.
2. "Remind me at 6 pm to call mom" -> brief created, fires on time, rings, offers snooze.
3. "Wake me up at 6:30" -> rings, retries on no-answer, snooze works.
4. "Email Priya that the invoice is attached; send it" -> read-back, confirm, sent via Gmail connector; audit entry exists.
5. Dictated sleep-list of 4 tasks -> executed overnight; morning report lists each outcome.
6. Unknown caller to the personal number is never given access to user data.

### 4. SECTION 2 — Voxa Business (venture owners)

**Experience**: owner signs up, runs the agent wizard (business details, FAQs, documents, intent), assigns a number, and sees leads and call summaries in a dashboard. Everything after that is autonomous.

| ID | Workstream | Scope |
|---|---|---|
| B1 | Business knowledge base | Upload docs/PDF/URLs/FAQ, chunk + embed, retrieval tool callable mid-call with a strict latency budget (sub-300 ms, cache hot answers, pre-load core facts into the prompt, answer "I'll confirm and call back" when retrieval has no grounding — never invent fees, dates or policies). Per-agent knowledge scoping. |
| B2 | Agent builder v2 | Wizard: industry templates (school/college admissions, clinic, real estate, retail, service business), intent selector (receptionist, lead qualification, appointment booking, support, collections, reminders), required capture fields, escalation rules, working hours, languages, voice. Auto-generate a prompt from answers, with a test-in-browser pane and "run N simulated calls and show me failures" quality check. Replace the placeholder "Voxa Test Reception". |
| B3 | Lead CRM + scoring engine | Every call (in/out) upserts a contact and a lead. Post-call extraction of signals: intent, budget, timeline, authority, urgency, objections, engagement, sentiment. **Score 0-100 + temperature (hot / warm / cold) + short "why" + recommended next action**, explainable and re-computed after each interaction (rubric-based LLM extraction combined with deterministic rules, configurable weights per business). Pipeline stages, tags, notes, owner assignment, timeline, filters, CSV import/export. |
| B4 | Autonomous follow-up engine | Rules on top of F2: hot and not converted -> recall within X hours with a brief containing previous-call summary and objections; warm -> nurture sequence with spacing and max attempts; cold -> park; no-answer retry policy; stop conditions (booked, declined, DND, max attempts); business-hours aware; owner can override or pause per lead. Every recall is a Call Brief that passes the compliance gate. |
| B5 | Owner dashboard | Lead board (sortable by score/temperature), lead detail with call timeline, transcript, summary, score reasoning, "call now / schedule / mark lost" actions, daily digest (push/email/Telegram), live monitor, analytics (answer rate, conversion, cost per lead, language mix, missed-opportunity list). |
| B6 | Scheduled intent calls | UI + API: add many numbers, each with its own intent, context, constraints and time (CSV or form). Presets: **bargain** (knows product and business facts, has target and walk-away price, never exceeds the floor/ceiling, never commits beyond authority, summarizes the final offer), **console/empathy**, **pickup/ready notification**, **payment reminder (polite)**, **survey/feedback**, **custom**. Result per call: outcome, captured values (e.g. final negotiated price), transcript, and owner notification. Bulk create, edit before run, cancel, and re-run failed. |
| B7 | Integrations and actions | Calendar booking (appointments from inbound calls), Telegram/email confirmations (via F4), call-end webhooks, Google Sheets push, human transfer with warm summary, payment-link send via the UPI-links connector (send a link only; never take card details on a call). |

**Acceptance (simulated harness first)**
1. School owner configures the agent from the wizard + uploads brochure; inbound simulated callers asking fees, dates, admission process get grounded answers; unknown questions produce a callback promise, not a guess.
2. Lead scores appear and change sensibly across 3 simulated interactions; hot lead triggers an automatic recall brief; owner can see why.
3. Scheduled batch of 5 numbers with five different intents runs at the set time; bargain call never crosses the floor price in 50 adversarial simulated runs.
4. Compliance gate blocks: DND number, outside hours, over frequency cap, opted-out contact.

### 5. Non-negotiable product rules

- **AI disclosure** at the start of every call to a third party ("This is an AI assistant calling on behalf of ..."). No pretending to be human. Bargain/console calls included.
- **Recording/transcript consent** line where required; consent stored.
- **No fabrication**: agent must say it will confirm and call back rather than invent facts.
- **Authority limits**: negotiation and commitments only inside the brief's constraints.
- **Opt-out respected instantly** ("mat call karo") -> DNC list + confirmation line.
- **Vulnerable-person handling** in console-type calls: if the person shows distress or asks for a human, offer a human/helpline handoff and notify the owner; the agent does not pose as a counselor.
- **Cost guard**: per-workspace daily call and spend caps, per-call max duration, circuit breaker on provider cost spikes.

### 6. Multi-agent execution plan

**Roster** (each in its own worktree/branch):
- Orchestrator (plans, assigns, tracks STATUS.md, never writes feature code)
- Architect (contracts, schemas, OpenAPI)
- Builders: one per workstream ID (F1-F9, P1-P6, B1-B7); max 8 in parallel, dependency-ordered
- Test engineer (harness F9, regression suite, latency benchmark)
- Reviewer (fresh context per workstream; checks against acceptance criteria; read-only)
- Security and compliance auditor (secrets, authz leaks across workspaces, TRAI/DND gate bypass, prompt-injection via transcripts/knowledge docs/connector data, SSRF in webhook/URL ingestion)
- Red-team caller (adversarial simulated callers: prompt injection by voice, social engineering for personal data, tries to push bargain agent past floor, tries to get the personal assistant to email on a stranger's say-so)
- Integrator (merges to `integration`, runs full suite, resolves conflicts)
- Docs/Deploy (runbook, docker-compose changes, env var catalog, HUMAN_TODO.md)

**Gates**: contracts merged -> builders start; each workstream = tests + Reviewer sign-off -> Integrator merge -> full-suite green -> next. Phase 3 requires zero open High findings from the auditor and red-team.

**Parallelization map**
- Wave 0: F9, contracts/migrations
- Wave 1: F2, F3, F4, F5, F7, F8, F1, F6
- Wave 2: P1-P3 and B1-B3 (need F4/F5), then P4-P5 and B4-B6 (need F2/F3), then P6 and B7
- Wave 3: hardening, load, docs, deploy

### 6.5 Git conventions (binding for every agent)

- **No AI attribution, ever.** No "Co-Authored-By: Claude", no "Generated with Claude Code", no AI mentions in commits, PRs, comments, or docs. Commits carry only the repo's configured git author.
- Branches: `feat/<workstream-id>-<slug>`, `fix/<slug>`, `chore/<slug>`; one per workstream; never commit to main directly.
- Many small commits — one logical change each (migration, model, endpoint, test, fix). Commit when it compiles and its test passes.
- Conventional commits, imperative, terse: `feat(briefs): schedule window + retry policy`, `fix(inbound): reject unassigned numbers with 403`.
- Normal developer rhythm: scaffold → failing test → implement → refactor → docs; the odd `fix typo` commit is fine.
- Integrator merges with merge commits (no squash), suite green before and after.

### 7. Things only a human can unblock (agents record in HUMAN_TODO.md)

- Vobiz inbound routing (needs the Vobiz inbound call log / support ticket; the inbound self-test from F8 narrows the fault).
- Domain + DNS, Google OAuth app (one app for Calendar/Gmail/Contacts/Tasks scopes + verification), Telegram bot creation (BotFather token), Razorpay/Cashfree account for payment links, flight/rail API keys, Spotify developer app, Deepgram key (optional), rotating keys that were pasted in chat.
- Business-side legal: DLT/TRAI registration for promotional calling, privacy policy and consent wording review.

### 8. Definition of done for this milestone

Personal: acceptance items P-1 to P-6 pass in the harness, plus one real call to the test number for note, reminder, and wake-up.
Business: acceptance items B-1 to B-4 pass in the harness, plus one real outbound scheduled-intent call and (if inbound is unblocked) one real inbound call against a real business agent.
Latency benchmark within 10 percent of the Dec 18 baseline. Zero Critical/High open security findings.
