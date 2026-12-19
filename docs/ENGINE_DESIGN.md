# Architecture

Design decisions and the reasoning behind them. The README covers *what* the
system does; this covers *why it is built this way* — including the trade-offs
that were made deliberately and the ones that are still open.

---

## 1. Why LiveKit carries media and nothing else

The brief was to remove the dependency on Vapi and own the voice orchestration
layer. Those are different layers, and conflating them is the main architectural
risk in a project like this:

| Layer | What it does | Who owns it here |
|---|---|---|
| **Telephony / media** | SIP signalling, RTP, jitter buffers, NAT traversal, WebRTC | LiveKit |
| **Orchestration** | Turn-taking, barge-in, provider routing, context, tools, telemetry | **Us** |
| **Providers** | STT, TTS, LLM | Vendors, behind our abstraction |

Vapi sells the middle row. It does not write its own SIP stack either. Rebuilding
RTP and NAT traversal would consume the entire timeline and produce something
strictly worse than a mature media server, while the differentiating layer — the
one the customer actually experiences as "does this feel like a person?" — went
unbuilt.

So the media layer is a dependency, and it is a *thin* one. Everything LiveKit
touches lives in [`worker/transport.py`](../worker/transport.py). `core/` does
not import it at all. Swapping to Daily, Twilio Media Streams or raw RTP means
rewriting one file.

**Notably we do not use `livekit.agents.AgentSession`.** That class is itself an
orchestration layer — it does VAD, turn detection and the STT→LLM→TTS pipeline.
Using it would have meant inheriting someone else's conversation loop and losing
the ability to do per-utterance provider failover or per-stage latency
attribution. We use LiveKit's *job dispatch and room connection* only, and run
our own loop over raw PCM frames.

---

## 2. The three concurrency invariants

Voice engines break in production for concurrency reasons, not algorithmic ones.
Three rules are enforced throughout
[`core/engine/session.py`](../core/engine/session.py):

### One response in flight

Every generation carries a monotonically increasing id. A task that finishes
after its generation has been superseded discards its output instead of writing
it to the caller:

```python
async for delta, provider in self.llm_chain.stream(...):
    if generation != self._generation or self._closed:
        return                      # a newer turn started; drop this output
```

Without this, a cancelled turn's in-flight TTS chunk lands in the playback buffer
*after* the next turn has started, and the caller hears half a sentence from a
question they already moved on from. It is the single most common voice-agent
bug and it is invisible in testing until you interrupt at exactly the wrong
moment. `test_superseded_generation_does_not_leak_audio` pins it.

### The audio path never blocks

`push_audio` runs 50 times per second per call. It does VAD, a non-blocking
socket write, and returns. Every provider round-trip is on a separate task.
Providers without a realtime API get a
[buffered-stream shim](../core/providers/stt/buffered.py) that transcribes on a
detached task rather than inline.

### Cancellation is always safe

Barge-in can arrive between LLM tokens, mid-TTS stream, or during a tool call.
Each of those points either completes or unwinds without corrupting conversation
state. Provider iterators are closed explicitly in `finally` blocks, and
`asyncio.CancelledError` is always re-raised, never swallowed.

---

## 3. Turn detection: three signals, not one

Deciding the caller has finished speaking is the decision they *feel*. Too early
cuts people off; too late reads as sluggish.
[`turn.py`](../core/engine/turn.py) fuses:

1. **The provider's endpoint marker.** Deepgram's `speech_final` and equivalents
   are faster and more accurate than a client-side timer. Preferred when present.
2. **Our own VAD silence timer.** The fallback, and the backstop.
3. **Sentence completeness.** `"Yes, that works."` gets the short window;
   `"so I was wondering if you could"` gets a longer one, because the caller is
   still thinking. Implemented as a heuristic over terminal punctuation and
   trailing conjunctions — a wrong answer costs a few hundred milliseconds, not
   a dropped turn.

### The deadlock this originally had

The first implementation gated the provider-endpoint check on the VAD state
machine having reached `AWAITING_ENDPOINT`. That deadlocks in two real
situations:

- A quiet caller, or upstream noise suppression, leaves speech below our energy
  threshold. STT transcribes it and reports an endpoint, but our VAD never saw a
  speech onset — so the turn never committed and **the agent went silent for the
  rest of the call.**
- Constant background noise keeps VAD latched on, so `speech_ended` never fires
  even though the caller stopped.

The fix tracks the live VAD verdict separately from the state label, and trusts
the provider's endpoint once VAD agrees *or* after a short grace period without
agreement. Caught by `test_full_turn_produces_a_response`.

---

## 4. Barge-in: stopping is the easy half

Detecting an interruption is straightforward. Two harder things:

### Actually stopping

Handing every synthesised byte to the media server and letting its jitter buffer
play it out is the obvious design, and it makes barge-in *not work*: the engine
stops generating and clears its own buffer, but seconds of speech are already
queued inside LiveKit and keep playing over the caller.

So [`transport.py`](../worker/transport.py) paces output, keeping LiveKit's queue
under ~120 ms, and calls `source.clear_queue()` on interruption. The engine's
`PlaybackBuffer.clear()` handles our side.

### Recording what was actually heard

After an interruption, generated text and delivered audio diverge. History must
record what the caller *heard* — otherwise the model assumes information landed
that never did and references it on the next turn.

`_heard_text()` walks the utterance segment by segment against each segment's
real synthesised duration, so the cut lands on the sentence the caller was
actually hearing:

```python
for segment in self._segments:
    if remaining >= segment["audio_ms"]:
        heard.append(segment["text"]); remaining -= segment["audio_ms"]
    else:
        heard.append(truncate_at_played(segment["text"], remaining / segment["audio_ms"]))
        break
```

A bug here was caught by the test suite: segments were only registered *after*
synthesis completed, so an interruption during the agent's **first** sentence
recorded nothing at all — the model believed it had said nothing. Segments are
now registered before synthesis begins.

### Backchannels

People say "mm-hm" and "right" while listening. Stopping the agent every time is
worse than not supporting barge-in. The gate requires sustained speech
(configurable, default 240 ms) and filters a multilingual backchannel list.

A backchannel heard while the agent is still audible is not a caller turn
either: committing it would cut the agent off just the same. Once the agent has
finished, the same word is an answer and commits normally.

A "haan" after a question can approve something, so `core/engine/answers.py`
places it in time first. Three verdicts:

- **Accept:** every voice it can have come from began in the last second of the
  question as the caller heard it (a transport queue after we sent it; the second
  half of a short question) or later. Or the words arrived more than `STT_LAG_S`
  (1.5 s) after the question ended, whatever the voice detector says.
- **Too early:** the words arrived before that last second. Never accepted; the
  silence prompt follows, even if noise keeps the idle clock at zero.
- **Cannot tell:** noise hides when it was said, or the detector missed it. The
  agent repeats the question at once, at most twice in a row. After a connector
  read-back the tool bridge decides instead, by its own stricter rule.

### Speech that is fully generated but still playing

Generation and synthesis usually outrun playback, so the session is back in
`LISTENING` while the caller still hears the reply. Whether there is something
to interrupt is therefore decided by the playback buffer, not by the state.

### Lines that must be heard

`say(text, interruptible=False)` holds the floor until the line has *played*:
barge-in is not evaluated and no caller turn is committed. The caller is still
transcribed, so what they said is answered right after. With a non-interruptible
first message the session emits `disclosure.completed` once it has been played
in full, and never if the caller left or synthesis broke.

### Ringing

A dialled call's session exists while the phone rings (`await_answer=True`).
Until `mark_answered()` nothing is spoken, caller audio (ringback, carrier
announcements) is dropped and the silence clock does not run. STT is opened at
the answer, not before: providers close a socket that gets no audio.

---

## 5. Failover semantics

### Why breakers are process-wide

A breaker scoped to one call means every concurrent call independently
rediscovers that a provider is down, each paying a full timeout. Process-wide
state means the second call skips the dead provider entirely. This is also the
right granularity for horizontal scaling: each worker learns from its own
traffic, and a worker in a different region may legitimately see a different
picture.

### Why streaming commits after the first chunk

```
request ──▶ [failover eligible] ──first chunk──▶ [committed]
```

Before the first chunk, switching providers is free. After it, the caller is
already hearing audio derived from that provider's output; splicing in a second
generation produces two half-sentences. So a mid-stream failure **truncates the
turn** and the engine recovers on the next one.

### When nobody can hear the caller

Losing STT is the one failure the agent cannot talk its way around. While no stream
is open, audio is kept (the last 10 s) and a new connection is tried at most 2 s after the
last one failed, also while the line carries no audio. An attempt takes 5 s at most and
gives every provider a turn, benched ones too: 2.5 s each with two of them, 3 s alone.

Giving up is due after a limit in lost audio, not in time: 8 s of it without a stream
(`STT_GIVE_UP_S`), or 10 s of voice, TV included, into streams that then broke
(`STT_FLAPPING_VOICE_S`). Any transcript resets both, and so does a stream that stays open
for 10 s (`STT_PROVEN_S`); one that lasted 2 s resets the first,
as it has had the audio kept for it. PIN entry pauses them.

Past the limit it goes on reconnecting for as long as the agent speaks. The call ends only
when the agent is silent and one more attempt, started then, has failed. Past the first limit that
means it could not connect or took no audio; past either, that its stream broke again
within 10 s, without a word.

| From the break to the apology, at most | |
|---|---|
| STT refuses connections | 9 s |
| It never completes them, or connects and takes no audio | 14 s |
| It connects and keeps breaking, with a voice on the line | 30 s |
| The same, caller silent | the normal silence timeout may come first |

Add what the agent is still saying, and time without audio. At the start of a call it is
8 s, and 5 s for one more try.

Then the agent lets its current sentence finish, apologises in the call's language
(`core/engine/apology.py`), hangs up with reason `stt_unavailable`, and the call is
recorded as failed. The apology needs TTS: if the same vendor's TTS is down too, the
call still ends, without it. Links without a key are not part of the chain.

### Why sticky failover defaults on

Re-probing a dead primary on every turn costs a full timeout each time, and the
caller hears every one of them as a pause. After failing over, the fallback
serves the rest of the call; stickiness resets between calls.

### What is *not* retryable

`ProviderAuthError` and `ProviderBadRequest` are marked non-retryable. Retrying a
malformed request on the same provider fails identically and burns a turn of
latency. The chain still advances to the *next* provider — a dead credential on
one vendor says nothing about the next.

---

## 6. Latency budget

The number that matters is caller-stops-speaking → caller-hears-agent. Under
~800 ms reads as conversational; past ~1.5 s people say "hello?".

```
caller stops
  │  ~750-2200ms  endpoint detection      ← our turn detector
  │  ~200-500ms   LLM first token         ← model choice dominates
  │  ~150-350ms   TTS first byte          ← provider choice dominates
  ▼
caller hears the agent
```

Endpointing is the widest term and deliberately so. It is not one number: the
detector spends the VAD hangover (800 ms at the default sensitivity) plus a
window chosen from what the caller actually said. A punctuated answer clears in
about 750 ms; one ending in digits, or trailing off mid-sentence, is given up to
2.2 s. Measured across 130 turns of real calls, committing on the fast path
regardless was splitting single sentences into two turns and two replies — a
caller cut off mid-thought costs far more than the milliseconds it saved.

Design choices that buy latency:

- **Sentence chunking.** Synthesis of sentence one overlaps generation of
  sentence two. The first chunk is allowed to be shorter than later ones —
  time-to-first-audio is what is perceived.
- **Streaming everywhere.** Raw PCM is requested from every TTS provider so no
  decode sits between vendor and ear.
- **Connection pooling.** Re-doing TLS per turn adds 50–150 ms.
- **Thinking disabled by default.** Claude Opus 5 and Gemini 2.5 think by
  default. Excellent for hard reasoning, fatal on a phone call. The adapters
  disable it unless an operator opts in.
- **Provider-side endpointing preferred** over our own timer.

`/api/v1/analytics/latency` decomposes measured latency by stage, so a
regression can be attributed rather than guessed at.

---

## 7. The configuration contract

[`core/config/schemas.py`](../core/config/schemas.py) is the single definition of
what an agent is. The dashboard renders forms against it, the database stores it
as JSON, and the engine consumes it. There is deliberately **no duplicate schema
in TypeScript or in DDL** — those would drift.

Consequences:

- The new-agent form is seeded from `GET /meta/defaults`, so a new backend field
  appears in the UI automatically.
- Agent config is a JSON column, not exploded into columns. Adding a field needs
  no migration.
- `RuntimeOverrides.apply()` layers per-call tweaks without mutating the stored
  config, so a campaign can run one agent in a different language without
  cloning it.

---

## 8. Deliberate limitations

Stated plainly, because a demo that hides its edges is worse than one that
names them.

- **VAD is neural where it can be, energy where it cannot.** Silero's ONNX
  model is vendored at `core/engine/models/` and runs through `onnxruntime`
  alone — the PyPI `silero-vad` package pulls torch and torchaudio, roughly
  2 GB, to run the same 2.2 MB graph. It costs ~0.3 ms per inference against a
  20 ms frame budget. `core/engine/silero.py` imports onnxruntime lazily and
  `load()` returns `None` on any failure, so a platform without a wheel falls
  back to the energy detector and still takes calls. That fallback is the
  reason `EnergyVAD` remains: a voice platform that will not start because its
  VAD has no wheel is worse than one using a simpler detector.
- **Interruption-point estimation is proportional within a segment.** Segment
  boundaries are exact (real audio durations); the position *within* a partially
  played segment is estimated by word count. Word-level timing would need
  forced alignment.
- **Rumik.ai is written against an assumed contract.** They do not publish a
  stable API reference, so the adapter targets an OpenAI-compatible
  `/audio/speech` shape with every field configurable. It is documented as such
  in the adapter and belongs in a fallback slot until verified against a live
  account.
- **Recording is not implemented.** The schema and UI carry the field; capturing
  and storing audio is not wired up.
- **The scheduler is pull-based.** Scheduled calls and campaign batches advance
  when `/campaigns/{id}/start` is called. Production wants a background ticker
  or an external cron; the query (`due_scheduled_calls`) is already there.
- **`create_all`, not migrations.** Deliberate for a self-hosted product where
  the first experience should be `docker compose up`, not `alembic upgrade
  head`. Alembic slots in without changing anything above the DB layer.

---

## 9. Extending it

**Add a provider** — write the adapter implementing the modality's interface,
decorate with `@register`, add one import in
[`core/providers/__init__.py`](../core/providers/__init__.py). It appears in the
dashboard pickers, the credential vault and the chain builder automatically.

**Add a language** — one `LanguageSpec` entry in
[`languages.py`](../core/config/languages.py) with the per-provider codes and
preferred providers.

**Add a tool** — builtin tools go in
[`core/engine/tools/builtins/`](../core/engine/tools/builtins/); operators add webhook tools
from the dashboard with no code at all.

**Swap the media transport** — rewrite
[`worker/transport.py`](../worker/transport.py). It is the only file that
imports LiveKit.
