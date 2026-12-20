# Latency and load benchmarks

| Question | Command | Cost |
|---|---|---|
| Did the engine get slower? (CI) | `python -m bench.engine_latency --check` | free |
| How fast are calls with the real providers? | `python -m bench.live_latency` | real money |
| Which language model is better for our calls? | `python -m bench.llm_compare` | real money |
| How many calls fit on this machine? | `python -m bench.worker_load` | free |

None of them can place a phone call.

## Real providers

```bash
python -m bench.live_latency --fake                                  # try it out, local servers
python -m bench.live_latency --real-providers --max-usd 0.50         # one call, 8 exchanges
python -m bench.live_latency --real-providers --max-usd 2 --calls 1,3,5 --out idle.json
python -m bench.live_latency --real-providers --max-usd 2 --calls 3 --baseline idle.json
```

- It refuses to start without `--real-providers` and `--max-usd` (at most 10), without a key for
  each stage, or if a provider's price is unknown. Before each exchange it sets aside the most that
  exchange can cost, so the cap also holds for calls in parallel. Prices are ours, not the invoice.
- Keys come from the environment, or with `--keys control-plane` from the vault, as the worker gets
  them. They are not printed, and are removed from provider errors.
- The caller's lines are synthesised once per run by the agent's own TTS.
- `stt_final` is the caller's last sound to the final transcript. Its maximum must stay below
  `STT_LAG_S` (`core/engine/answers.py`); the run says whether it does. On real calls, look for
  `stt lag` in the worker's log. Turns that ended although noise kept the voice detector on are logged
  as `lone_backchannel commit` and counted in the call's metrics (`lone_backchannels`).
- `--baseline` fails when first-audio p95 is more than 10% slower (the release gate, ARCHITECTURE §13).
- `frames late` should stay at a few ms. If not, the machine is the bottleneck, not the providers.

On the VM, from the repository (the image does not contain `bench/`):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm --no-deps \
  -v "$PWD/bench:/app/bench:ro" worker \
  python -m bench.live_latency --real-providers --max-usd 0.50 --keys control-plane
```

## Comparing language models

```bash
python -m bench.llm_compare --max-usd 0.50 --repeat 5 --out compare.json \
  --model groq:openai/gpt-oss-120b --key groq=env:GROQ_API_KEY \
  --model azure:gpt-5.6-luna --key azure=file:/path/to/key \
  --azure-endpoint https://your-resource.services.ai.azure.com --price azure:gpt-5.6-luna=IN,OUT
```

- The conversations are in `bench/llm_cases.py`: reminders (with the one that failed on a real call), bargaining
  above a hidden limit, and a textile exporter's questions, in English, Hindi and Hinglish.
- Keys are read only from the variables and files named with `--key`, and never printed.
- Each request sets aside the most it can cost, and the run stops at `--max-usd` (at most 10). A model
  without a known price counts as its provider's dearest, so give `--price` (USD per million tokens, in and out).
- One request at a time, the models in turns. The first request of each is not counted. Times depend on
  where it runs: run it on the VM to see what a call sees.
- The checks find plain failures. Replies with something wrong are shown; `--show-replies` shows all.

## Calls per worker

`bench.worker_load` runs each call in its own process, as livekit-agents does, with the real engine,
Silero, adapters and sockets against local fake servers. `--livekit ws://127.0.0.1:7880` adds the media
path through a local `livekit-server --dev`.

Measured on 2026-12-19 in the production image (Linux arm64 in Docker on an Apple M5; a caller speaks
for 2.4 s of every 10 s; other programs were running):

| Calls at once | Media | CPU per call, of one M5 core | Memory per call (PSS) | Response p95 |
|---|---|---|---|---|
| 1 | no | 2.6% | 173 MB | 415 ms |
| 5 | no | 5.6% | 138 MB | 427 ms |
| 1 | yes | 11.3% | 175 MB | 397 ms |
| 3 | yes | 7.5% | 145 MB | 396 ms |
| 5 | yes | 8.2% | 138 MB | 394 ms |
| 10 | yes | 8.3% | 137 MB | 393 ms |

A warm process without a call holds 125 MB, and starting one takes 2.3 s of CPU. livekit-agents keeps
one per vCPU (at most 4) and starts a replacement whenever a call begins.

**Estimate for the VM. Not measured there.** An e2 vCPU is a shared hyperthread; we assume it does a
fifth of the work of an M5 core (the plausible range is a quarter to a seventh). A call then needs
about half a vCPU. The other services (control plane, scheduler, Postgres, dashboard, Caddy) get half a
vCPU in this budget, also an assumption: their `cpus` limits allow short bursts far above it, which
`cpu_shares` settle in the worker's favour. Of the rest, 70% is for calls.

| | e2-standard-2 | e2-standard-4 |
|---|---|---|
| vCPUs, less the other services | 2 - 0.5 = 1.5 | 4 - 0.5 = 3.5 |
| 70% of that for calls | 1.05 | 2.45 |
| **`MAX_CONCURRENT_CALLS`** | **2** | **4** |
| Worker memory at that load: calls, warm processes, main process | about 0.9 GB | about 1.5 GB |
| **Worker `mem_limit`** | **2 GB** (leaves 1 GB for the scheduler) | **3 GB**, as now |

`MAX_CONCURRENT_CALLS` is enforced by the compliance gate (F3, `control_plane/compliance/costguard.py`)
for every call, browser and inbound ones included; until F3 is merged nothing reads it. Set it in `.env`:
its default there is 5. livekit-agents has a limit of its own: a worker above 70% CPU takes no
more calls, and one dispatched then rings with no agent. Memory is not the limit; CPU is. Keep the
worker without a `cpus` cap. Before raising either number, run on the VM with no call in progress:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm --no-deps \
  -v "$PWD/bench:/app/bench:ro" worker python -m bench.worker_load --calls 1,2,5
```

Without media this shows about a third to two thirds of a call's CPU. Compare with the table above to
get the VM's real factor, and replace the estimate.
