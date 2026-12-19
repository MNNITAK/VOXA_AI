# Incoming calls do not work

Use this when people who call the number hear nothing, a busy tone, or an error, and
incoming calls worked before. They work as of 19 December 2026.

A call passes these places. The fault is at the first one that shows no trace of it:

```
caller ─▶ Vobiz ─▶ LiveKit trunk ─▶ dispatch rule ─▶ worker ─▶ control plane ─▶ agent ─▶ keypad (PIN)
```

## 1. Ask the self-test (one minute, calls nobody)

On the server, in `~/voxa_ai`:

```bash
docker compose exec control-plane python -m scripts.inbound_number test +918071582859
```

Each place above is one line of the answer. (`GET /api/v1/admin/numbers/{id}/selftest` is the
same; customers have `GET /api/v1/numbers/{id}/selftest`, without the technical reasons.)

| Hop | `failed` means | What to do |
|---|---|---|
| `number` | The number or its incoming calls are switched off | Turn it on under Numbers |
| `trunk` | LiveKit has no inbound trunk for this number | `python -m scripts.sip_trunk inbound --numbers +91… --allowed-addresses …` |
| `trunk`, `warning` | Anybody on the internet can send calls to it | docs/TELEPHONY.md, "Who may send us calls" |
| `dispatch_rule` | Calls are accepted and then nobody joins: silence, then a drop | The detail names the command |
| `worker` | No worker is registered with LiveKit | `docker compose ps worker`, then `docker compose logs --tail 100 worker` |
| `agent` | Nobody is set to answer, or a provider key is missing | The detail says which |
| `keypad`, `unknown` | No PIN has ever arrived on this number | Section 5 |

`unknown` means it could not be checked, usually because LiveKit did not answer. Try again.

Everything `ok`? Then the fault is before LiveKit. Go on.

## 2. Make one call and write down the time

Call the number once from an ordinary mobile phone. Write down the time to the second,
the number you called from, and what you heard: ringing, silence, busy, or a recorded message.

## 3. Did the call reach LiveKit?

LiveKit Cloud → your project → **Telephony → Calls**, at that time.

- **It is there.** The carrier did its part. See whether an agent joined the room, and look for
  the call in our log: `docker compose logs --since 10m worker control-plane | grep -i inbound`.
  `inbound rejected for …` is followed by the reason.
- **It is not there.** The carrier never delivered it, or LiveKit turned it away at the door,
  which happens when the trunk's allowed addresses no longer match. Go on.

## 4. The Vobiz call log

Vobiz console → **Call Logs**, direction *inbound*, at that time. Look for exactly these fields:

| Field | What it tells you |
|---|---|
| Is there an entry at all? | **None:** the call never reached Vobiz. The number is not active, not paid for, or not routed to your account. Only Vobiz can fix that |
| **Destination / routed to** | Must be our origination URI, `….sip.livekit.cloud` with **no** `https://` and the right project name. Anything else: correct it in the Vobiz trunk |
| **Trunk** | Must be the trunk with that origination URI, and the number must be attached to it. A number attached to no trunk, or to a voice application, never reaches us |
| **Status / hangup cause / SIP code** | See below |
| **Duration** | 0 s with a code: refused. Some seconds: somebody answered, so look at sections 1 and 3 |
| **Source IP**, if shown | Must be one of the trunk's allowed addresses |

| SIP code | Meaning here |
|---|---|
| 403, 407 | LiveKit turned it away: the sending address is not allowed, or the trunk expects a password |
| 404 | LiveKit has no trunk for the number *as Vobiz writes it*. Compare the called number in the log with the trunk's numbers |
| 408, 504, or no code | Vobiz got no answer: wrong host, port or transport in the origination URI |
| 480, 486 | Busy or unavailable: all channels are in use |
| 487 | The caller hung up first. Not a fault |
| 488 | No common codec. Allow PCMU and PCMA on the Vobiz trunk |
| 5xx | Trouble at LiveKit or Vobiz. Check status.livekit.io and call again in ten minutes |

Cannot tell? Open a Vobiz ticket with: the time and both numbers, a screenshot of that log entry,
the origination URI, and this question: *"Which SIP response did you receive from this URI for
this call, and from which IP address did you send it?"* Leave out passwords and API keys.

## 5. Calls connect, but the PIN is never accepted

Callers on the shared number type a PIN before anything personal happens.

- Is it the right PIN? After three wrong ones the number has to wait a minute, then 15 minutes,
  an hour, a day. The dashboard can reset that.
- The self-test still says `unknown` for `keypad` after you typed one: the key presses do not
  arrive. In the Vobiz trunk set **DTMF** to **RFC 2833 / RFC 4733** (also called
  *telephone-event*), not *inband* or *SIP INFO*.

## Facts worth knowing

- Vobiz writes Indian callers as `0XXXXXXXXXX`. We turn every spelling into `+91XXXXXXXXXX`
  (`core/utils/phone.py`), so this is not a fault.
- A caller whose number is not a verified phone is refused or meets the Voxa info agent,
  depending on the number's `unknown_caller_policy`.
- An unverified caller gets 5 calls a day, 2 minutes each. The log then says `CALLER_CAP_CALLS`.
- While incoming calls are down, users can still get a call: `POST /api/v1/personal/call-me`.
