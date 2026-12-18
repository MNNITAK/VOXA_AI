"""System prompt contract: AI identity and call direction.

The product rule is that the agent is an AI and says so when asked. The prompt
previously told the model *not* to mention being an AI, which contradicts the
mandatory disclosure the compliance gate adds to outbound greetings, and it
described every call - including ones the agent places - as "answering calls".
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from core.config.prompt import VOICE_RULES, build_system_prompt
from core.config.schemas import AgentConfig


def _config() -> AgentConfig:
    return AgentConfig(name="Smile Dental Care Reception", system_prompt="Book appointments.")


def test_voice_rules_do_not_tell_the_agent_to_hide_being_an_ai():
    lowered = VOICE_RULES.lower()
    assert "mention that you are an ai" not in lowered
    assert "never pretend to be human" in lowered or "never claim to be human" in lowered


@pytest.mark.parametrize("direction", [None, "outbound", "inbound", "web"])
def test_prompt_confirms_ai_identity_when_asked(direction):
    prompt = build_system_prompt(_config(), direction=direction).lower()
    assert "ai assistant" in prompt
    assert "if the caller asks whether you are" in prompt
    assert "mention that you are an ai" not in prompt


def test_outbound_identity_does_not_say_answering_calls():
    prompt = build_system_prompt(_config(), direction="outbound")
    assert "answering calls" not in prompt
    assert "calling on behalf of" in prompt.lower()


def test_inbound_identity_says_answering_calls():
    prompt = build_system_prompt(_config(), direction="inbound")
    assert "answering calls" in prompt


@pytest.mark.parametrize("direction", [None, "web", "something-else"])
def test_unknown_direction_uses_neutral_wording(direction):
    prompt = build_system_prompt(_config(), direction=direction)
    assert "answering calls" not in prompt
    assert "calling on behalf of" not in prompt.lower()


def test_session_builds_a_direction_aware_prompt():
    from core.engine.session import VoiceSession
    from core.providers.registry import DictCredentialResolver

    session = VoiceSession(
        "call-prompt", _config(), DictCredentialResolver({}), direction="outbound"
    )
    assert "answering calls" not in session.context.system_prompt
    assert "calling on behalf of" in session.context.system_prompt.lower()
