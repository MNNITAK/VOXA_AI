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
      The number in `SHARED_DID` will refuse incoming calls after this deploy, until
      caller-ID routing (F8) is built: it belongs to the platform, not to one agent.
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
- [ ] **Vobiz inbound.** Calls to +91 80715 82859 never reach LiveKit. Send a screenshot
      of the Vobiz Call Logs entry for an inbound attempt (status + hangup cause / SIP
      code), or open a Vobiz support ticket quoting our
      origination URI (shown in the Vobiz trunk settings).
- [ ] **Restrict the inbound trunk to Vobiz's IPs, before launch.** After inbound works:
      1. Ask Vobiz support for the complete list of their SIP *signalling* IP addresses or
         ranges, and to tell you before it changes.
      2. LiveKit Cloud → Telephony → SIP trunks → the inbound trunk → edit → *Allowed
         addresses*: enter them all. Do not recreate the trunk.
      3. Call the number from a normal phone: it must still connect. If it does not, undo
         the change and ask Vobiz which address they sent from.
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
- [ ] **Text for `/legal`.** Anyone can open it; it now says nothing is published yet.
      Send Claude the terms of use, the privacy policy (what is stored, for how long,
      which outside services process calls) and a contact address for requests.

## Optional

- [ ] Deepgram API key (speech-to-text backup).
