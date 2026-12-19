"""Which words are only listening noises."""

from __future__ import annotations

import pytest

from core.config.schemas import BargeInConfig
from core.engine.turn import BargeInGate


@pytest.fixture
def gate():
    return BargeInGate(BargeInConfig())


@pytest.mark.parametrize(
    "text",
    [
        "theek hai", "Theek hai.", "uh-huh", "Uh huh!", "mm-hmm", "hmmmm", "ஆமாம்", "ஆமா ஆமா",
        "haan haan haan", "accha theek hai", "haan, ji, haan", "ठीक है जी", "अच्छा ठीक है", "అవును సరే",
        "okay okay right",
    ],
)
def test_listening_noises(gate, text):
    assert gate.is_backchannel(text)
    words = text.split()
    for n in range(1, len(words)):
        assert gate.is_backchannel(" ".join(words[:n]), interim=True)


@pytest.mark.parametrize(
    "text",
    [
        "haan lekin", "theek nahi hai", "nahi", "no", "ok stop", "wait", "haan haan suno",
        "accha ek minute", "yes but", "ठीक नहीं है", "ஆமாம் ஆனா", "uh who is this", "ruko", "",
        "haan haan haan haan haan haan haan",
    ],
)
@pytest.mark.parametrize("interim", [False, True])
def test_real_interruptions(gate, text, interim):
    assert not gate.is_backchannel(text, interim=interim)


def test_a_begun_phrase_counts_only_while_it_may_go_on(gate):
    assert gate.is_backchannel("uh", interim=True)
    assert not gate.is_backchannel("uh")
