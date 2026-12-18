# Beta scope (decided 18 Dec 2026)

Goal: a **beta that interviewers (and anyone) can sign up for and try end to
end**. It overrides parts of [PRODUCT_LAYERS.md](PRODUCT_LAYERS.md) as follows.

**In scope: every feature in PRODUCT_LAYERS.md** — Voxa Personal (P1-P6),
Voxa Business (B1-B7), the foundation (F1-F9) and the connector catalog.

## Users

- **Sign in with Google.** Anyone can sign up.
- **One user = one workspace = their own fresh dashboard**: their own agents,
  calls, contacts/leads, call briefs, notes/tasks/reminders, and their own
  connector integrations (Google OAuth tokens, Telegram, etc.).
- **Per-user data isolation is required.** Every route is scoped to the
  signed-in user's workspace; tests prove user A cannot read or change user B's data.

## Out of scope for the beta

- Organisations/teams, invitations, roles and permissions.
- Billing and plans.
- Per-workspace API keys for external developers.
- Users bringing their own provider keys: Sarvam, Groq, LiveKit and the Vobiz
  trunk/number are platform-level and shared.

## Still required

- Nothing reachable anonymously except health, signed webhooks and public demo
  pages; the dashboard proxy never hands out the operator key.
- Cost guards per user (daily calls, minutes, spend, max call duration, rate
  limits on web calls and "call me") plus a global platform cap.
- Shared number: inbound to the Personal assistant is routed by caller ID to the
  user who verified that phone; unknown callers get no user data.
- All PRODUCT_LAYERS non-negotiable rules and the compliance gate on every dial;
  a user's own verified phone is exempt from calling windows (still logged).
- Never place real calls from tests.
