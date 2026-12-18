# Changelog

Newest first.

## Unreleased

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
