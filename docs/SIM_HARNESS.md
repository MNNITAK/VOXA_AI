# Simulated calls (F9)

Runs the **real** `VoiceSession` (Silero, turn detection, barge-in, tools, failover, post-call
analysis) against a scripted caller and in-memory providers, in virtual time. A 40 s call takes
about 0.2 s. Nothing can reach the network, and no phone is dialled.

| Need | Use |
|---|---|
| Engine, prompt, tool or persona behaviour | `SimCall` or a YAML scenario (`core/sim`) |
| Dial outcomes, retries, crash recovery | `fake_telephony()` + `place_call()` (`control_plane/sim`) |
| Gate → dial → conversation → `calls` row | `run_headless_call()` |
| Scheduler tests without conversations | `fake_telephony(clock=FakeClock())`: ringing advances the clock |

## A call

```python
from core.sim import HangUp, Interrupt, Press, Rule, Say, ScriptedAgent, ScriptedCaller
from core.sim import SimCall, in_virtual_time, sim_agent_config

async def test_fee_question():
    brain = ScriptedAgent(rules=[Rule("फीस|fee", tools=[("fee_lookup", {})], then="It is {result}.")])
    caller = ScriptedCaller([Say("फीस कितनी है?", "hi-IN"), Interrupt("wait"), Press("1234#"), HangUp()])
    sim = SimCall(sim_agent_config(tools=[FEE_TOOL]), brain, caller, tools={"fee_lookup": handler})
    result = await in_virtual_time(sim.run)
    assert result.agent_said("five hundred") and result.tools == ["fee_lookup"]
```

- `run_virtual(sim.run)` is the same for synchronous tests. A `SimCall` runs once.
- `say` waits for the agent to finish. `Interrupt` talks over it. `Do(fn)` runs a hook mid-call.
- DTMF: `on_session=lambda session, line: line.on("sip_dtmf_received", handler)` receives the same
  event shape as `livekit.rtc.Room`. Connector tools: `connector_dispatcher=`.
- `Latency(...)` models providers; `line.down.add("sim_llm")` is an outage.
- In virtual time wrap database access in `with real_io():`. Other connections raise `NetworkBlocked`.

## A scenario

`core/sim/scenarios/*.yaml`, run by `tests/test_sim.py` and `python -m core.sim [-v] [file]`.
`caller` is a list of steps or a name from `core/sim/personas.py` (Hinglish, silent, angry,
voicemail, red team). `expect` fields are listed in `core/sim/scenario.py`.

## A dial

```python
with fake_telephony(clock=clock) as fake:
    fake.script(phone, Outcome.BUSY, Outcome.ANSWERED)      # this dial, then the next
    journal = MemoryJournal.for_permit(permit, clock=clock)  # or the database journal
    await place_call(permit, plan, CrashingJournal(journal, "before:record_sip_outcome"), clock=clock)
    # raises SimulatedCrash; fake.sip_requests == [phone], journal.state == sip_requested
```

- `CRASH_POINTS` lists every point. `CrashingJournal` wraps any `AttemptJournal`, so F2 should run
  its reconciler through all of them.
- A permit that cannot be consumed raises `DialAborted` (a `TelephonyError`). A brief cancelled after
  dispatch returns a result without `sip_call_id`. Everything else is in the journal.
- `FakeTelephony` raises when `ENVIRONMENT` is production or `TELEPHONY_BACKEND` is not `fake`
  (always true under pytest), and nothing registers it outside tests.

## Real LLM

`control_plane/sim/live.py` has `LivePersona` and `LiveAgent` on top of `MeteredLLM`. Off unless
`SIM_LIVE_LLM=1`; a run stops at `SIM_NIGHTLY_USD`. They need W0-3's `MeteredLLM.generate`.

## Benchmark

`python -m bench.engine_latency --check` (about 10 s) exits 1 on a regression above 10 % against
`bench/baseline.json`. *Modelled* latencies are identical on every machine and always gated. *cpu*
numbers are gated only when the baseline's platform matches; to gate them in CI, record
`--out base.json` from the base commit on the same runner, then `--check --baseline base.json`.
Re-record with `--out bench/baseline.json` and say why in the commit.

## Limits

Speech is one recorded voice, so this does not test STT accuracy or TTS quality. The agent's echo on
a phone line is not simulated. `first_message_interruptible`, guards and `extra_context` of a plan
take effect here once the engine supports them.
