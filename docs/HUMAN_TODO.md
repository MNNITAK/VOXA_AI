# Things only the owner can do

Agents add items here when blocked; the owner ticks them off. Never paste secrets
into this file: put them on the server (`~/voxa_ai/.env`) or in the dashboard vault.

## Needed soon

- [ ] **Domain name.** Buy or pick one (e.g. `voxa.<something>.in`). Then point two DNS
      A records at the server IP `34.93.115.246`: `app.<domain>` (dashboard) and
      `api.<domain>` (API). Tell Claude the domain; HTTPS certificates are automatic (Caddy).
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
      The number in `SHARED_DID` will refuse incoming calls after this deploy, until
      caller-ID routing (F8) is built: it belongs to the platform, not to one agent.
      To make someone else an admin: `python -m scripts.make_admin user_...` (same way;
      `--revoke` undoes it).
- [ ] **Access settings on the server** (`~/voxa_ai/.env`), before that deploy:
      - `ENVIRONMENT=production`. Anything that reads as development leaves the API open.
      - `SERVICE_TOKEN` and `PROXY_SECRET`: two different new values, each from
        `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
      - `AUTH_PROVIDER=clerk`, `AUTO_PROVISION_WORKSPACE=true`,
        `AUTH_ISSUER=<Clerk Frontend API URL>`,
        `AUTH_AUTHORIZED_PARTIES=https://<dashboard domain>`,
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
- [ ] **Vobiz inbound.** Calls to +91 80715 82859 never reach LiveKit. Send a screenshot
      of the Vobiz Call Logs entry for an inbound attempt (status + hangup cause / SIP
      code), or open a Vobiz support ticket quoting our
      origination URI (shown in the Vobiz trunk settings).
- [ ] **Rotate keys pasted in chat:** Sarvam, Groq, LiveKit API secret, Vobiz SIP
      password (`voxa`). Create new ones, then ask Claude for the one-line update commands.
- [ ] **Required CI checks.** In GitHub branch protection for `main` and `integration`,
      require: *Python tests (Postgres)*, *Image builds and boots*, *Ruff, lint bans,
      import contracts*, *Dashboard lint + build*, *Secret scan (gitleaks)*, *Engine latency benchmark
      (offline)*, *Isolation matrix*. If you already required *Detect optional suites*,
      remove it: that job is gone, and a check that never runs blocks every merge.

## Needed for connectors (later waves)

Replace `<domain>` with the dashboard's domain and `<api>` with the API's public
address. Values go in `~/voxa_ai/.env` on the server. Until a value is set, that
connector shows as "not set up" and nothing else is affected.

- [ ] **Public address.** Set `PUBLIC_BASE_URL=https://<domain>`. Google and Spotify
      send people back to `https://<domain>/connectors/callback`, so this must be the
      dashboard's address.
- [ ] **Google (Sheets now; Calendar, Gmail, Contacts, Tasks later).**
      1. console.cloud.google.com → new project → enable **Google Sheets API**.
      2. Google Auth Platform → Branding: app name, support email, privacy policy link.
         Audience: **External**. Data access: add only
         `https://www.googleapis.com/auth/drive.file`.
      3. Clients → Create → **Web application**. Authorised redirect URI, exactly:
         `https://<domain>/connectors/callback`
         (for local work also `http://127.0.0.1:3000/connectors/callback`).
      4. Audience → **Publish app** ("In production"). In "Testing", connections stop
         working after 7 days.
      5. Set `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`.
- [ ] **Telegram bot.**
      1. In Telegram, message @BotFather: `/newbot`. Set `TELEGRAM_BOT_TOKEN` and
         `TELEGRAM_BOT_USERNAME` (without `@`).
      2. Set `TELEGRAM_WEBHOOK_SECRET` to a new value from
         `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
      3. After deploying, on the server, with those values loaded in the shell:
         `curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" -d "url=https://<api>/api/v1/hooks/telegram" -d "secret_token=$TELEGRAM_WEBHOOK_SECRET" -d 'allowed_updates=["message"]'`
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

## Optional

- [ ] Deepgram API key (speech-to-text backup).
