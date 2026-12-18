# Beta scope (decided 18 Dec 2026)

Goal: a **beta that interviewers can try end to end**. It overrides parts of
[PRODUCT_LAYERS.md](PRODUCT_LAYERS.md) as follows.

**In scope: every feature in PRODUCT_LAYERS.md** — Voxa Personal (P1-P6),
Voxa Business (B1-B7), the foundation (F1-F9) and the connector catalog.

**Single user.** One owner account, one default workspace. Out of scope:

- Multi-tenant isolation: per-query workspace filters, cross-tenant tests,
  per-workspace API keys, Clerk organisations / workspace switcher,
  per-workspace credential vault.
- Per-tenant billing, quotas and caps beyond the global cost guard.
- Multi-user roles and membership.

**Still required** (because the beta is public and strangers will try it):

- Nothing reachable anonymously except health, signed webhooks and the public
  demo pages; the dashboard proxy must never hand out the operator key.
- One login for the owner (Clerk single user or equivalent).
- Cost guards: daily call and spend caps, max call duration, rate limits on
  web calls and "call me" requests.
- All PRODUCT_LAYERS non-negotiable rules (AI disclosure, opt-out, no
  fabrication, authority limits), and the compliance gate on every dial.
- Never place real calls from tests.

Keep the data model workspace-ready (existing `workspace_id` columns stay),
so multi-user can be added later without a rewrite.
