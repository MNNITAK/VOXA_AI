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
- [ ] **Access settings on the server** (`~/voxa_ai/.env`), before deploying W0-2:
      - `ENVIRONMENT=production`. Anything that reads as development leaves the API open.
      - `SERVICE_TOKEN` and `PROXY_SECRET`: two different new values, each from
        `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
      - `AUTH_PROVIDER=clerk`, `AUTO_PROVISION_WORKSPACE=true`,
        `AUTH_ISSUER=<Clerk Frontend API URL>`,
        `AUTH_AUTHORIZED_PARTIES=https://<dashboard domain>`,
        `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_...`.
      - Delete `API_KEY`. The old dashboard sent it to browsers, so treat it as
        public: do not reuse its value for anything.
- [ ] **Vobiz inbound.** Calls to +91 80715 82859 never reach LiveKit. Send a screenshot
      of the Vobiz Call Logs entry for an inbound attempt (status + hangup cause / SIP
      code), or open a Vobiz support ticket quoting origination URI
      `2oymtjihuj9.india.sip.livekit.cloud`.
- [ ] **Rotate keys pasted in chat:** Sarvam, Groq, LiveKit API secret, Vobiz SIP
      password (`voxa`). Create new ones, then ask Claude for the one-line update commands.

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
