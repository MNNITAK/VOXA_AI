# Simulated calls (F9)

Runs the **real** `VoiceSession` (Silero, turn detection, barge-in, tools, failover, post-call
analysis) against a scripted caller and in-memory providers, in virtual time. A 40 s call takes
about 0.2 s. No phone is dialled, and Python sockets are blocked (see Limits).

| Need | Use |
|---|---|
| Engine, prompt, tool or persona behaviour | `SimCall` or a YAML scenario (`core/sim`) |
| Dial outcomes, retries, crash recovery | `fake_telephony()` + `place_call()` (`control_plane/sim`) |
| Gate → dial → conversation → `calls` row | `run_headless_call()` |
| Scheduler tests without conversations | `fake_telephony(clock=FakeClock())`: ringing advances the clock |

## A call

```python
from core.engine.events import EventType
from core.sim import HangUp, Interrupt, Press, Rule, Say, ScriptedAgent, ScriptedCaller
from core.sim import SimCall, in_virtual_time, sim_agent_config

async def test_fee_question():
    brain = ScriptedAgent(rules=[Rule("फीस|fee", tools=[("fee_lookup", {})], then="It is {result}.")])
    caller = ScriptedCaller([Say("फीस कितनी है?", "hi-IN"), Interrupt("wait"), Press("1234#"), HangUp()])
    sim = SimCall(sim_agent_config(tools=[FEE_TOOL]), brain, caller, tools={"fee_lookup": handler})
    result = await in_virtual_time(sim.run)
    assert result.tools == ["fee_lookup"] and result.dtmf == "1234#"
    assert result.of_type(EventType.USER_INTERRUPTED_AGENT)  # "wait" cut the answer off
    assert not result.agent_said("five hundred")
```

- `run_virtual(sim.run)` is the same for synchronous tests. A `SimCall` runs once.
- `say` waits for the agent to finish. `Interrupt` talks over it. `Do(fn)` runs a hook mid-call.
- DTMF: `on_session=lambda session, line: line.on("sip_dtmf_received", handler)` receives the same
  event shape as `livekit.rtc.Room`. Connector tools: `connector_dispatcher=`.
- Simulated STT transcribes only the audio it received and closes a socket that gets none for 10 s.
  `ring_s=25` (also in scenarios) makes the phone ring first; `stt_connect_s` delays the socket.
- `line.background = True` adds a voice that only the voice detector hears; `line.faint = True` makes the
  caller too quiet for it, though not for STT.
- `Latency(...)` models providers; `line.down.add("sim_llm")` is an outage.
- In virtual time wrap database access in `with real_io():`. It covers the current task only; other
  connections raise `NetworkBlocked`.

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
  its reconciler through all of them, as `tests/test_call_lifecycle.py` does with the database journal.
- SIP codes map to outcomes in `core/briefs/outcome.py`, shared with the real dial. 603 is `declined`.
- The worker runs from dispatch, like the real one, so the session exists while the phone rings.
  `result.while_ringing` lists what the agent did when nobody could hear it; it should be empty.
- Cancelling the brief (`journal.cancel()`) or deleting the room stops a ringing phone: `no_answer`, 487.
- `run_headless_call` reads agent, contact and `disclose_ai` from the plan's brief, or from arguments.
  Without either, `disclose_ai` is False.
- A permit that cannot be consumed raises `DialAborted` (a `TelephonyError`). A brief cancelled after
  dispatch returns a result without `sip_call_id`. Everything else is in the journal.
- `FakeTelephony` raises when `ENVIRONMENT` is production or `TELEPHONY_BACKEND` is not `fake`
  (always true under pytest), and nothing registers it outside tests.

## Real LLM

`control_plane/sim/live.py` has `LivePersona` and `LiveAgent` on top of `MeteredLLM`. Off unless
`SIM_LIVE_LLM=1`; a run stops at `SIM_NIGHTLY_USD`.

## Benchmark

`python -m bench.engine_latency --check` (about 10 s) exits 1 when a *modelled* latency is more than
20 ms above `bench/baseline.json`. Those numbers are exact and the same on every machine. Re-record with
`--out bench/baseline.json` and say why in the commit. *cpu* numbers are information only, unless
`--cpu-baseline` names a file recorded in the same job on the same runner; then +25 % fails. In CI
(`fetch-depth: 0`, `BASE_SHA` = the merge base):

```bash
git worktree add "$RUNNER_TEMP/base" "$BASE_SHA"
if [ -f "$RUNNER_TEMP/base/bench/engine_latency.py" ]; then
  (cd "$RUNNER_TEMP/base" && python -m bench.engine_latency --out "$RUNNER_TEMP/base.json")
  python -m bench.engine_latency --check --cpu-baseline "$RUNNER_TEMP/base.json"
else
  python -m bench.engine_latency --check
fi
```

## Limits

- **Network.** The guard covers Python sockets on the virtual loop and in its executor threads. It does
  not cover native code with its own sockets (LiveKit's Rust runtime, gRPC, libpq), subprocesses, threads
  started with `threading.Thread`, or sockets connected before the run. Do not load those in a simulation.
- **Crashes.** `SimulatedCrash` skips `except Exception`, but `finally` blocks and context managers still
  run, unlike in a killed process. A lease released or a room deleted in a `finally` looks cleaner here.
- **Dates.** Transcripts, events, the attempt journal, the audit row and the call's start, answer and end
  are on the simulated clock. These still call `datetime.now()` or SQL `now()`: `created_at`/`updated_at`
  on every table, `services/calls.py` (`finalise`, campaign retries), `services/contacts.py` (last contact).
- **Sound.** One recorded voice: no test of STT accuracy or TTS quality, and no line echo.
- A plan's guards apply as in a real call; `SimCall(guards=)` takes them too (`core/engine/guards.py`).
