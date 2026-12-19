"""Endpointing: when a provider endpoint may close a caller's turn.

These tests exist because of a measurement, not a hunch. Across 130 turns of
real calls the commit reasons were:

    provider_endpoint                63.1%
    provider_endpoint_vad_disagree    9.2%
    silence_complete                 26.9%
    silence_incomplete                0.8%

72% of turns were decided by the STT provider, and the long grace window for a
caller trailing off mid-sentence fired once in 130 turns. The consequence is in
the transcripts:

    provider_endpoint  1879ms  "I had a problem while playing your"
    provider_endpoint   576ms  "treasure hunt."

One sentence, two turns, two LLM replies. The first ends in "your", a
continuation word, so ``looks_complete`` would have held it open - but the
provider-endpoint branch never called it.

The detector is driven directly here rather than through a VoiceSession: the
behaviour under test is arithmetic over timers, and a real session would make
the test about audio plumbing instead.
"""

from __future__ import annotations

import time

import pytest

from core.config.schemas import BargeInConfig, TurnDetectionConfig
from core.engine.turn import BargeInGate, TurnDetector, ends_in_number, looks_complete
from core.engine.vad import VADResult, VADState
from core.providers.base import Transcript


def speech(
    *,
    started: bool = False,
    ended: bool = False,
    is_speech: bool = True,
    state: VADState | None = None,
    consecutive_speech: int = 0,
) -> VADResult:
    """One VAD verdict.

    ``state`` and ``consecutive_speech`` matter to the detector now that the
    hangover is long: "in speech" alone no longer says whether the caller is
    talking or whether our own timer is simply still running.
    """
    if state is None:
        state = VADState.SPEAKING if is_speech else VADState.QUIET
    return VADResult(
        is_speech=is_speech,
        energy=0.05,
        noise_floor=0.005,
        snr=10.0,
        speech_started=started,
        speech_ended=ended,
        state_after=state,
        consecutive_speech=consecutive_speech,
    )


SILENCE = VADResult(is_speech=False, energy=0.001, noise_floor=0.005, snr=0.2)


def detector(**overrides) -> TurnDetector:
    return TurnDetector(TurnDetectionConfig(**overrides))


def say(
    det: TurnDetector,
    text: str,
    *,
    endpoint: bool = True,
    final: bool = True,
) -> None:
    """Deliver caller speech, then the provider's verdict on it."""
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text=text, is_final=final, endpoint=endpoint, provider="deepgram")
    )
    det.on_vad(speech(ended=True, is_speech=False))


def advance(det: TurnDetector, ms: float) -> None:
    """Rewind the detector's clocks, standing in for the passage of time."""
    seconds = ms / 1000
    det._last_speech_at -= seconds
    det._last_word_at -= seconds
    det._turn_started_at -= seconds
    if det._endpoint_pending_since is not None:
        det._endpoint_pending_since -= seconds


# --------------------------------------------------------------------------- #
#  The observed failure
# --------------------------------------------------------------------------- #


def test_trailing_sentence_is_not_committed_on_a_provider_endpoint() -> None:
    """The exact utterance that was split on a live call.

    Deepgram reported end-of-utterance 300 ms into a pause. The caller was
    mid-thought, and the words say so.
    """
    det = detector(incomplete_sentence_silence_ms=1_400, provider_endpoint_silence_ms=250)
    say(det, "I had a problem while playing your")

    assert not looks_complete("I had a problem while playing your")

    # Deepgram's own endpoint has already fired at this point.
    advance(det, 300)
    assert not det.evaluate().should_commit, "committed mid-sentence on a provider endpoint"

    # Still protected well past the old behaviour.
    advance(det, 600)  # 900ms total
    assert not det.evaluate().should_commit

    # Once the full incomplete-sentence window has passed, the caller really
    # has stopped, and holding the turn open any longer is its own bug.
    advance(det, 600)  # 1500ms total
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.text == "I had a problem while playing your"


def test_one_sentence_across_two_finals_becomes_one_turn() -> None:
    """The split itself: both halves must land in a single commit."""
    det = detector(incomplete_sentence_silence_ms=1_400, provider_endpoint_silence_ms=250)

    say(det, "I had a problem while playing your")
    advance(det, 300)
    assert not det.evaluate().should_commit

    # The caller carries on; the rest of the sentence arrives.
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text="treasure hunt.", is_final=True, endpoint=True, provider="deepgram")
    )
    det.on_vad(speech(ended=True, is_speech=False))

    advance(det, 300)
    decision = det.evaluate()
    assert decision.should_commit, "the completed sentence should now commit"
    assert decision.text == "I had a problem while playing your treasure hunt."


# --------------------------------------------------------------------------- #
#  Snappiness must survive
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", ["Yes.", "Okay.", "Next Tuesday.", "Twelve thirty."])
def test_short_complete_answers_stay_fast(text: str) -> None:
    """The fix must not make the agent sluggish on ordinary short replies."""
    det = detector(provider_endpoint_silence_ms=250, incomplete_sentence_silence_ms=1_400)
    say(det, text)

    advance(det, 100)
    assert not det.evaluate().should_commit, "committed before the floor"

    advance(det, 200)  # 300ms total
    decision = det.evaluate()
    assert decision.should_commit, f"{text!r} should commit promptly"
    assert decision.reason == "provider_endpoint"


def test_a_zero_floor_restores_the_old_immediate_commit() -> None:
    """The knob genuinely controls the behaviour, including all the way off."""
    det = detector(provider_endpoint_silence_ms=0)
    say(det, "Yes.")
    assert det.evaluate().should_commit


# --------------------------------------------------------------------------- #
#  The VAD-disagreement path
# --------------------------------------------------------------------------- #


def test_disagreement_path_also_respects_completeness() -> None:
    """9.2% of turns took this path, and it committed after 400ms regardless.

    VAD still reporting speech while the provider says the turn is over is
    usually our energy threshold latched onto noise - but not when the words
    themselves say more is coming.
    """
    det = detector(incomplete_sentence_silence_ms=1_400)
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(
            text="I wanted to ask about the", is_final=True, endpoint=True, provider="deepgram"
        )
    )
    # VAD never drops out - noise keeps it latched.
    det.on_vad(speech())

    advance(det, 500)  # past the old 400ms grace
    assert not det.evaluate().should_commit, "committed mid-sentence on VAD disagreement"

    advance(det, 1_000)  # 1500ms total
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint_vad_disagree"


def test_disagreement_still_rescues_a_finished_sentence() -> None:
    """The deadlock this path exists for must keep working.

    A quiet caller whose speech never clears our energy threshold, or a line
    where noise keeps VAD latched: the provider is the only signal, and
    refusing to trust it is how the agent goes silent for the rest of the call.
    """
    det = detector()
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text="That works for me.", is_final=True, endpoint=True, provider="deepgram")
    )
    det.on_vad(speech())  # VAD disagrees, permanently

    advance(det, 500)
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint_vad_disagree"


# --------------------------------------------------------------------------- #
#  Guards on the surrounding behaviour
# --------------------------------------------------------------------------- #


def test_silence_timer_path_is_untouched() -> None:
    """No provider endpoint: the original timer behaviour must be unchanged."""
    det = detector(silence_ms=600)
    say(det, "That works for me.", endpoint=False)

    advance(det, 300)
    assert not det.evaluate().should_commit

    advance(det, 400)  # 700ms total
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "silence_complete"


def test_commit_cooldown_still_raises_the_floor() -> None:
    """Back-to-back endpoints inside the cooldown need real silence."""
    det = detector(silence_ms=600, provider_endpoint_silence_ms=250)

    say(det, "Yes.")
    advance(det, 300)
    assert det.evaluate().should_commit

    # A second endpoint immediately after: the cooldown lifts the floor from
    # 250ms to silence_ms, so the short window is not enough.
    say(det, "Okay.")
    advance(det, 300)
    assert not det.evaluate().should_commit

    advance(det, 400)  # 700ms total
    assert det.evaluate().should_commit


def test_max_turn_duration_still_wins() -> None:
    """The monologue ceiling must not be blocked by the new floor."""
    det = detector(max_turn_ms=5_000, incomplete_sentence_silence_ms=6_000)
    say(det, "so I was thinking that maybe we could")

    advance(det, 6_000)
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "max_turn_duration"


def test_empty_transcript_never_commits() -> None:
    det = detector()
    det.on_vad(speech(started=True))
    det.on_vad(speech(ended=True, is_speech=False))
    advance(det, 5_000)
    assert not det.evaluate().should_commit


# --------------------------------------------------------------------------- #
#  Completeness: the three tiers
# --------------------------------------------------------------------------- #


def test_an_unpunctuated_short_answer_is_not_treated_as_finished() -> None:
    """The rule that replaced "three words or fewer means done".

    STT sends "next tuesday" without punctuation partway through an answer.
    The old rule called that complete and gave it the 250 ms floor, so the
    caller adding "...at ten" was talking over the agent's reply.
    """
    det = detector(incomplete_sentence_silence_ms=1_400, provider_endpoint_silence_ms=250)
    assert not looks_complete("next tuesday")
    say(det, "next tuesday")

    advance(det, 400)
    assert not det.evaluate().should_commit, "committed on a phrase that was still going"

    advance(det, 1_100)  # 1500ms total
    assert det.evaluate().should_commit


def test_a_bare_acknowledgement_still_commits_fast() -> None:
    """The allowlist exists so the fix above does not tax "okay"."""
    det = detector(provider_endpoint_silence_ms=250)
    assert looks_complete("okay")
    say(det, "okay")

    advance(det, 300)
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint"


@pytest.mark.parametrize(
    "text,is_number",
    [
        ("my number is 415 555", True),
        ("it's 12:30.", True),
        ("call me on 555-0134.", True),
        ("next tuesday", False),
        ("that works for me.", False),
    ],
)
def test_ends_in_number(text: str, is_number: bool) -> None:
    assert ends_in_number(text) is is_number


def test_a_number_keeps_its_window_even_when_punctuated() -> None:
    """A caller reading out digits pauses between groups, and STT punctuates.

    Without this tier "my number is 415 555." reads as a finished sentence and
    commits at the short floor - which puts half a phone number in the CRM.
    """
    det = detector(number_silence_ms=500, provider_endpoint_silence_ms=250)
    say(det, "my number is 415 555.")

    advance(det, 300)
    assert not det.evaluate().should_commit, "committed after the first group of a number"

    advance(det, 300)  # 600ms total
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint"


def test_the_silence_timer_has_a_number_tier_too() -> None:
    """Both places that choose a window must agree on the tiers."""
    det = detector(silence_ms=600, number_silence_ms=500)
    say(det, "it's 415 555 1234", endpoint=False)

    advance(det, 300)
    assert not det.evaluate().should_commit

    advance(det, 300)  # 600ms total
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "silence_number"


# --------------------------------------------------------------------------- #
#  Living with an 800 ms hangover
# --------------------------------------------------------------------------- #


def test_an_endpoint_inside_the_hangover_is_labelled_as_such() -> None:
    """Not every "VAD still hears speech" is a disagreement.

    With the hangover at 800 ms, an endpoint routinely arrives while the run is
    merely being held open. Collapsing that into
    ``provider_endpoint_vad_disagree`` would make the commit-reason mix - the
    only instrument we have for judging endpointing - unreadable.
    """
    det = detector()
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text="That works for me.", is_final=True, endpoint=True, provider="deepgram")
    )
    det.on_vad(speech(state=VADState.STOPPING))

    advance(det, 500)
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint_hangover"


def test_a_resumed_sentence_drops_the_stale_endpoint() -> None:
    """The failure a long hangover would otherwise introduce.

    ``_provider_endpoint`` is only cleared on commit, and the disagreement
    branch counts from when the endpoint arrived regardless of what the caller
    is doing since. Pause, then carry on: without this the turn commits
    mid-word, which is the exact bug the longer hangover was meant to fix.
    """
    det = detector(provider_endpoint_silence_ms=250)
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text="Okay.", is_final=True, endpoint=True, provider="deepgram")
    )

    # The pause. The run is held open by the hangover, not by speech.
    det.on_vad(speech(state=VADState.STOPPING))
    advance(det, 300)
    assert not det.evaluate().should_commit

    # The caller carries on before the hangover expires.
    det.on_vad(speech(state=VADState.SPEAKING, consecutive_speech=2))
    advance(det, 600)  # well past the 400ms disagreement grace
    assert not det.evaluate().should_commit, "committed mid-word on a stale endpoint"


def test_one_stray_frame_does_not_drop_the_endpoint() -> None:
    """Two frames, not one - a single noise spike must not reset the timer."""
    det = detector(provider_endpoint_silence_ms=250)
    det.on_vad(speech(started=True))
    det.on_transcript(
        Transcript(text="Okay.", is_final=True, endpoint=True, provider="deepgram")
    )
    det.on_vad(speech(state=VADState.SPEAKING, consecutive_speech=1))

    advance(det, 500)
    decision = det.evaluate()
    assert decision.should_commit
    assert decision.reason == "provider_endpoint_vad_disagree"


# --------------------------------------------------------------------------- #
#  Barge-in: an interruption is a reaction, so there must be something to react to
# --------------------------------------------------------------------------- #


def gate(**overrides):
    from core.config.schemas import BargeInConfig
    from core.engine.turn import BargeInGate

    return BargeInGate(BargeInConfig(**overrides))


def sustained(ms: float = 500.0) -> VADResult:
    """Caller speech well past ``min_speech_ms`` - the primary gate is satisfied."""
    result = speech(is_speech=True)
    result.speech_duration_ms = ms
    return result


def test_transcript_does_not_interrupt_before_the_caller_has_heard_anything():
    """A transcript at 40 ms of playback is not an interruption.

    STT needs 200-400 ms to produce a first word, so words that land this early
    describe speech the caller uttered *before* the agent started - the tail of
    their own previous sentence. Acting on it cancelled a reply the caller had
    never heard: on a live call, `user.interrupted played_ms=40.0`. The caller
    then kept talking, their continuation committed as a new turn carrying words
    that had already been answered, and the agent answered them a second time -
    which is what "it is replying to my last question" actually was.
    """
    decision = gate().evaluate(
        sustained(), "I'm calling to book an appointment", played_ms=40.0
    )
    assert not decision.should_interrupt, decision.reason


def test_transcript_interrupts_once_the_caller_has_actually_heard_the_agent():
    """The same words, once there is something to have reacted to."""
    decision = gate().evaluate(
        sustained(), "actually wait, sorry", played_ms=600.0
    )
    assert decision.should_interrupt
    assert decision.reason == "speech_with_transcript"


def test_the_audible_floor_does_not_swallow_a_late_interruption():
    """Deep into a long reply, barge-in must still be immediate."""
    decision = gate().evaluate(sustained(), "stop stop stop", played_ms=8_000.0)
    assert decision.should_interrupt


# --------------------------------------------------------------------------- #
#  Silence prompts
# --------------------------------------------------------------------------- #


def test_a_fresh_detector_reports_no_idle_time():
    """`idle_ms()` counted from 0.0, so it returned the machine's uptime.

    `_last_speech_at` is only assigned once the caller speaks, so before their
    first word `idle_ms()` was `time.monotonic() * 1000` - hours, on any
    machine that had been up a while. The monitor loop compares it against
    `silence_timeout_ms` on its first tick, so "Are you still there?" fired a
    few seconds into every call, before the caller had said anything. It then
    supersedes the greeting and talks over the caller, feeding the barge-in
    problem above.
    """
    det = detector(silence_timeout_ms=10_000)
    assert det.idle_ms() < 1_000, (
        f"idle_ms() reports {det.idle_ms() / 1000 / 60:.0f} minutes on a new call"
    )


def test_agent_speech_restarts_the_idle_clock():
    """Ring time and the agent's own speech are not caller silence."""
    det = detector(silence_timeout_ms=10_000)
    det._last_speech_at -= 30.0  # session created while the phone rang
    det._agent_active_at -= 30.0
    assert det.idle_ms() >= 29_000

    det.mark_agent_active()
    assert det.idle_ms() < 1_000


def test_mark_agent_active_never_moves_the_clock_backwards():
    det = detector()
    now = time.monotonic()
    det.mark_agent_active(now)
    det.mark_agent_active(now - 60.0)  # stale drain timestamp
    assert det.idle_ms() < 1_000


def test_agent_activity_does_not_touch_endpointing_silence():
    """The re-prompt clock is separate from the clock endpointing reads."""
    det = detector()
    before = det._last_speech_at
    det.mark_agent_active(time.monotonic() + 1.0)
    assert det._last_speech_at == before


# --------------------------------------------------------------------------- #
#  Voice without words: ends a lone backchannel, and nothing else
# --------------------------------------------------------------------------- #


def _lone_detector() -> TurnDetector:
    """As the session builds it: told what a backchannel is."""
    return TurnDetector(config=TurnDetectionConfig(), is_backchannel=BargeInGate(BargeInConfig()).is_backchannel)


def _voice(det: TurnDetector, for_ms: int) -> str | None:
    """The VAD hears a voice without a break. The text of the turn, if it is closed."""
    for _ in range(0, for_ms, 100):
        advance(det, 100)
        det.on_vad(speech(consecutive_speech=5))
        if (decision := det.evaluate()).should_commit:
            return decision.text
    return None


def _hear(det: TurnDetector, text: str, *, final: bool = False) -> None:
    det.on_transcript(Transcript(text=text, is_final=final, endpoint=final))


@pytest.mark.parametrize("text", ["Haan.", "ji", "theek hai"])
def test_noise_does_not_hold_a_lone_backchannel_open(text) -> None:
    det = _lone_detector()
    _hear(det, text)
    _hear(det, text, final=True)
    assert _voice(det, 1_800) is None
    assert _voice(det, 400) == text


def test_digits_that_join_into_one_word_are_still_coming() -> None:
    det = _lone_detector()
    number = "9876543210"
    for n in range(1, len(number) + 1):
        _hear(det, f"My number is {number[:n]}")
        assert _voice(det, 600) is None
    det = _lone_detector()
    _hear(det, "Send 5500")
    assert _voice(det, 2_300) is None
    _hear(det, "Send 5550 rupees")
    assert det.current_text == "Send 5550 rupees"


@pytest.mark.parametrize("interims", [True, False])
@pytest.mark.parametrize("text", ["I want to", "Pay Ravi.", "Haan lekin", "Yes, send it."])
def test_a_pause_an_umm_or_a_slow_provider_does_not_split_a_sentence(text, interims) -> None:
    det = _lone_detector()
    if interims:
        _hear(det, text)
    _hear(det, text, final=True)
    assert _voice(det, 12_000) is None
    _hear(det, "on Friday.")
    assert det.current_text == f"{text} on Friday."


def test_after_a_failover_to_finals_only_the_longer_limit_applies() -> None:
    det = _lone_detector()
    _hear(det, "haan")
    det.reset()
    det.on_stt_stream()
    _hear(det, "haan", final=True)
    assert _voice(det, 4_000) is None


def test_haan_ji_and_then_a_long_sentence() -> None:
    sentence = "main Friday ko aana chahta hoon lekin paise abhi mat bhejna please."
    # Finals only: 4.5 s of speech, then the silence the provider waits for, then transport.
    det = _lone_detector()
    det.on_vad(speech(started=True))
    _hear(det, "Haan ji,", final=True)
    assert _voice(det, 4_500 + 1_000) is None
    _hear(det, sentence, final=True)
    assert det.current_text == f"Haan ji, {sentence}"
    # With interims, words keep coming.
    det = _lone_detector()
    _hear(det, "Haan ji,")
    words = sentence.split()
    for n in range(1, len(words) + 1):
        _hear(det, " ".join(["Haan ji,", *words[:n]]))
        assert _voice(det, 4_500 // len(words)) is None


def test_stt_lag_runs_from_the_last_voiced_frame_to_the_final() -> None:
    det = _lone_detector()
    det.on_vad(speech(started=True))
    det._last_voiced_at -= 0.7
    det.on_vad(speech(is_speech=False, ended=True))
    _hear(det, "Friday at four.", final=True)
    advance(det, 3_000)
    decision = det.evaluate()
    assert decision.should_commit and decision.stt_lag_ms == pytest.approx(700, abs=20)
    # Somebody still speaking: no telling when these words ended.
    det.on_vad(speech(started=True))
    _hear(det, "haan", final=True)
    advance(det, 9_000)
    assert det.evaluate().stt_lag_ms is None
