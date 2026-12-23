# Changelog

Newest first.

## Unreleased

### Changed (Android app look)
- Inside the app the site is light and Material 3 styled; the website stays dark. Top app bar with the page name and a back arrow, Material navigation bar with active pills, pill buttons with press feedback, outlined fields, rounded cards, tables shown as list rows, dialogs and the "More" menu as bottom sheets, snackbars above the tabs, light status and navigation bars, light launch and offline screens (APK 1.0.3).
- Fixed on phones, in the app and the browser: long call summaries pushed the Today page wider than the screen.
### Changed (models)
- New agents and assistants use GPT-5.4 mini on Azure first and Groq's Qwen as the backup. Groq's free plan ran out within a few calls, and the caller then heard nothing.

### Added (Android app)
- `mobile/`: the Voxa Android app, the live site in a Capacitor shell, with its own icon, dark launch screen, microphone permission and an offline screen.
- In the app the website draws bottom tabs, honours the back button, vibrates on taps, keeps clear of the notch and stops text selection and zoom (`html.in-app`). Browsers see no change.
- Sign-in from the app goes through Chrome, because Google refuses sign-in inside apps: `/app/sign-in` hands a one-time, two-minute Clerk ticket to the app package only (`/api/app/handoff`), and the app checks the random state it started with and only then lets `/app/ticket` use the ticket; a link to `/app/ticket` alone signs nobody in.
- Fixed: inside the app every page showed "This page couldn't load". The back-button listener the app injects returns `{ remove }`, not a promise, and calling `.then` on it crashed the whole page. Every app call now goes through `call`/`listen` in `dashboard/lib/native.ts`, which never throw.
- `/personal/talk`: talk to your own assistant over the internet, with its personal tools, without a phone call.

### Changed (privacy)
- The privacy page says exactly what Voxa uses from Google, that it is not sold or used to train AI, and that it follows Google's Limited Use rules.

### Changed (README)
- The README is a short product page with pictures of the site. The technical overview moved to `docs/TECHNICAL.md`.

### Fixed (confirming an action on a call)
- "Haan ji, bilkul, dhanyavaad" is a yes. Thanks or "achha" beside a yes made the assistant ask again.

### Changed (front page)
- The front page starts with the personal assistant and then shows agents for a business, with
  examples to pick from, a look inside the app and common questions. It no longer quotes invented
  figures. Sign-in has the same look; the app keeps its dark theme.
- The assistant is first on the home page and on Today: the number to call, "Call me now", the next
  reminder and open tasks.

### Fixed (Azure models)
- A language model added to an agent in the dashboard gets 3.5 s before the next one is tried, not 15 s.
- The Azure key is never sent on by a redirect, and only deployments listed with the key are asked.
- An agent's `extra_body` cannot set token limits, `n`, `data_sources` or anything else that changes the cost.
- Calls that start together on a deployment that refuses a parameter all succeed.

### Added (Azure models)
- Azure OpenAI / AI Foundry as a language model, wherever one is chosen: `azure:<deployment>` in an
  agent's chain, `ANALYSIS_LLM`, `BUILDER_LLM`, `KNOWLEDGE_LLM`. Key, endpoint, deployments and prices are on
  the keys page ("Azure OpenAI"; the Azure Speech key stays separate). Verify asks every deployment.
- A deployment without a price counts $15 / $120 per million tokens, in budgets and call costs.
- Rate limits, content filter, unknown deployment and refused key move the chain to the next model at once.
- api: `PUT /admin/credentials/{provider}/options`; `settings` and `option_names` on credentials; `options`
  in the worker's `GET /internal/v1/credentials` (additive).
- `python -m bench.llm_compare`: the same conversations to several models, with speed, tools, language and
  length (docs/LOAD.md). Costs money, so it needs `--max-usd`.

### Changed (launch wording)
- Nothing that users see or hear calls Voxa a beta or a sandbox: it is free to use, with +91
  numbers only. The landing page no longer offers transfers or a choice of phone numbers.
- First steps, on the home page and at `/first-steps`: verify the phone, set a PIN, make an
  agent, be called by it. Where other people cannot be called yet, one sentence says what it needs.
- A call that was refused says why in plain words (`compliance/words.py`) instead of reason codes.
  `calls.error` has the sentence; `ended_reason`, the briefs and the audit keep the codes.
- The last step of the guided first agent calls the user's verified phone, not a typed number.
- `tests/test_new_user.py` walks a new, unapproved account through all of it with the default limits.

### Added (terms and privacy)
- `/legal/terms` and `/legal/privacy`, in English and Hindi, linked from sign-in, the landing page and
  `/legal`. Contact from `LEGAL_CONTACT_EMAIL` (dashboard), else "the person who runs this site".

### Added (call my agent, B8)
- "When I call the Voxa number, who answers?": the personal assistant, or one of your business agents
  (agent page, assistant settings, `GET/PUT /personal/inbound`). The agent treats you like a customer:
  no PIN, no personal tools or data, AI disclosure, demo lead, `self` budget. If it cannot answer,
  the assistant does.
- `*` during such a call brings the assistant, PIN first (`POST /internal/v1/calls/{id}/assistant`).
- Admins: "Anyone may call this agent" (`/admin/open-line`), off by default. Unknown callers reach one
  agent of an approved workspace, with daily limits on calls, minutes and money, until it ends by itself.
- Migration 0043: `user_profile.inbound_agent_id`.

### Fixed (calls over a daily limit)
- A call stopped by a daily limit no longer rings at midnight. It ends as "Not called: daily limit
  reached" and its owner is told. A call with calling hours moves into those of the next day, and a
  list or campaign goes on then too, between 9 and 21; one notice says how many calls wait and from when.
- Calls to your own business agent use at most half of the `self` budget (`SELF_RESERVE`), so reminders
  and wake-ups still ring.
- `why` on calls and briefs: what stops a call, with used, limit and reset time. Shown when you launch
  it, on its page and, once a limit is reached, on the dashboard. Used today and limits are next to
  the call buttons (`GET /usage` has `reached`).
- The personal assistant cannot be deleted (409), and deactivating it asks first.
- An agent that is switched off can call its owner's own verified phone, to be tried. Elsewhere there
  is an Activate button.
- `POST /builder/draft` has `fallback`: why no AI wrote the draft. The page says so and can try again.

### Fixed (first spoken reminder)
- The time of a reminder, wake-up call or task comes from what the caller said, not from
  what the model wrote. If they said none, or another one, the assistant asks "What time?".
  A bare "ten minutes" or "5 baje" answers that. "2 tablets" is not a time.
- "After three minutes, around twelve fifty-three" is one time, not a contradiction.
- The platform's read-back is the only question. While it is open, nothing a model says is
  spoken, whichever model answers, and a plain yes or no needs no model.
- A yes just before the caller hangs up still counts, unless they had gone on speaking. Without one, the owner is told:
  "Reminder not set: the call ended before you confirmed".
- Tool descriptions hold no example times: a model had copied one.
- The same rules for the tools of reminder calls and overnight lists: the minutes of `snooze` and
  the time of an event for the night must be what the caller said, or they are asked.
- The personal assistant's prompt and tools are half as long (5,500 characters at most), so a
  busy minute fits the model's limit. Tools are described once, and `knowledge.search` and
  `callback.request` are left out of a user's own assistant until it has documents.
- The analysis after a call uses JSON mode where the provider has one, has room for a
  reasoning model to think, finds the JSON inside other text, and tries once more.
- **Changed:** `/internal/v1/tools/execute` takes `heard` and answers with `arguments`.
  Deploy the control plane and the worker together.

### Added (B6 scheduled intent calls)
- Lists of people to call, each with their own purpose, details, limits and time, from a form or
  a CSV. An entry is a call brief, dialled by the scheduler behind the gate. The same list or
  entry sent twice adds nobody twice; failed entries can be called again, each once.
- engine: a guard reads every sentence before it is spoken and stops a price past the limit,
  an agreement to one, a forbidden phrase and any request for a card number, PIN or OTP. After
  a call the captured price, promises and the transcript are checked again; a breach alarms the owner.
- **Changed:** price calls note the last offer and close a deal only if the owner allowed it.
  Payment reminders cannot mention police, courts or other threats.
- **Deploy the worker before the control plane:** older workers refuse plans with the new guards.
- An entry is compared with what the others say now, so importing a row that was corrected in
  the app adds nobody twice. A row that looks like a changed entry is added only after a question.
- privacy, every call: card numbers (13 to 19 digits with a valid check digit, also as words or in
  pieces) become `•••• 1111`, and a PIN, OTP or CVV read out where one is mentioned is hidden whole:
  in the transcript, events, live monitor, results, notices and the model's prompt. Calls stored
  before this are not changed.
  The same goes for what a tool stores: call backs, tasks, notes, bookings,
  overnight lists and their morning report.
- api: `/intent-batches`. `/campaigns` no longer lists or changes these lists.
- dashboard: Scheduled calls, in English and Hindi, with the reason why a call was refused or put off.

### Added (B5 owner dashboard)
- Home shows the business today: calls, people to call back, hot leads, planned calls
  and bookings. A new workspace sees what to do first. With only self-demos, those are
  shown and marked.
- Analytics: answer rate, conversion, cost per lead, calls per day, busiest hours and
  languages, for 7 to 365 days of the owner's calendar. Only phone calls with
  customers count. The earlier charts are under "Technical details".
- A daily summary at 20:00 in the owner's time zone, in English or Hindi, through the
  existing notices. On by default, switched on the home page. Days with nothing to
  report are skipped. Event `digest.ready`.
- api: `/business/home`, `/business/analytics`, `/business/digest`,
  `POST /business/callbacks/{id}/done`. Migration 0040: indexes.
  `python -m bench.business_queries` measures them with 100,000 calls.
- A call that asks for the PIN gets the agent's fact sheet once it is unlocked.

### Added (B4 follow-up)
- Leads can be called again automatically: hot ones after hours (at most twice), warm ones
  after days (at most three times), four calls to one lead ever. Off for each workspace until
  `PUT /leads/policy` turns it on. Each call goes through the scheduler and the gate, as
  `promotional`; a call that the gate refuses is not planned again.
- api: `POST /leads/{id}/call-now` and `/schedule`. They, pausing, closing a lead and switching
  follow-up off cancel the automatic call that waits.
- do-not-call, set by hand or asked for on a call, scores the lead again at once, stops its
  follow-up and refuses to resume it.
- fixed: two calls that end before either is analysed count as two; an import and changed
  weights no longer lock leads in different orders.
- a lead is checked again as its call is dialled: follow-up still on, not stopped, within the
  limits, and the last conversation analysed (else it waits a minute). A recall counts from then.
- a refusal, a booking, closing and pausing also cancel calls that the owner had planned before,
  and tell them. Who rejects a call gets no automatic one that day.
- deleting a contact cancels every call planned to them. The contact stage "do not call" and the
  flag are one thing (migration 0031); a blocked contact changes stage only once calls are allowed.
- dashboard: call now, schedule, pause and the follow-up rules on the lead page, in English and Hindi.

### Added (P6 daily rhythm)
- A morning briefing and an evening wrap-up by phone, both off until switched on under
  assistant settings (`/personal/daily-calls`). Each is a daily brief to the user's main
  verified phone. The assistant first asks whether it is them; only after a yes, judged by a
  word list, does it get the day's calendar, tasks and reminders, and the use of its tools.
- A "no" to "is that you?" counts for the rest of the call. Their own name is understood in any
  Indian script. After the briefing, changes ask for a yes, as after any text that others may have written.
- Switching a daily call off also cancels one that was put off. Moving it does not ring twice a day.
- A day with nothing to tell can be skipped.
- "What did I note about X?" is answered from the user's own notes.
- Reminder and wake-up calls open in all eleven Indian languages that agents speak.
- Migration 0042: `user_profile.daily_calls`.

### Added (P5 reminders and wake-ups)
- A wake-up call rings up to four times, three minutes apart, until somebody answers
  it. "Hmm" is not an answer: the assistant asks, and rings again after a murmur.
- In a reminder or wake-up call, "5 minute aur" sets one more call (`snooze`, three times
  at most) and "ho gaya" marks the reminder and its task as done (`reminder_done`). The
  next call is a brief, so the scheduler places it and the compliance gate decides.
- The owner is told when a wake-up call was missed, was picked up but not answered, or
  rang late, also when the last call was a voicemail or could not be judged. No try is
  made more than 15 minutes after the first planned time. By default tries are 5 minutes apart.
- "5 minute aur" and "ho gaya" count even if the worker is lost before its report.
- Today page: reminders, tasks and calls of the day, in English and Hindi.

### Added (P4 overnight lists)
- "I'm going to sleep, do these for me": a list given in a call (`overnight.add`) or on
  `/personal/overnight` (English and Hindi) is stored as tasks and worked through in the
  background. Each action is read back in full with the user's own words of permission.
- Looking things up needs no yes. Sending or creating happens only after a yes to exactly that
  action and those arguments, once; a permission that is not in the call's transcript does
  not count. Anything else is held and can be allowed in the morning.
- connectors: `connectors/deferred.py` is a second way in to the executor, by `run_id`, with the
  same accounts, settings, limits and audit. Only tools marked `deferrable` can be used: none
  that leads to a phone call or a payment, and no webhooks.
- A morning report at the end of quiet hours, or 7:00, on the page, as a notice and by voice
  (`overnight.report`), in the same groups, in English and Hindi. "Sent or created" needs a
  recorded success; what was only looked up says so, and its task stays open. Event
  `deferred.report_ready`, with a notice by Telegram and email.
- It stops at `OVERNIGHT_RUN_USD` and `OVERNIGHT_DAILY_USD`, on the kill switch and on "Stop", and
  goes on after a restart without sending anything twice.
- A permission counts in either script ("haan bhej do", "हाँ भेज दो"), and a caller may answer
  the read-back in its words without being taken for an echo.
- api: `/personal/overnight`. Migration 0038.

### Added (P1, P3 personal assistant)
- Notes, tasks, the user's profile, phones and PIN under `/personal`, with pages in
  English and Hindi. Notes and tasks are found by word. A number that another
  account has verified can be claimed; its owner has 72 hours to object.
- Reminder and wake-up calls: `/personal/reminders`, a page, and the assistant's own
  tools in a call for notes, tasks and reminders. A reminder is a brief to the user's
  own verified phone, so the scheduler and the compliance gate handle it like any other.
- Times in the caller's own words, in Hindi, English and Hinglish. The assistant reads
  the full date and time back, and sets the call only after a yes.
- In a browser call with their own assistant, a signed-in user is known as its owner.
- "Seven" is seven in the zone of the user's profile, and a zone other than India's is
  said. A time that is only partly understood, or said twice, is asked about. Cancelling
  a reminder names it with its time first, and asks when several could be meant.

### Added (P1b phone verification call)
- `POST /personal/phones/{id}/verify` calls the number and speaks a code twice, in the
  user's language, with no language model or speech recognition in the call. The dialer
  places it through the gate: calling hours, opt-outs, and two calls a day per number.
- Whoever answers hears that it is an automated call, to ignore it if they did not ask,
  and to press 9 to stop every call from Voxa to that number.
- The code is stored only as a hash, and sealed in the plan while the call runs.
- **Changed:** 422 answers no longer repeat what was sent: it may be a PIN or a code.
- Fixed: importing the scheduler or the connectors first failed on an import cycle.

### Added (B7 actions for business agents)
- agents: a section where the owner chooses what an agent may do for callers, in English
  and Hindi. **Changed:** weather, flights and payment links are now off for callers until
  switched on there; `calendar.free_busy` and `calendar.create_event` are the owner's alone.
- `appointment.find_times` and `appointment.book`: offer free times from the owner's Google
  Calendar, read one back, book it once. The owner is told (`appointment.booked`).
- Payment links for callers go to their own number, up to the owner's limit, in the owner's
  words. One person gets at most 2 a day from a workspace and 3 from the platform.
- People other than the owner are always asked before anything is changed or sent.
- `AgentConfig.caller_actions`: deploy the control plane and the worker together.

### Added (B1 business knowledge)
- Agents answer from PDF, Word, text and Markdown files, public web pages and
  questions with answers. Reading happens in the scheduler's slow job runner, in a
  process without secrets: 5 MB, 200 pages, 5,000 passages; 20 sources and 10
  waiting jobs per workspace.
- `knowledge.search` and `callback.request` on every call. Without an answer in the
  documents the agent offers a call back, which becomes a task and
  `callback.requested`. Hindi, Hinglish and English questions find either language.
- A passage without the noun the question is about ("hostel fee") is unsure, not an answer.
- One click adds a sample brochure of a fictional coaching institute, in English and Hindi.
- The approved fact sheet is in the prompt of every call, scheduled briefs included
  (`plans.facts_for`); where a PIN is asked for, only after it. Drafts keep only lines
  whose numbers are in the sources.
- api: `/knowledge/*`. dashboard: the Knowledge page. events: `knowledge.ingested`,
  `knowledge.failed`, `callback.requested`.
- Optional `embedder` service (`COMPOSE_PROFILES=embedder`): search by meaning with
  multilingual-e5-small. Everything works by words without it.
- `python -m bench.knowledge_latency`. New packages: `pypdf`, `sentencepiece`.

### Added (B3 leads)
- Every business call makes or updates a lead. The call analysis also reads how
  ready the caller is to buy; fixed weights turn that into a score of 0 to 100
  with its reason and a next step. Declined, booked, opted out and three missed
  calls in a row override it. Personal calls make no lead, self-demos one apart.
- The owner can change stage, tags and notes, pause follow-up and mark a lead lost;
  calls only move a lead forward. Changed weights score all open leads again.
- api: `/leads`, with CSV import (calls nobody) and export. Events `lead.created`,
  `lead.scored` and `lead.updated`; an import and changed weights send none.
- dashboard: leads list and lead page, in English and Hindi.

### Added (B2 agent builder)
- Describe the business in plain words, or pick one of six templates, and get a draft
  agent to edit (`/agents/new/wizard`, `/start/build`, English and Hindi). The owner's
  words are the agent's only facts. `BUILDER_DAILY_DRAFTS` a day; without the model
  the draft is the template.
- Quality check: simulated callers, played by the model, talk to the agent through the
  real engine, and the result says what went well and what to fix. No phone is dialled
  and tools only pretend. It stops at `SIM_RUN_USD`, can be cancelled, and goes on
  after a restart from the last stored call.
- An agent saved in the wizard is switched off until it is published.
- api: `POST /agents` takes `is_active`, and a `request_key` that makes a retry safe.
- api: `/builder/*`. `industry`, `purpose` and `business_name` of a draft are optional.
- events: `quality_check.completed`. Migration 0026: `sim_runs.owner_language`.

### Added (F8 inbound routing)
- routing: a number with `by_caller_id` brings each user to their own assistant. It asks for the
  PIN on the keypad first and knows nothing about them until then. Other callers are refused or
  meet the Voxa info agent (`unknown_caller_policy`). Set with `PATCH /admin/numbers/{id}`.
- phone numbers: `0…`, `91…`, `+91…` and ten digits are one number everywhere. Migration 0020
  merges contacts and opt-outs that were kept twice. Withheld callers no longer share a contact.
- **Changed:** numbers without `+` are read as Indian; others need `+` and their country code.
- caps: unverified calls on the shared number are 2 minutes, 5 a day per caller, paid by the platform.
- re-consent: a caller who had stopped all calls can ask the info agent to get them again.
  Blocks by an admin stay, and so does the one for the workspace they opted out of.
- api: `POST /personal/call-me`, `GET /numbers/{id}/selftest`, `GET /admin/numbers/{id}/selftest`;
  worker: `/reconsent`, `/worker/heartbeat`; the PIN answer can carry a new plan.
- scripts: `sip_trunk inbound-allow` restricts a trunk to the carrier's addresses, `inbound-status`
  shows them, and `sip_trunk update --number` works again. `scripts.inbound_number test` runs the
  self-test on the server. `scripts/diagnose_inbound.md` is the guide for an outage.

### Added (F3 compliance gate)
- gate: the real checks of ARCHITECTURE §6.2 replace the allow-everything stub. Anything
  missing or broken means no call. New codes `PROMOTIONAL_NOT_ALLOWED`, `GATE_ERROR`.
- **Breaking for existing setups:** calls to other people need an approved workspace and
  a number with a registration date and an outbound trunk; calls to yourself need
  `SHARED_DID` and a verified phone; campaigns are off (docs/HUMAN_TODO.md).
- budgets: booked before spending, per workspace and for the platform, for calls,
  browser calls and LLM use; kill switch and hourly spike breaker.
- opt-out: every phone call has `opt_out`. A clear yes to one fixed question stops all
  calls to that number; anything less stops the workspace that called.
- opt-out: requests are heard, and the question asked, in eleven languages. A "no" after a
  request does not take it back; undoing one needs fresh consent
  (`POST /compliance/dnc/{id}/consent`).
- **Budgets fit Rs 475:** $1.10 a day, $4.50 ever (`LIFETIME_CAP_USD`), 40 calls a day, 300 s a
  call, 5 at once, and $0 for calls to other people until an admin opens that pool. Values
  in an existing `.env` still win.
- inbound and browser calls are admitted, booked and audited like dialled ones; the kill
  switch and the breaker also stop LLM use and provider tests.
- a call nobody can account for keeps its booking instead of costing $0.
- a call costs at least its length times `CALL_COST_PER_MINUTE_USD`; a browser or inbound call
  whose worker died ends within a minute of its booked time.
- a call is charged for as long as the line was open, and a late report never lowers what the
  reconciler charged.
- opt-out: "doctor ko call mat karo" and "don't stop calling me" are none; "lose my number" is;
  "no, never" keeps a request that named a time. Examples: `tests/optout_phrases.txt`.
- opt-out: "take my number off your list" counts; "not before 5" and "I need no phone" do not.
- permits name the number to call from, which is sent to the carrier.
- verification: at most 3 calls a week to one phone, 5 by one account.
- **transfers are off** (`TRANSFERS_ENABLED`): nothing can end a transferred call.
- transfers: the model names `owner`, `front_desk` or `helpline`; the control plane
  decides, and only the carrier sees the number.
- consent: `ai_disclosure` and `recording` are "notified" only once the disclosure played.
- api: `/compliance/dnc`, `/compliance/audit`, `/compliance/consents`,
  `/compliance/check`, `/usage`; admin: `/admin/pools`, `/admin/dialing/pause|resume`,
  `/admin/platform-dnc`, `/admin/dnd/import`, `PATCH /admin/workspaces/{id}`,
  `PATCH /admin/numbers/{id}`; worker: `/optout`, `/calls/{id}/transfer`,
  `/calls/{id}/transfer-failed`, `/calls/{id}/disclosure-completed`.
- settings: `FREQ_CAP_24H`, `FREQ_CAP_7D`, `SELF_PHONE_DAILY_CALLS`, `WEB_DAILY_CALLS`,
  `CALL_COST_PER_MINUTE_USD`, `HELPLINE_DAILY_TRANSFERS`, `VERIFY_PER_*_WEEKLY`.

### Changed (F3 with F2)
- Every dial of the scheduler (briefs, retries, recurrence, refused wake-ups, run-now) passes
  the real gate. It puts a call off for limits and calling hours; an opt-out ends the brief.
- A brief that limits have put off for 8 days fails instead of being asked about for ever.
- No try of a wake-up or a reminder rings more than 15 minutes after the first was due. One that calling
  hours or its window would move ends as `MISSED`, and its owner is told.
- `brief_attempts.refused_at` alone says that a dial rang nobody.

### Added (P2 Connectors page)
- dashboard: `/connectors`, in English and Hindi: connect, test, reconnect and
  disconnect services, choose per tool whether the assistant asks first, and see what it
  did. Signing in to a service now returns there.
- api: tools in `GET /connectors` carry `agent_opt_in`.

### Fixed (connectors)
- `contact.resolve` says when only an address matched the name, instead of giving that
  person as the answer.
- A confirmation lasts 3 minutes from the end of the read-back, not from its start.
  `/internal/v1/tools/confirm` takes an optional `waited_s`; deploy the control plane
  before the worker.
- A failed look at the calendar, or a failed song search, no longer "may have gone
  through".

### Added (F4c, F4d Google)
- connectors: Google Calendar (list, free/busy, add), Google Contacts (find by name)
  and Gmail sending. Reading mail and drafts stay off (`GMAIL_READ`). Tested against a
  fake Google only; setup steps are in docs/HUMAN_TODO.md.
- api: one "Connect Google" sign-in for several services,
  `GET /connectors/google/oauth/start?service=…`. `/connectors/oauth/complete` also
  answers `connected` and `declined`, and `/connectors` a `group`.

### Added (C2 contracts for wave 2)
- Migrations 0017–0019: leads with score history, follow-up runs and policies;
  knowledge sources, passages and fact sheets; quality-check runs. Contacts that
  business agents have called become unscored leads. `call_briefs.lead_id` is a
  foreign key now. 0018 creates the `pg_trgm` extension.
- Schemas, routes, jobs, tools and settings of P1, P3, B1, B2, B3 and the Google
  Calendar, Contacts and Gmail connectors, each in files of its own
  (ARCHITECTURE §15.3 says who owns what). None can be reached until it is built.
  `python -m control_plane.api.planned` prints the OpenAPI schema with all of them.
- A separate runner for background work that takes minutes, one job at a time.
- Messages to the owner for a claimed phone number, an unreadable document, a
  promised call back and a finished quality check.

### Changed (C2)
- api: `/personal`, `/leads`, `/knowledge` and `/builder` answer 404 instead of 501.
  `GET /webhooks/event-types` leaves out events that nothing sends yet.
- dashboard: pages that are not built are gone from the menu and answer 404; they
  used to show "coming soon".

### Added (F2 scheduler)
- A `scheduler` service places every call, 512 MB. The control plane no longer
  does under Docker Compose. It is healthy only while all its loops work, and
  pings `HEALTHCHECK_PING_URL`.
- Calls with `scheduled_at` are placed when their time comes. Nothing did before.
  Old ones without a brief end as `expired`; 0009 made drafts of them.
- Briefs are dialled by priority, people's own calls first, with half of
  `MAX_CONCURRENT_CALLS` kept for those and at most 3 per workspace in one round.
- Retries with backoff inside calling hours, recurrence across clock changes, and
  cancel at any moment of a dial (`briefs/cancel.py`).
- api: `POST /briefs/{id}/run-now` dials at once, also outside the brief's own window
  (`scheduler.dialer.fire_now()`). Cancelling a brief again hangs up again.
- events: `brief.dialing`; `brief.completed` once per brief, after its last call.
- Migration 0014: `call_briefs.priority`, `deferred_since`, `failing_since`,
  `occurrence_at` and `series_version`, `brief_attempts.refused_at`.
- Editing, pausing or cancelling a series reaches the call already made for it,
  as the table in ARCHITECTURE §5.5 says. None is dropped without a notice.
- The health ping also stops when the job, notification, event, webhook or
  retention loop hangs. LiveKit being away no longer holds up the reconciler.
- Workspaces take turns for free lines. Browser and inbound calls leave the
  personal reserve alone too, and are refused when the other lines are busy.
- Wake-ups the carrier has no channel for are tried again for 15 minutes.
- The AI disclosure is spoken in every language an agent can speak. Calls of
  workspaces that are not approved end after 5 minutes.

### Changed (F2 scheduler)
- api: `scheduled_at` on `POST /calls` needs a UTC offset. The dashboard sends one.
- `MAX_CONCURRENT_CALLS` is enforced.

### Fixed (F2 scheduler)
- deploy: a rollback stops, or names, services the older release does not have.
- logs: database and validation errors no longer quote rows or brief contents.
- worker: a call the engine gave up just before the line closed unanswered left a
  second report behind, which could be delivered first.

### Added (F7 pipeline)
- stt: admins are warned (sidebar, Settings, Agents) when speech recognition has
  no backup. A Deepgram key under Credentials switches it on from the next call,
  also for agents saved with Sarvam alone.
- engine: after 8 s of caller audio that no STT stream could take, or 10 s of voice
  into streams that keep breaking, the agent makes one more attempt; if that fails too
  it apologises in the call's language and hangs up, and the call is recorded as
  failed. Reconnecting never stops before that, waits at most 2 s between attempts
  (was 15 s), and a stream open for 10 s counts as working.
- dashboard: provider warnings are translated, and unknown or missing ones no
  longer break the page.
- bench: `bench.live_latency` (real providers, behind a flag and a spending cap)
  and `bench.worker_load` (CPU and memory per call). See docs/LOAD.md.
- metrics: `lone_backchannels`, also logged.

### Fixed (F7 pipeline)
- stt: a chain whose backup had no key never went back to Sarvam after a short
  drop, and the caller stayed unheard. Links without a key are left out.
- stt: Deepgram streams no longer ask for language detection, which exists only
  for recordings. Hindi and English are followed together, other languages by name.
- chain: with every provider benched by its circuit breaker, they are tried anyway.
- engine: a first STT connection that fails is tried once more.

### Changed (F5 follow-ups)
- jobs: the most urgent first, then workspaces take turns, so one's backlog
  never delays another's. Finished jobs are deleted after `JOB_RETENTION_DAYS` (30).
- notify: security alerts pass everything else; at most 20 messages per hour,
  workspace and channel, then one that says the rest is held back.
- events: admins can replay dead events (API or `python -m scripts.replay_events`).
- briefs: at most 20 actions per brief with nested follow-ups, 1000 per bulk request.
- webhooks: the limit of 3 requests per workspace holds over all processes, and an
  outage on our side no longer switches endpoints off.
- migration 0016.

### Added (W0-4 engine follow-ups)
- engine: `VoiceSession(await_answer=)` with `mark_answered()` / `answered_at`.
  While the phone rings nothing is spoken, heard or timed.
- engine: `VoiceSession(first_message_interruptible=, extra_context=)`,
  `set_pin_capture()`, `add_system_note()`; events `call.answered` and
  `disclosure.completed`.
- engine: STT cost, by audio streamed (`cost.stt`, `stt_audio_s`).
- tools: `ToolConfig.json_schema` and `ToolConfig.connector_tool`. Tool names
  that LLM APIs reject (`calendar.create_event`) are mapped to safe ones.
- briefs: `CallPlan.from_wire()`, used by the worker, ignores unknown fields.
- worker: acts on the plan's `first_message` and `extra_context` instead of
  refusing the call.
- worker: a dialled call whose `sip.callStatus` is not `active` within 45 s is
  hung up and reported failed, and so is one that closes before the answer
  (it was `completed`). Audio alone (ringback) is not an answer.
- sim: STT sockets close when idle, transcribe only audio they received, and can
  be slow to open (`Latency.stt_connect_s`); `ring_s` in scenarios.
- sim: outbound calls wait for the answer like the worker's, and honour the
  plan's first message and `extra_context`.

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
- engine: after a ring of 10 s or more the agent could be deaf for the whole
  call. STT is opened at the answer, with caller audio kept until it is ready,
  and a stream the provider closes is replaced (next provider if it keeps
  failing) instead of being given up on.
- engine: speaking over a silence prompt stopped the monitor loop, and with it
  the silence hangup and the maximum duration.
- engine: "theek hai", "uh-huh", "haan haan haan" and similar no longer
  interrupt. New default phrases do not reach agents already saved.
- engine: a "haan" in the last second of a question, or after it, is the answer.
  One said before the caller had heard what was asked never is. If noise hides
  when it was said, the agent repeats the question (at most twice in a row)
  instead of ignoring the caller.
- engine: bursts of noise no longer hold a lone "haan" open for up to 30 s
  (`max_turn_ms`). Other turns end as before.
- engine: logs the STT lag of each turn (end of speech to the final).
- engine: no silence prompts during PIN capture, which now expires; key presses
  reset the idle clock.
- worker: a call the engine ends is hung up on the callee's side too, once the
  closing line has played. Not after a transfer; a failed transfer is no longer
  recorded as one.
- worker: enforces the plan's `max_duration_s`.
- sim: a worker exception while the phone rings fails the test instead of
  storing `busy`; an agent-ended call must close its session; a second SIP
  outcome from the dialer is refused; `gethostbyname` is blocked too.
- ci: `lint_bans` sees `_dispatch` through relative imports.

### Added (F5 briefs and events)
- api: `/briefs…` (create, edit, schedule, pause, cancel, run now, rerun, bulk,
  presets), `/webhooks…`, `/events`, `/admin/events`. Only run now dials.
- briefs: a finished call is judged against its brief's goal, fields and price
  limit, and `on_complete` actions run once each.
- events: outbox in the same transaction as the change, without PINs, keys or
  tokens; dispatched once and only within the workspace.
- webhooks: signed, sent to public, pinned addresses, retried for about 15 hours,
  then `dead`. A repeat keeps its event id and has a higher attempt number.
- events and webhooks: workspaces take turns, so a bad event, a backlog or a slow
  endpoint of one never holds up another. Bad events end as dead, endpoints that
  are always slow are switched off.
- retention: `EVENT_RETENTION_DAYS` (90) and `WEBHOOK_RECEIPT_RETENTION_DAYS` (180).
- migration 0015.
- notify: Telegram, email and the open dashboard, for locked PINs, broken
  connections, payments, failed wake-ups and more. Operators hear of dead jobs.
- hooks: Razorpay payments are recorded instead of answered with 503.

### Added (F4 connectors)
- connectors: framework (accounts, policies, confirmation, audit) and the first
  seven: Razorpay payment links, Telegram, weather, flight status, webhook,
  Google Sheets, Spotify. Tested against fakes of the documented APIs only.
- api: `/connectors…`, `/tool-policies`, `/tool-audit`, `/hooks/razorpay/{id}`,
  `/hooks/telegram`; worker only: `/tools/execute`, `/tools/confirm`,
  `/calls/{id}/pin`.
- security: OAuth bound to the user, the browser and one use; keypad PIN with
  lockout; signed outbound requests to public, pinned addresses only.
- engine: read-backs are spoken by the engine and answered by the caller, never
  by the model. One clear yes, begun after the whole question was heard, runs
  one action once. Anything else is asked again; an early "no" cancels.
  Connector tools reach calls once the W0-4 follow-ups are merged.
- connectors: an action whose answer was lost is reported as "may have gone
  through" and never retried.
- connectors: `CONNECTOR_SPOTIFY` (off) and `CONNECTOR_WEATHER` (on); see
  docs/HUMAN_TODO.md for the terms behind them.
- connectors: the platform's Razorpay test account stops at 30 links in total.
- agents: `third_party_tools` lists connector tools an agent may use with other
  people; `sheets.append_row` needs it.
- pin: failures expire after 24 hours, forged caller IDs cannot lock the owner
  out of calls we place, and each lock emits `pin.locked`.
- dashboard: `/connectors/callback`; the proxy passes the `voxa_oauth_nonce`
  cookie on the OAuth routes.

### Added (W0-3 call lifecycle)
- Every outbound call goes through a journalled dial: a phone is dialled at most
  once, whatever crashes. A reconciler ends calls nobody reports on.
- Calls end as `busy`, `no_answer`, the new `declined`, or `failed` by their SIP
  code. Campaigns and bulk retry no longer call people who declined, who were
  answered, or whose outcome is unknown.
- The worker hangs up after 45 s without an answer, sends a heartbeat, and keeps
  the final report on a volume (`WORKER_SPOOL_DIR`) until it is stored.
- Usage ledger per call, and a job queue in Postgres.
- deploy: stopping the worker lets running calls finish, in development too.
- monitor: a stream that fails is always closed, so the dashboard reconnects.
- api (worker): `POST /internal/v1/calls/{id}/started`, `/not-answered`, `/heartbeat`.

### Changed (W0-3 call lifecycle)
- `POST /calls` answers `queued`, not `dialing`: the dial runs in the background
  (`BACKGROUND_LOOPS`). `concurrency` on batches is ignored.
- `/ended` answers 200 after the record is stored, not 202 before. A repeated
  report changes nothing. `/plan` answers 404 without a plan, 409 after the end.
- Summaries are written by the control plane after the call (`ANALYSIS_LLM`), within
  the workspace's daily budget.
- Retrying a call twice returns the first retry. Hanging up an ended call is 400.
- `livekit-api>=2.0.1`. Older versions could repeat a dial.

### Added (F6 dashboard shell)
- dashboard: new shell driven by `lib/nav.ts`, with Voxa Personal, Voxa
  Business, Account and Admin sections, and a drawer menu on small screens.
  Pages not built yet say so.
- dashboard: English and Hindi interface (next-intl). Menu, home, usage,
  sign-in and page headings are translated; the inside of older pages is not.
- dashboard: home page with first steps ticked from real data, and
  `/account/usage`, which shows limits once `GET /usage` exists.
- dashboard: "+91 numbers only in this beta" on the landing page and wherever a
  number is typed. Times name the browser's time zone.

### Changed (F6 dashboard shell)
- dashboard: a failed request shows an error with a retry, not an empty list.
- dashboard: dialogs hold keyboard focus, and form labels name their fields.
- dashboard: sign-up leads to the home page. The plan and payment steps and the
  made-up trial balance are removed; samples on the landing page are labelled.
- dashboard: Manrope is in the repository, so builds do not need Google.
- ci: dashboard lint failures now fail the build.
- **Security:** next 16.1.6 to 16.5.3, which closes the published proxy bypass
  and denial of service advisories. `npm audit` reports nothing.
- dashboard: admin pages, provider setup and "Test chain" are for platform
  admins. Others see a notice, and those pages send no request.
- dashboard: the browser's time zone is sent as `X-Timezone`.
- dashboard: charts are drawn at the size they are shown, so phones can read them.
- dashboard: `/legal` says no terms are published yet, instead of a 404. The
  planned price is off the landing page.
- dashboard: people the API refuses at sign-up (`signup_closed`, `signup_limit`)
  are told why. Only admins can add webhook tools.
- dashboard: the first steps on the home page ignore the personal assistant and
  count browser calls only. Voices opens on the voice service new agents use.
- dashboard: the landing page no longer claims customers, call recordings,
  working hours or daily limits.
- **Security:** pages with a file extension in the path (`/agents/x.png`) need a
  session too.

### Added (F1 public access and deployment)
- docker: `docker-compose.prod.yml`, the production stack. Caddy with automatic
  HTTPS is the only service with a published port, `/internal` answers 404, and
  forged client-address and internal headers are dropped. `ENVIRONMENT` and
  `AUTH_PROVIDER` are pinned, so a copied `.env.example` cannot open the API.
  Replaces the server's `docker-compose.override.yml`.
- docker: CPU and memory limits that favour the worker. Stopping the worker now
  waits up to 16 minutes for running calls.
- docker: **the production database uses a new volume**, filled from a dump. The
  first deployment's volume is kept for rollback.
- docker: the development file publishes the dashboard (3000) on loopback only.
- docker: `.dockerignore` files, so `.env` files never reach a build.
- deploy: scripts for the first upgrade, routine deploys, rollback, nightly
  backups and restore, and a preflight check. Runbook: `docs/DEPLOY.md`.
  Routine scripts refuse while the server still runs the first deployment, and
  rollback returns to the last release that passed the smoke test, also when it
  passed only on a later `deploy/smoke.sh`. Interrupted scripts say what state
  things are in; a deploy that changed nothing yet restarts the old release.
- deploy: containers cannot reach the cloud metadata server
  (`deploy/block_metadata.sh`); the runbook removes the VM's service account.
- scripts: `schema_check` compares an unstamped database with the migrations.
- ci: `Stack` workflow: the Caddyfile with a real Caddy, and the first upgrade,
  deploy, restore and rollbacks with real containers.
- deploy: an interrupted deploy waits for the stop under way before it restarts
  the old release. Before, it could report success just before the worker exited.
- ci: failed tests, and the failing step of the `Stack` run, are named in
  annotations, readable without signing in.

### Added (W0-T tenancy)
- Every account has its own workspace. A guard on the database session confines
  each request to it and fails closed: no scope, no query. Raw SQL on tenant
  tables is refused, and so are links to another workspace's rows.
- First sign-in creates a sandbox workspace with a profile, default tool
  policies and an unconfigured personal assistant.
- api: `GET /me`. Another workspace's id answers 404 everywhere.
- `scripts.make_admin` and `scripts.claim_default_workspace`. Existing data is
  in `default` until it is claimed (docs/HUMAN_TODO.md).
- tests: isolation matrix over every mounted route; a new route fails it until
  registered in `tests/isolation/registry.py`.

### Security (W0-T tenancy)
- Guard: an `OR` in a raw SQL fragment cancelled the workspace filter. Raw
  fragments, word operators, `FULL JOIN` and writes inside a SELECT are refused
  in a tenant scope, and every query block needs its own filter.
- Guard: links are checked in upserts, `execute(update(...), params)` and
  relationships without a backref. A flushed attribute cannot be a subquery.
- Guard: a tenant scope cannot change its own admin flag or trust level, read
  `platform_dnc`, `pin_attempts` or `rate_limits`, or use a job key another workspace could guess.
- Webhook tools on agents are for platform admins: a user's could make the
  worker request any address, the cloud metadata server included. Saved ones are
  left out of the call. All of them go through `core.utils.outbound`: HTTPS,
  public addresses (not site-local IPv6 or 6to4 relays), no redirects, 1 MB.
- Model and voice ids are checked before they go into a vendor's URL path
  (ElevenLabs, Gemini, Azure): text with `../` could send the platform's key to
  another endpoint. Azure voice markup is escaped.
- Disabling a user or suspending a workspace ends its monitor streams within 20
  seconds and voids unused tickets.
- `scripts.claim_default_workspace` shows whose account it is and asks first.
- An unexpected duplicate answers 409 without the database's message.

- `SIGNUP_OPEN` and `MAX_NEW_WORKSPACES_PER_DAY` now work. Outside local
  development sign-up is closed unless `SIGNUP_OPEN=true`;
  `SIGNUP_ALLOWED_USERS` lets named people in (docs/HUMAN_TODO.md).

### Changed (W0-T tenancy)
- **Breaking:** `/credentials*`, `/providers/health*`, `/providers/test-chain`,
  `/providers/profiles*`, `POST` and `DELETE /numbers` and
  `/numbers/telephony/inbound-status` are under `/api/v1/admin` and need a
  platform admin.
- **Breaking:** `ADMIN_API_KEY` opens `/admin` routes only. Admins see their own
  workspace elsewhere, like everyone. Organisations in a token are ignored.
- The live monitor shows a workspace its own calls only; events for a call that
  does not exist are dropped.
- **Breaking:** a number answers only with an agent of its own workspace. The
  shared DID, which 0007 moved to `platform`, refuses calls until F8.
- Users see whether an agent is ready, not which provider key is missing.
- scripts: `seed`, `make_test_agent` and `simulate_call` take `--workspace`.

### Fixed (W0-T tenancy)
- An agent's provider options could send the platform's API key to a server of
  the user's choosing (`base_url`, Azure `region`).
- A name over 160 characters in a token failed every request of that user.

### Changed (W0-6 CI and deployment)
- docker: control-plane, worker and migrate share the image
  `voxa-ai-app:local`. Before, `docker compose build` skipped `migrate` and a
  deploy could run an old one.
- docker: `MIGRATE_DATABASE_URL` (schema owner) reaches only `migrate`; it is
  blanked for control-plane and worker.
- docker: postgres is an optional dependency (`required: false`), so an
  override that puts it behind a profile no longer makes every compose command
  fail. Needs Docker Compose 2.20.2+.
- ci: new checks for import directions (`lint-imports`, contracts in
  `pyproject.toml`) and project lint bans (`python -m scripts.lint_bans`).
- ci: isolation and benchmark jobs.
- tests: the stamp-verify and role-split tests also run on a real `create_all`
  schema (`tests/fixtures/legacy_create_all.sql`).

### Changed (W0-2 secure access)
- **Breaking, deploy together:** the control plane and the worker must be the
  same version. LiveKit job metadata is now only `{call_id, call_token}`; the
  worker fetches the plan and provider keys from `/internal/v1`. Both need
  `SERVICE_TOKEN`.
- **Breaking:** outside development the control plane refuses to start without
  Clerk, `AUTH_ISSUER`, `AUTH_AUTHORIZED_PARTIES`, `SERVICE_TOKEN` and
  `PROXY_SECRET`. `/docs` and `/openapi.json` are development only.
- **Breaking:** any `ENVIRONMENT` except `development`, `dev`, `local` and
  `test` is production, for the schema and `MASTER_KEY` checks too: `staging`
  no longer migrates itself. The Docker image defaults to production.
- **Breaking:** `API_KEY` is accepted nowhere. Scripts use `ADMIN_API_KEY`. An
  install that still sets it without Clerk refuses to start, because it would
  otherwise have become open.
- docker: port 8000 is published on loopback only. Without a reverse proxy, the
  live monitor works only from a browser on the same machine.
- dashboard: shared `/try/<agent>` links need a sign-in.
- api: every route needs a signed-in user, except `/health` and
  `GET /api/v1/public/meta/languages`. `/meta` and `/monitor` were open.
- api: worker routes moved from `/api/v1` to `/internal/v1`: inbound resolve,
  VAD chunks, monitor ingest. `POST /monitor/ingest/event` became
  `POST /internal/v1/calls/{id}/ended` and needs that call's token.
- api: `POST /monitor/tickets` issues the single-use ticket that
  `WS /monitor/stream` now requires. The dashboard's `/api/ws-url`, which
  handed the API key to any visitor, is gone.
- api: `GET /meta/health` reports `auth_mode` instead of `api_key_set`.
- auth: Clerk tokens must carry an `azp` from `AUTH_AUTHORIZED_PARTIES`.
- dashboard: the proxy forwards the user's JWT and an allowlist of headers, and
  holds no API key. Pages other than the landing and sign-in need a session.
- calls: room names no longer contain the phone number. Calls are committed
  before they are dispatched.
- worker: a call it cannot start is reported as failed and hung up, instead of
  leaving the caller in silence.
### Added (W0-5 simulated calls)
- sim: `core/sim` runs whole calls through the real engine in virtual time, with
  scripted Hindi, Hinglish and English callers, silence, interruptions, DTMF and
  provider outages. Scenarios are YAML; run them with `python -m core.sim`.
- sim: `control_plane/sim` has the `fake` dial backend with scripted outcomes, an
  in-memory attempt journal, crash points for every journal step, and a headless
  call from compliance gate to stored record. It refuses to run in production.
- bench: `python -m bench.engine_latency --check` gates modelled engine latency at
  +20 ms. CPU cost is advisory unless the base was measured in the same job.
- engine: dataclass timestamps resolve `time.*` when called, so a virtual clock
  applies to them. No behaviour change.
- docs: `docs/SIM_HARNESS.md`.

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
