# Voxa AI — Current State (18 Dec 2026)

Baseline for the product-layer work in [PRODUCT_LAYERS.md](PRODUCT_LAYERS.md).
Claims marked *unverified* are checked against the code in Phase 0.

## 1. Summary

The core voice pipeline is built, deployed in Mumbai and proven on a real phone
call: on 18 Dec 2026 an agent placed an outbound call through Vobiz to an Indian
mobile, greeted the person, understood each reply and answered in real time.
The platform around the pipeline (agents, CRM, campaigns, analytics, key vault)
exists in code. Incoming calls and the dashboard are not working in production.

| Area | Status | Notes |
|---|---|---|
| Outbound phone calls | Proven | Real call completed, transcript saved |
| Voice pipeline (STT -> LLM -> TTS) | Working | Sarvam + Groq, live-tested from Mumbai |
| Indian languages | Working | 23 understood, 11 spoken; others answered in Hindi |
| Server (API, database, worker) | Live | Google Cloud VM, Mumbai, private ports |
| Incoming phone calls | Blocked | Calls to the Vobiz number never reach LiveKit |
| Dashboard (web UI) | Pending | Built in code, not deployed |
| Agent content | Pending | Only a placeholder test agent ("Voxa Test Reception") |

## 2. Architecture as deployed

```
Caller's phone
     |
Vobiz (carrier)  number +91 80715 82859; outbound trunk works, inbound not reaching LiveKit
     | SIP
LiveKit Cloud (India West)  audio only; SIP gateway; inbound trunk + dispatch rule; outbound trunk
     | WebRTC audio                        ^ create room / dial (outbound)
     v                                     |
+------------------- GCP VM voxa-server (asia-south1, Docker Compose) -------------------+
|  Control plane (FastAPI, X-API-Key, port 8000 private)  <->  Postgres 16 (private)     |
|        | dispatch (outbound) / resolve (inbound)                                       |
|  Worker (voice engine, registered as 'voice-os-agent')                                 |
|     VAD (Silero) -> STT -> turn detection -> LLM -> sentence chunks -> TTS             |
|     barge-in, backchannel filter, provider failover, per-stage latency + cost          |
|     post-call analysis: summary, outcome, sentiment, captured fields                   |
|     tools: end call, transfer, current time, webhooks                                  |
+----------------------------------------------------------------------------------------+
      |                         |
   Sarvam AI                  Groq
   STT Saaras v4 streaming    LLM qwen/qwen3.8-27b (reasoning off)
   TTS Bulbul v4-flash        backup openai/gpt-oss-20b
```

LiveKit only carries audio. The conversation loop is Voxa's own code in the
worker. Engine design rationale: [ENGINE_DESIGN.md](ENGINE_DESIGN.md).

## 3. Call flows

**Outbound (working)**
1. API request asks the control plane to call a number with an agent.
2. Control plane creates the call record, opens a LiveKit room, dispatches the worker.
3. LiveKit dials through the Vobiz outbound trunk (`3f3dd5cd.sip.vobiz.ai`), caller ID +918071582859.
4. On answer the worker greets and runs the loop.
5. On hang-up: transcript saved, post-call analysis, CRM contact updated.

**Inbound (configured, not reaching us)**
1. Caller dials +918071582859; Vobiz should forward to `2oymtjihuj9.india.sip.livekit.cloud`.
2. LiveKit inbound trunk `ST_TUQpjn6aNzbU` + dispatch rule `SDR_cQTZYg2sApNE` start the worker,
   which asks the control plane (`/numbers/inbound/resolve`) which agent owns the number.
3. No call has arrived at LiveKit. LiveKit and server config verified; fault is on Vobiz inbound routing.

## 4. Voice pipeline per stage

| Stage | Technology | Backup | Measured / notes |
|---|---|---|---|
| Carrier | Vobiz (India DID, SIP) | - | Outbound working |
| Media | LiveKit Cloud, India West | - | Worker registered in India West |
| VAD | Silero (ONNX) | Energy VAD | Local in worker |
| STT | Sarvam Saaras v4 streaming, codemix | Deepgram Nova-3 (no key) | Exact Hindi/Tamil transcripts; auto language detect |
| Turn detection | Own: endpoint + silence timer + sentence completeness | - | Indian backchannels ignored |
| LLM | Groq qwen/qwen3.8-27b | Groq openai/gpt-oss-20b | ~85 ms first token (Hindi) |
| TTS | Sarvam Bulbul v4-flash streaming | none (decision) | First audio 100-210 ms |
| Post-call | LLM summary, outcome, sentiment, fields | - | Writes to CRM contact |

## 5. Platform features in code

| Feature | What it does | Status |
|---|---|---|
| Agents | Persona, greeting, instructions, language rules, provider chains, turn settings, tools | Built |
| Templates & wizard | General business, dental clinic | Built |
| Inbound routing | Number -> one agent; unassigned refused; returning callers recognised | Built |
| Outbound calls | Single calls with variables; batch from list/CSV with concurrency limit | Built |
| Campaigns | Lists, pacing, retries, attempt limits; start/pause/resume | Partial (no scheduler process) |
| CRM | Contacts per phone, timeline, pipeline stages, do-not-call, follow-ups | Built |
| Capture fields | Agent-declared fields, typed extraction into contact | Built |
| Tools in call | End call, transfer, current time, webhooks | Built |
| Provider failover | Chains + circuit breakers; 6 STT, 7 TTS, 5 LLM adapters | Built |
| Readiness checks | Agent refuses to dial if a step has no key | Built |
| Key vault | Fernet-encrypted provider keys; never returned | Built |
| Live monitor & analytics | Active calls, latency, failures, cost, time series | Built |
| Dashboard | Next.js: agents, calls, contacts, campaigns, numbers, providers, monitor, try-in-browser | Pending deploy |
| Workspaces / auth | Workspace scoping; Clerk scaffolded; single API key | Partial |

API: ~70 REST endpoints across agents, analytics, calls, campaigns, contacts,
credentials, meta, monitor, numbers, providers, vad (*unverified count*).

## 6. Languages

Spoken (11): hi, en-IN, bn, gu, kn, ml, mr, or, pa, ta, te.
Understood, answered in Hindi (12): as, ur, ne, kok, ks, sd, sa, sat, mni, brx, mai, doi.

## 7. Infrastructure and accounts

| Service | Use | Cost basis |
|---|---|---|
| GCP e2-standard-2, asia-south1-a, VM `voxa-server` | API, Postgres, worker (Docker Compose) | ~$50-60/mo, $300 credit |
| LiveKit Cloud | Media + SIP | Free tier then per-minute |
| Vobiz | DID + SIP trunks | Prepaid, ~Rs 475 |
| Sarvam AI | STT + TTS | ~Rs 30/h STT; ~Rs 1/1k chars TTS |
| Groq | LLM | Per token |
| GitHub MNNITAK/VOXA_AI (public) | Code; server tracks branch `indian-languages` | Free |

Secrets live in the server vault and the server's private `.env`; never in the repo.

## 8. Known gaps

- Inbound calls blocked at Vobiz -> LiveKit.
- Placeholder agent with no business knowledge.
- "Are you still there?" fired right after the greeting on the first outbound call.
- Call duration not recorded on the completed call.
- No domain/HTTPS; API reachable only via SSH tunnel.
- No STT backup key (Deepgram skipped).
- Not built: calendar booking, SMS, scheduler process for campaigns/retries, self-serve signup/billing, outbound integrations.
- Security: LiveKit inbound trunk accepts any source IP; keys pasted in chat need rotation.
- Git: `main` lacks the `indian-languages` work (Sarvam stack, Groq model fix); production runs `indian-languages`.
