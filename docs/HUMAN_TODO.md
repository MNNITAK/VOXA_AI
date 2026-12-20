# Things only the owner can do

Agents add items here when blocked; the owner ticks them off. Never paste secrets
into this file: put them on the server (`~/voxa_ai/.env`) or in the dashboard vault.

## Needed soon

- [ ] **Domain name.** Buy or pick one. Then point **one** DNS A record, e.g.
      `app.<domain>`, at the server IP `34.93.115.246`; the dashboard and the API share it.
      No AAAA (IPv6) record. In GCP, reserve that IP as *static* first, or it can change
      when the VM restarts. HTTPS certificates are automatic (Caddy).
- [ ] **GCP firewall.** Allow TCP 80 and 443 from anywhere and TCP 22 only from your own
      IP (or through IAP: `35.235.240.0/20`). Delete rules that open anything else, such as
      3000, 5432 or 8000.
- [ ] **Follow [DEPLOY.md](DEPLOY.md)** for the first upgrade, once the items in this
      section are done. Restricting sign-up in Clerk is part of its step 0 and required
      before the cutover. Copy the first dump off the server and the whole `.env` into a
      password manager, as it says.
- [ ] **Take Google's default service account off the VM.** It can read the project's
      storage and nothing in Voxa needs it. The VM must be **stopped**, so no calls, and its
      IP reserved first. From your own computer:
      `gcloud compute addresses create voxa-ip --addresses=34.93.115.246 --region=asia-south1`
      `gcloud compute instances stop voxa-server --zone=asia-south1-a`
      `gcloud compute instances set-service-account voxa-server --zone=asia-south1-a --no-service-account --no-scopes`
      `gcloud compute instances start voxa-server --zone=asia-south1-a`
      DEPLOY.md step 0 explains this, and the variant to use with a backup bucket.
- [ ] **Backups off the server.** A *private* GCS bucket with a 30-day delete rule, and a
      service account that can only add files to it: commands in DEPLOY.md step 0, done in
      the same stop of the VM. Set `BACKUP_GCS_BUCKET`. Create a daily check
      at healthchecks.io and set `BACKUP_PING_URL`, so someone hears when backups stop.
- [ ] **Alarm for the scheduler.** No wake-up rings while it is down. At healthchecks.io create a
      second check, period 1 minute, grace 5 minutes, and choose how it reaches you. Put its URL in
      `.env` as `HEALTHCHECK_PING_URL`, then run `docker compose up -d scheduler`.
- [ ] **Clerk account for Google sign-in.** Create an application at clerk.com, enable
      only "Google" as a sign-in method. Send Claude the *publishable key* (`pk_...`, not
      secret) and put the *secret key* (`sk_...`) on the server yourself:
      `ssh ubuntu@34.93.115.246` then add `CLERK_SECRET_KEY=...` to `~/voxa_ai/.env`.
      The new version does not start in production without Clerk.
- [ ] **Keep strangers out until you open the beta.** In the Clerk dashboard, switch on
      the allowlist (Restrictions) and add the Google addresses you invite.
      The API keeps new people out as well, until `SIGNUP_OPEN=true` in `.env`. To let one
      person in, yourself first, put their Clerk user id in `SIGNUP_ALLOWED_USERS`
      (comma-separated) and restart: `docker compose up -d control-plane`.
- [ ] **Claim your existing data, right after that deploy.** Everything made so far is in
      a workspace no sign-in leads to, so your dashboard looks empty at first:
      1. Sign in to the dashboard once with your own Google account. It says sign-up is
         closed. Copy your user id from Clerk (Users, your account, `user_...`), set
         `SIGNUP_ALLOWED_USERS=user_...` in `.env` and restart the control plane.
      2. Reload the dashboard. Create nothing yet.
      3. On the server, in `~/voxa_ai`:
         `docker compose exec control-plane python -m scripts.claim_default_workspace user_...`
         It shows whose account that is. If it is yours, type `yes`.
      4. Reload the dashboard: your agents, calls and numbers are there, and so is the
         Admin menu. If the command says "refused", nothing was changed; it says why.
      The number in `SHARED_DID` belongs to the platform after this deploy, not to one agent.
      "Set up the shared number" below says how to reach your assistant through it.
      To make someone else an admin: `python -m scripts.make_admin user_...` (same way;
      `--revoke` undoes it).
- [ ] **Access settings on the server** (`~/voxa_ai/.env`), before that deploy:
      - `docker-compose.prod.yml` sets `ENVIRONMENT`, `AUTH_PROVIDER`,
        `AUTH_AUTHORIZED_PARTIES` and `TRUSTED_PROXIES` itself. DEPLOY.md lists the rest.
      - `SERVICE_TOKEN` and `PROXY_SECRET`: two different new values, each from
        `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
      - `AUTO_PROVISION_WORKSPACE=true`, `AUTH_ISSUER=<Clerk Frontend API URL>`,
        `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_...`.
      - Delete `API_KEY`. The old dashboard sent it to browsers, so treat it as
        public: do not reuse its value for anything. While it is set without Clerk,
        the API refuses to start.
- [ ] **Try a real sign-in before that deploy**, with the real Clerk keys: sign in with
      Google, open Agents, then hard-reload the page (Cmd+Shift+R). Both must load data.
      So far only made-up keys were tested. We refuse tokens that do not name the site
      they were issued to (`azp`), and Clerk may leave that out of some cookie sessions;
      that would show up as being signed out, or errors, after the reload.
- [ ] **Shared "try my agent" links** (`/try/<agent>`) now ask the visitor to sign in.
      Tell anyone you sent one to.
- [x] **Vobiz inbound.** Calls have reached LiveKit and been answered since 19 December 2026.
      If it ever stops: `scripts/diagnose_inbound.md`.
- [ ] **Set up the shared number, after deploying F8.** It then brings each user to their own
      assistant, so your own calls to it are refused until you have done this:
      1. Your phone must be a verified phone of your account, and you need a PIN. Set both under
         Personal, Settings: we call you and speak a code. That needs `SHARED_DID` and
         `SERVICE_TOKEN` in `.env`, and works between 9 in the morning and 9 at night.
      2. Decide who answers strangers. They are refused unless you let the Voxa info agent do it.
         On the server, in `~/voxa_ai`:
         `docker compose exec control-plane python -m scripts.inbound_number strangers +918071582859 info_agent`
      3. `docker compose exec control-plane python -m scripts.inbound_number test +918071582859`:
         no line may say FAILED. Then call, type your PIN and `#`, and test again: `keypad` must
         say OK.
- [ ] **How many calls at once does Vobiz allow?** Ask Vobiz support: "How many concurrent
      channels does our account have, in and out together, how many new calls per second, and
      which SIP code do you send when they are used up?" Every wake-up that rings at the same
      moment needs one. Set `MAX_CONCURRENT_CALLS` in `.env` to that number or lower. Half of it
      is kept for wake-ups, so 50 people waking at 07:00 need 100 channels.
- [ ] **Have the AI disclosure read by native speakers** before calling in a language other than
      English or Hindi: `control_plane/briefs/wording.py`, two sentences per language.
- [ ] **Have `ANSWERING` in `control_plane/briefs/wording.py` read by native speakers:** how an agent
      that is called says it is an AI.
- [ ] **Have the openings of reminder, wake-up and daily calls read by native speakers.** Same file
      (`_REMINDER`, `_WAKEUP`, `_MORNING`, `_EVENING`), one or two sentences each: Bengali, Gujarati,
      Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil, Telugu, and a look at the Hindi. Only people who
      asked for these calls hear them, so this does not block the beta.
- [ ] **Restrict the inbound trunk to Vobiz's IPs, before launch.** Inbound works, so do it now:
      1. Ask Vobiz support for the complete list of their SIP *signalling* IP addresses or
         ranges, and to tell you before it changes.
      2. LiveKit Cloud → Telephony → SIP trunks → the inbound trunk → edit → *Allowed
         addresses*: enter them all. Do not recreate the trunk. Or with a command:
         docs/TELEPHONY.md, "Who may send us calls".
      3. Call the number from a normal phone: it must still connect. If it does not, undo
         the change and ask Vobiz which address they sent from.
- [ ] **Rotate keys pasted in chat:** Sarvam, Groq, LiveKit API secret, Vobiz SIP
      password (`voxa`). Create new ones, then ask Claude for the one-line update commands.
- [ ] **Required CI checks.** In GitHub branch protection for `main` and `integration`,
      require: *Python tests (Postgres) 1/4* to *4/4*, *Image builds and boots*, *Ruff, lint bans,
      import contracts*, *Dashboard lint + build*, *Secret scan (gitleaks)*, *Engine latency benchmark
      (offline)*, *Isolation matrix*. If you already required *Detect optional suites*,
      remove it: that job is gone, and a check that never runs blocks every merge.

- [ ] **Groq key for call summaries.** Summaries now run in the control plane on
      `ANALYSIS_LLM` (Groq by default). Without a Groq key in admin credentials or the
      environment, calls work but their summary and outcome stay empty.
- [ ] **One real busy, declined and no-answer call** through Vobiz after the next deploy,
      to check which SIP codes it sends. The call page shows the result.

- [ ] **Before the compliance gate is deployed** (until then every call is refused):
      - Set `SHARED_DID` in `~/voxa_ai/.env` to the Vobiz number, e.g. `+9180...`. Calls to
        your own verified phone come from it.
      - **To call anybody else**, a number must belong to the workspace, be registered and have
        an outbound trunk, and it must not be the `SHARED_DID` one. As admin:
        `PATCH /api/v1/admin/numbers/<id>` with
        `{"registered": true, "registration_ref": "<operator or DLT reference>", "outbound_trunk_id": "ST_..."}`,
        then `PATCH /api/v1/admin/workspaces/<id>` with `{"trust_level": "approved"}`.
        Only mark a number as registered when the operator has confirmed it.
- [ ] **Budgets.** The defaults fit Rs 475: $1.10 a day and $4.50 ever, then everything stops.
      - If `~/voxa_ai/.env` was copied from an older `.env.example`, delete these lines there,
        or the old, larger limits stay: `POOL_*_USD`, `GLOBAL_DAILY_CALLS`,
        `GLOBAL_HOURLY_SPIKE_USD`, `SELF_DAILY_USD`, `MAX_CALL_SECONDS`, `MAX_CONCURRENT_CALLS`.
      - **After every top-up**, raise the lifetime cap by at most what you added:
        `PUT /api/v1/admin/pools` with `{"lifetime": 9}`. You are warned at 50 % and 80 %.
      - The budget for calls to other people is 0. Open it with `{"approved": 0.5}` there.
        Calls *to* an approved workspace's number draw from it too.
      - Check `CALL_COST_PER_MINUTE_USD` (0.03) against a Vobiz bill: if a minute costs more,
        the real spend is higher than what is counted.
- [ ] **Know this before you share the link: a few accounts can stop calls for everybody.**
      More than $0.75 in an hour pauses all calls, and three or four sandbox accounts can
      spend that. It protects the balance, so it stays for the beta.
      - You get an admin alert, and `GET /api/v1/admin/pools` shows the state.
      - To go on: suspend the accounts if it was abuse (`PATCH /api/v1/admin/workspaces/<id>`
        with `{"trust_level": "suspended"}`), then `POST /api/v1/admin/dialing/resume`. Calls stay
        paused until you do.
- [ ] **Leave `TRANSFERS_ENABLED` off.** After a transfer nothing of ours can end the call, so
      one could drain the balance. It also covers the helpline (14416); the agent can only say
      that number.
- [ ] **Opt-out phrases and questions** (`core/nlp/optout.py`) in Tamil, Telugu, Bengali, Marathi,
      Gujarati, Kannada, Malayalam, Punjabi and Odia: have a native speaker of each read them.
- [ ] **Campaigns, recalls and surveys stay off** until all of this is done: DLT registration;
      the DND register from TRAI (NCPR) as a CSV, imported with
      `curl -X POST ".../api/v1/admin/dnd/import?file_date=YYYY-MM-DD" --data-binary @ncpr.csv`
      and again for every new file; then `COMPLIANCE_ALLOW_PROMOTIONAL=true`.

- [ ] **Azure OpenAI (optional).** In Azure AI Foundry deploy a model, copy the resource's endpoint and key,
      and add them under Admin → Providers & keys → Azure OpenAI with the deployment's name and its two prices
      from your Azure price sheet. Press Verify. Then choose it in an agent's LLM chain, or set
      `ANALYSIS_LLM=azure:<deployment>`. Compare first with `python -m bench.llm_compare` (docs/LOAD.md).

## Needed for connectors (later waves)

Replace `<domain>` with the dashboard's domain and `<api>` with the API's public
address. Values go in `~/voxa_ai/.env` on the server. Until a value is set, that
connector shows as "not set up" and nothing else is affected.

- [ ] **Public address.** Set `PUBLIC_BASE_URL=https://<domain>`. Google and Spotify
      send people back to `https://<domain>/connectors/callback`, so this must be the
      dashboard's address.
- [ ] **Google: Calendar, Contacts, Gmail sending and Sheets.** About 20 minutes, in a
      **new Google project of its own**, not in **VOXA AI**. Google's limits for apps it
      has not verified count per project, and VOXA AI serves Clerk sign-in: kept apart,
      they can never stop anybody from signing in. Change nothing in VOXA AI.
      1. console.cloud.google.com → project list at the top → **New project**, name
         `Voxa connectors` → Create, and make sure it is the one chosen at the top for
         every step below. Then APIs & Services → Library. Enable these four: **Google Calendar API**, **People API**,
         **Gmail API**, **Google Sheets API**.
      2. Google Auth Platform → Get started: app name `Voxa AI Connectors`, your support
         address, audience **External**. Then **Branding**: home page `https://voxa.voidcraft.work`, a
         link to your privacy policy, authorised domain `voidcraft.work`.
      3. Google Auth Platform → **Data access** → Add or remove scopes → paste these under
         "Manually add scopes", then Add to table, Update and **Save**:
         `https://www.googleapis.com/auth/calendar.events`
         `https://www.googleapis.com/auth/contacts.readonly`
         `https://www.googleapis.com/auth/gmail.send`
         `https://www.googleapis.com/auth/drive.file`
         Add no other Gmail scope: reading and drafts need a yearly security assessment.
      4. Google Auth Platform → **Clients** → Create client → **Web application**, name
         `Voxa connectors`. Leave "Authorised JavaScript origins" empty. Under
         "Authorised redirect URIs" add exactly
         `https://voxa.voidcraft.work/connectors/callback`
         and for local work also `http://127.0.0.1:3000/connectors/callback`.
         Create, then copy the client ID and the secret: the secret is shown only now.
      5. Google Auth Platform → **Audience**: user type External, status **In
         production** (Publish app if it says Testing). In Testing, every connection
         stops after 7 days.
      6. On the server set `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` in
         `.env` and deploy. `DOMAIN` must be `voxa.voidcraft.work`. Leave `GMAIL_READ=false`.
      7. Try it. In the dashboard open **Connectors**, tick the Google services and press
         **Connect**. Google warns that the app is not verified: Advanced → Go to
         Voxa AI Connectors. Tick **every** box. Back on Connectors, press **Test** on each.
      8. **Before about 80 people have connected Google**, press Submit for verification
         in the Verification Center. Until Google approves the scopes, at most 100 people
         can ever accept them in this project, and that number never resets. Sign-in is not
         affected, as it is in the other project. Google will ask for a
         short video of the consent screen and of each permission in use.
- [ ] **Telegram bot.**
      1. In Telegram, message @BotFather: `/newbot`. Set `TELEGRAM_BOT_TOKEN` and
         `TELEGRAM_BOT_USERNAME` (without `@`).
      2. Set `TELEGRAM_WEBHOOK_SECRET` to a new value from
         `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
      3. After deploying, on the server, with those values loaded in the shell:
         `curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" -d "url=https://<api>/api/v1/hooks/telegram" -d "secret_token=$TELEGRAM_WEBHOOK_SECRET" -d 'allowed_updates=["message"]'`
- [ ] **Email notifications** (optional; without them only Telegram and the dashboard
      tell users about locked PINs, failed wake-ups and broken connections).
      1. Create an SMTP account with a mail service and verify your sending domain there
         (it gives you the SPF and DKIM DNS records to add).
      2. Set `SMTP_HOST`, `SMTP_PORT` (587 with STARTTLS, or 465), `SMTP_USERNAME`,
         `SMTP_PASSWORD` and `SMTP_FROM`. A server without encryption is refused.
- [ ] **Alarms for you on Telegram.** After the bot above works, send it any message, open
      `https://api.telegram.org/bot<token>/getUpdates` **before** setting the webhook (or
      ask @userinfobot) to find your chat id, and set `ADMIN_TELEGRAM_CHAT_ID`. You then
      hear about background jobs that were given up.
- [ ] **Razorpay (test mode).**
      1. dashboard.razorpay.com → switch to **Test mode** → Account & Settings → API
         keys → generate. Set `PLATFORM_RAZORPAY_KEY_ID` (must start with `rzp_test_`;
         live keys are ignored on purpose) and `PLATFORM_RAZORPAY_KEY_SECRET`.
      2. Set `PLATFORM_RAZORPAY_WEBHOOK_SECRET` to a new random value.
      3. Webhooks → Add: `https://<api>/api/v1/hooks/razorpay/platform`, that secret,
         event **payment_link.paid** only.
      4. Razorpay allows **30 test links per business in total**, not per day. Voxa
         counts them for all users together and stops there with a clear message.
         Users who connect their own keys are not affected.
- [ ] **Flight status.** rapidapi.com → subscribe to **AeroDataBox** → set
      `PLATFORM_RAPIDAPI_KEY`. Each user gets 20 lookups a day, so check the plan's quota.
      A **rail status** API comes later and can share this key.
- [ ] **Decide on Spotify.** Off by default (`CONNECTOR_SPOTIFY=false`): Spotify's
      developer terms restrict commercial streaming integrations, and Voxa is meant to
      charge. Read developer.spotify.com/terms, ask Spotify if in doubt, and only then
      set `CONNECTOR_SPOTIFY=true`.
      Setup: developer.spotify.com/dashboard → Create app → Web API. Redirect URI:
      `https://<domain>/connectors/callback` (locally
      `http://127.0.0.1:3000/connectors/callback`; `localhost` is refused). Set
      `SPOTIFY_CLIENT_ID`; no secret is needed. A new app is in development mode: only
      people you add under User management can connect, until Spotify grants extended
      quota. Listeners need Premium.
- [ ] **Decide on weather.** On by default for the free beta. It uses Open-Meteo's
      free service, which is for non-commercial use. Before charging customers, set
      `CONNECTOR_WEATHER=false`, or buy a plan there and have the code use its address.
- [ ] **Try each connector once with a real account.** They have only been tested
      against fakes built from the official documentation.
- [ ] **Notion integration** and **Slack app** (if those connectors are wanted).
- [ ] **Swiggy** agentic-ordering sandbox access.

## Business / legal

- [ ] DLT/TRAI registration before any promotional calling to third parties.
- [ ] Privacy policy and consent wording review.
- [ ] **Read `/legal/terms` and `/legal/privacy`.** They are a DRAFT written from what the code does,
      not legal advice; have them checked by someone who knows Indian law. They are public once
      deployed. Set `LEGAL_CONTACT_EMAIL` for the dashboard (on Vercel too); until then they say
      "contact the person who runs this site". Account deletion is by hand, so someone must read
      that mailbox. If you change the retention or backup days, change the privacy text too.
      Agents still say "This call may be recorded" although no audio is saved: decide if that stays.

## Optional

- [ ] Deepgram API key (speech-to-text backup).
