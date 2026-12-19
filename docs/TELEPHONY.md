# Telephony setup

The platform dials through **LiveKit SIP**, which speaks standard SIP trunking.
Any carrier that offers SIP termination works — Twilio, Telnyx, Plivo, Vonage,
Exotel, Vobiz, or an on-prem Asterisk/FreeSWITCH. Nothing in the codebase is
carrier-specific; a trunk is three values: an address, a credential, and a
caller ID.

```
  our worker ──▶ LiveKit SIP ──▶ your carrier's termination ──▶ PSTN
```

---

## Twilio (recommended for getting started)

Twilio's **Elastic SIP Trunking** is the easiest to set up and the trial credit
is enough to prove the platform works end to end.

### Read this first — trial account limits

Twilio trial accounts have two restrictions that will otherwise look like bugs:

| Limit | What you'll see | Workaround |
|---|---|---|
| **Verified numbers only** | Calls to unverified numbers fail with `21219` | Verify each destination under *Phone Numbers → Verified Caller IDs*, or upgrade |
| **Trial announcement** | A Twilio recording plays *before* your agent speaks | Only removed by upgrading — the agent still works underneath it |

Upgrading (adding ~$20 of credit) removes both. For a client demo, upgrade —
the trial announcement makes the agent sound broken.

### 1. Buy a number

Twilio Console → **Phone Numbers → Manage → Buy a number**. Filter for
**Voice** capability. Note it in E.164 form, e.g. `+14155551234`.

### 1b. Enable the countries you will call

Console → **Voice → Settings → Geographic Permissions**.

Twilio blocks most international destinations by default. If you are demoing to
an agency serving China, India or the Gulf, tick those countries here — otherwise
every call fails with `13227` and the cause is not obvious from the error.

### 2. Create a credential list

Console → **Elastic SIP Trunking → Authentication → Credential Lists → Create**.

Set a username and a strong password. LiveKit Cloud dials from a range of IPs
that can change, so **credential auth is the right choice here** — IP ACLs will
intermittently break.

### 3. Create the trunk

Console → **Elastic SIP Trunking → Trunks → Create new trunk**.

- **Termination** tab → set a *Termination SIP URI*, e.g.
  `my-voice-agent.pstn.twilio.com`. Under *Authentication*, attach the
  credential list from step 2.
- **Numbers** tab → attach the phone number from step 1.
- *(Inbound calls only)* **Origination** tab → add your LiveKit SIP URI. Skip
  this if you only need outbound.

### 4. Register the trunk with LiveKit

```bash
python -m scripts.sip_trunk create \
    --name "Twilio" \
    --address my-voice-agent.pstn.twilio.com \
    --username YOUR_CREDENTIAL_USERNAME \
    --password YOUR_CREDENTIAL_PASSWORD \
    --number +14155551234
```

> `--address` is the **Termination SIP URI without the `sip:` prefix**. Do not
> use your Twilio account SID or the `*.twilio.com` console domain.

The command prints a trunk id. Put it in `.env`:

```
SIP_TRUNK_ID=ST_xxxxxxxxxxxx
SIP_DOMAIN=my-voice-agent.pstn.twilio.com
OUTBOUND_CALLER_ID=+14155551234
```

### 5. Verify

```bash
python -m scripts.sip_trunk list
```

Then start the worker and place a call from the dashboard:

```bash
python -m worker.agent dev
```

---

## Other carriers

The flow is identical — only the terminology differs.

| Carrier | What `--address` is | Auth |
|---|---|---|
| **Twilio** | Termination SIP URI (`x.pstn.twilio.com`) | Credential list |
| **Telnyx** | SIP connection FQDN (`sip.telnyx.com`) | Credentials on the connection |
| **Plivo** | Termination endpoint | Username/password |
| **Vonage** | SIP domain | Credentials |
| **Exotel** | SIP endpoint from the console | Credentials |
| **Self-hosted** | Your Asterisk/FreeSWITCH host | SIP register credentials |

```bash
python -m scripts.sip_trunk create \
    --address <carrier SIP host> \
    --username <user> --password <pass> \
    --number +<your caller id>
```

---

## Who may send us calls

An inbound trunk without allowed addresses takes calls from anybody on the internet who finds it,
at your expense and with any caller ID they like. Restrict it to your carrier:

1. Ask the carrier's support for the complete list of their SIP **signalling** addresses, and to tell
   you before it changes. Media (RTP) addresses are a different list and not needed here.
2. See what is set now, and the trunk's id:

   ```bash
   python -m scripts.sip_trunk inbound-status
   ```
3. Set the list. It replaces the old one; the trunk and its dispatch rule stay as they are:

   ```bash
   python -m scripts.sip_trunk inbound-allow --trunk-id ST_xxx --addresses 203.0.113.10,203.0.113.64/27
   ```
   In LiveKit Cloud it is **Telephony → SIP trunks → the inbound trunk → Allowed addresses**.
4. Call the number at once from a normal phone. If it no longer connects, an address is missing: put the
   old list back and ask which address the call came from (`scripts/diagnose_inbound.md`, section 4).

This keeps strangers off the trunk. It does not make caller IDs true: those can be forged before the call
reaches the carrier, which is why personal things need a PIN.

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| `404` on dispatch | `SIP_TRUNK_ID` is wrong or the trunk was deleted. Run `sip_trunk list` |
| Call connects, silence, then drops | The worker isn't running. Start `python -m worker.agent dev` |
| `403` / `407` from the carrier | Auth mismatch. Twilio: check the credential list is attached to the **Termination** tab, not just created |
| Twilio error `21219` | Trial account calling an unverified number |
| Twilio error `13227` | Destination country not enabled under **Voice → Settings → Geographic Permissions** |
| Twilio error `32009` / `403 Forbidden` | The number is not attached to the trunk's **Numbers** tab, so Twilio won't accept it as caller ID |
| Rings, never answers | Normal for an unattended number — the engine records `no_answer` |
| Recorded message before the agent | Twilio trial announcement. Upgrade to remove |
| Caller hears the agent, agent hears nothing | Codec or one-way audio. Confirm the trunk allows PCMU/PCMA |

Incoming calls do not arrive: [`scripts/diagnose_inbound.md`](../scripts/diagnose_inbound.md).

Diagnose from the platform side on the **Logs** page — failed calls show the
carrier's error verbatim, and the **Calls** detail view has the full event
timeline for any call that connected.

---

## Cost

Telephony is billed by your carrier, separately from the AI providers. The
platform estimates it at `CallMetrics.DEFAULT_TELEPHONY_RATE`
(0.014 USD/minute — roughly US outbound). Adjust it for your carrier and region
so the cost figures in Analytics stay honest:

```python
# core/telemetry/metrics.py
class CallMetrics:
    DEFAULT_TELEPHONY_RATE = 0.014
```

Per-call AI cost is measured from real provider usage, not estimated.
