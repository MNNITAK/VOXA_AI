"""When a "haan" answers the agent's question, with and without a usable voice detector.

``onset`` is when the caller says it: from the start of the question as they hear
it (``+``), or from its end (``end``).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace

import pytest

from core.engine import session as engine
from core.engine.answers import Question, Reply, Verdict, closing_question, judge
from core.engine.events import EventType
from core.sim import Do, HangUp, Latency, ScriptedAgent, ScriptedCaller, Silence, SimCall, run_virtual, sim_agent_config
from core.sim.line import SECONDS_PER_WORD
from tests.test_engine import _clean_state  # noqa: F401 - autouse fixture

QUESTION = "Shall I send five thousand rupees to Ravi Kumar from your savings account right now?"
REPLY = "Done, it is on its way."
QUEUE_S = engine.TRANSPORT_QUEUE_S


def call(*onsets: float | tuple[str, float], noise: str = "clean", listen_s: float = 8.0, question=QUESTION,
         stt_final_s: float = 0.3):
    """The agent asks ``question``; the caller says "haan" at each onset. Returns the agent's
    lines from the question on, when each began counted from the question's end, and the result."""
    now = lambda: asyncio.get_running_loop().time()  # noqa: E731

    async def play(session, line):
        while question not in " ".join(s["text"].strip() for s in session._segments) or not session.playback.played_ms:
            await asyncio.sleep(0.005)
        start = now() - session.playback.played_ms / 1000 + QUEUE_S
        while session.state.value != "listening":
            await asyncio.sleep(0.005)
        end = start + session._pushed_audio_ms / 1000
        start = end - len(re.split(r"(?<=\.) ", question)[-1].split()) * SECONDS_PER_WORD

        async def background():
            # Speech the detector hears and STT does not.
            if noise == "voice":
                line.background = True
                await asyncio.sleep(end - 0.3 - now())
                line.background = False
            while noise == "bursts":
                line.background = True
                await asyncio.sleep(0.2)
                line.background = False
                await asyncio.sleep(0.4)

        line.faint = noise == "vad miss"
        noisy = asyncio.create_task(background())
        try:
            for onset in onsets:
                kind, at = onset if isinstance(onset, tuple) else ("end", onset)
                await asyncio.sleep(max(0.0, (start if kind == "+" else end) + at - now()))
                await line.say("haan")
            await asyncio.sleep(max(0.0, end - now()) + listen_s)
        finally:
            noisy.cancel()

    config = sim_agent_config()
    config.turn_detection.silence_timeout_ms = 6_000
    result = run_virtual(
        SimCall(
            config, ScriptedAgent([question, REPLY, "Anything else?"]),
            ScriptedCaller(["Pay Ravi.", Do(play), HangUp(abrupt=True)]),
            latency=Latency(stt_final_s=stt_final_s),
        ).run
    )
    began = [e.timestamp for e in result.events if e.type is EventType.AGENT_SPEECH_STARTED]
    lines = [line.strip() for line in result.lines("agent")]
    at = lines.index(question)
    return lines[at:], began[at:], result


def verdict(result_lines, result) -> str:
    if REPLY in result_lines:
        return "accept" if result_lines[1] == REPLY else "re-ask, accept"
    return "re-ask" if result_lines.count(QUESTION) > 1 else "refuse"


# --------------------------------------------------------------------------- #
#  The four reported calls
# --------------------------------------------------------------------------- #


def test_a_background_voice_over_the_end_of_the_question():
    lines, _, result = call(0.3, noise="voice")
    assert verdict(lines, result) == "re-ask"


def test_b_voice_bursts_and_a_late_yes():
    lines, _, result = call(2.0, noise="bursts")
    assert verdict(lines, result) == "accept"


@pytest.mark.parametrize("phase", [0.0, 0.1, 0.2, 0.3, 0.4, 0.5])
@pytest.mark.parametrize("stt_final_s", [0.3, 0.9])
def test_b_wherever_the_bursts_fall(phase, stt_final_s):
    """A burst just after the transcript cancels its endpoint, which left the turn open for good."""
    lines, _, result = call(2.0 + phase, noise="bursts", stt_final_s=stt_final_s)
    assert verdict(lines, result) == A
    lines, _, result = call(0.1 + phase, noise="bursts", stt_final_s=stt_final_s)
    assert verdict(lines, result) in (A, Q)


def test_c_continuous_bursts_do_not_drop_one_yes_after_another():
    lines, _, result = call(0.3, 12.0, 16.0, noise="bursts")
    assert lines[:3] == [QUESTION, QUESTION, REPLY]


def test_d_a_yes_the_voice_detector_missed():
    lines, _, result = call(0.3, noise="vad miss")
    assert verdict(lines, result) == "re-ask"
    lines, _, result = call(2.0, noise="vad miss")
    assert verdict(lines, result) == "accept"


# --------------------------------------------------------------------------- #
#  Every combination
# --------------------------------------------------------------------------- #

ONSETS = {
    "20 ms": ("+", 0.02), "200 ms": ("+", 0.2), "800 ms": ("+", 0.8),
    "last 1 s": -0.8, "+300 ms": 0.3, "+1.5 s": 1.5, "+2 s": 2.0, "+4 s": 4.0,
}
A, Q, R = "accept", "re-ask", "refuse"
MATRIX = {
    #            20 200 800 last +.3 +1.5 +2 +4
    "clean":    (R, R, R, A, A, A, A, A),
    "voice":    (R, R, R, Q, Q, A, A, A),
    "bursts":   (R, R, R, Q, Q, A, A, A),
    "vad miss": (R, R, R, Q, Q, A, A, A),
}


@pytest.mark.parametrize("noise", MATRIX)
@pytest.mark.parametrize("onset", ONSETS)
def test_matrix(noise, onset):
    lines, began, result = call(ONSETS[onset], noise=noise)
    assert verdict(lines, result) == MATRIX[noise][list(ONSETS).index(onset)]
    # Whatever the verdict, the agent says something next, noise or not.
    assert len(lines) > 1, "the agent went silent"
    if verdict(lines, result) == Q:
        # Straight away: 0.5 s of speech, STT and the endpoint, then TTS.
        said_at = began[0] + len(QUESTION.split()) * SECONDS_PER_WORD + max(0.0, ONSETS[onset])
        assert began[1] - said_at < 3


@pytest.mark.parametrize("stt_final_s", [0.1, 0.9])
@pytest.mark.parametrize("noise", MATRIX)
@pytest.mark.parametrize("onset", [("+", 0.02), ("+", 1.5), -2.0, -1.5, -1.2])
def test_a_yes_before_the_last_second_never_counts(onset, noise, stt_final_s):
    """However slow the STT, up to the lag we allow for (0.5 s of speech and 0.9 s)."""
    lines, _, result = call(onset, noise=noise, stt_final_s=stt_final_s)
    assert verdict(lines, result) in (Q, R) and len(lines) > 1


# --------------------------------------------------------------------------- #
#  Other questions, on a clean line
# --------------------------------------------------------------------------- #

STATEMENT = "Your balance is nine thousand rupees."


@pytest.mark.parametrize("onset", [0.02, 0.2, 0.8])
def test_a_yes_before_a_question_after_a_statement_was_heard(onset):
    lines, _, result = call(("+", onset), question=f"{STATEMENT} {QUESTION}")
    assert verdict(lines, result) == "refuse"


@pytest.mark.parametrize("question", ["Theek hai?", f"{STATEMENT} Theek hai?"])
def test_a_very_short_question(question):
    """640 ms long: at 20 and 200 ms the caller cannot know what is asked."""
    for onset in (0.02, 0.2):
        lines, _, result = call(("+", onset), question=question)
        assert verdict(lines, result) != "accept" and lines[1] == "Theek hai?"
    for onset in (-0.2, 0.0, 0.8):
        lines, _, result = call(onset, question=question)
        assert verdict(lines, result) == "accept"


def test_words_from_an_stt_reconnection_may_be_old():
    """They arrive late because the socket was down, not because they were said late."""
    question = Question("Pay?", closing_from=99.0, heard_at=100.0)
    late = Reply("haan", None, first_word_at=104.0, last_word_at=104.0)
    assert judge(question, late) is Verdict.ACCEPT
    old = replace(late, caught_up_at=103.5, backlog_from=95.0, voice=((96.0, 97.0), (101.0, 101.5)))
    assert judge(question, old) is Verdict.UNSURE
    assert judge(question, replace(old, voice=((101.0, 101.5),))) is Verdict.ACCEPT


def test_without_timing_only_a_late_yes_counts():
    segments = [{"text": "Pay?", "audio_ms": 0.0}]
    question = closing_question(segments, heard_at=100.0)
    reply = Reply("haan", None, 100.6, 100.6, voice=((100.2, 100.6),))
    assert judge(question, reply) is Verdict.UNSURE
    assert judge(question, replace(reply, first_word_at=101.6)) is Verdict.ACCEPT


# --------------------------------------------------------------------------- #
#  Asking again
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("noise", ["bursts", "vad miss"])
def test_a_yes_to_the_repeated_question_counts(noise):
    lines, _, _ = call(0.3, 10.0, noise=noise)
    assert lines[:3] == [QUESTION, QUESTION, REPLY]


def test_a_question_is_repeated_at_most_twice(monkeypatch):
    """Only if the caller's words never can be placed; here the lag allowance is endless."""
    monkeypatch.setattr(engine, "STT_LAG_S", 1_000.0)
    lines, _, result = call(0.3, 9.0, 18.0, 27.0, noise="vad miss", listen_s=10)
    assert lines.count(QUESTION) == 3 and REPLY not in lines
    # Then the usual silence prompt.
    assert [e.data["action"] for e in result.of_type(EventType.SILENCE_TIMEOUT)][:1] == ["prompt"]


def test_only_the_question_is_repeated():
    lines, _, _ = call(0.3, noise="vad miss", question=f"{STATEMENT} {QUESTION}")
    assert lines[1] == QUESTION
