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

- [ ] **Groq key for call summaries.** Summaries now run in the control plane on
      `ANALYSIS_LLM` (Groq by default). Without a Groq key in admin credentials or the
      environment, calls work but their summary and outcome stay empty.
- [ ] **One real busy, declined and no-answer call** through Vobiz after the next deploy,
      to check which SIP codes it sends. The call page shows the result.

## Needed for connectors (later waves)

- [ ] **Google Cloud OAuth app** (one app for Calendar, Gmail, Contacts, Tasks): OAuth
      consent screen + client ID/secret. Gmail/Calendar scopes need Google verification
      for public use; until then up to 100 test users can be added manually.
- [ ] **Telegram bot:** create via @BotFather, put the token on the server as
      `TELEGRAM_BOT_TOKEN`.
- [ ] **Razorpay or Cashfree** account for UPI payment links (test mode is fine).
- [ ] **Flight status API key** (AviationStack free tier) and a **rail status** provider
      key (RapidAPI).
- [ ] **Spotify developer app** (client ID/secret, redirect URL on the domain).
- [ ] **Notion integration** and **Slack app** (if those connectors are wanted).
- [ ] **Swiggy** agentic-ordering sandbox access.

## Business / legal

- [ ] DLT/TRAI registration before any promotional calling to third parties.
- [ ] Privacy policy and consent wording review.

## Optional

- [ ] Deepgram API key (speech-to-text backup).
