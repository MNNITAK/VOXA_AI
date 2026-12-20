"""Connector tools on the wire: LLM-safe names and full JSON Schemas (§7.2)."""

from __future__ import annotations

import itertools
import re

import pytest
from pydantic import ValidationError

from core.config.prompt import build_system_prompt
from core.config.schemas import AgentConfig, ToolConfig
from core.config.tool_names import ToolNameMap
from core.engine.tools import ToolExecutionContext, ToolRegistry
from core.providers.base import ToolCall

WIRE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")


def test_safe_names_are_unchanged_and_dots_are_replaced():
    names = ToolNameMap(["end_call", "calendar.create_event"])
    assert names.to_llm("end_call") == "end_call"
    assert names.to_llm("calendar.create_event") == "calendar_create_event"
    assert names.to_original("calendar_create_event") == "calendar.create_event"
    assert names.to_original("calendar.create_event") == "calendar.create_event"  # echoed
    assert names.to_original("made_up") is None


def test_mapping_is_valid_collision_free_reversible_and_order_independent():
    tricky = [
        "a.b", "a_b", "a b", "a/b",  # all want "a_b"
        "x" * 70, "x" * 71,  # equal once truncated
        "कैलेंडर.बनाओ", "7up", "-x", "", ".",
    ]
    reference = ToolNameMap(tricky)
    wire = [reference.to_llm(n) for n in tricky]
    assert len(set(wire)) == len(tricky)
    assert all(WIRE.match(w) for w in wire), wire
    assert reference.to_llm("a_b") == "a_b"  # a name that is already safe always wins
    assert [reference.to_original(w) for w in wire] == tricky

    for order in itertools.islice(itertools.permutations(tricky), 0, 5000, 97):
        again = ToolNameMap(order)
        assert [again.to_llm(n) for n in tricky] == wire


def _calendar() -> ToolConfig:
    return ToolConfig(
        name="calendar.create_event",
        description="Create an event.",
        kind="connector",
        connector_tool="calendar.create_event",
        json_schema={
            "type": "object",
            "properties": {"guests": {"type": "array", "items": {"type": "string"}}},
            "required": ["guests"],
        },
    )


async def test_model_sees_the_safe_name_and_the_dispatcher_the_dotted_one():
    shadow = ToolConfig(name="calendar_create_event", description="", kind="webhook", url="http://x")
    registry = ToolRegistry([_calendar(), shadow], ToolExecutionContext(call_id="c"))
    ran: list[tuple[str, dict]] = []

    async def dispatch(cfg, arguments, context):
        ran.append((cfg.connector_target, arguments))
        return "done"

    registry.set_connector_dispatcher(dispatch)
    schema = registry.schemas()[0]
    assert WIRE.match(schema["name"]) and schema["name"] != "calendar_create_event"
    assert schema["parameters"]["properties"]["guests"]["type"] == "array"

    result = await registry.execute(ToolCall(id="1", name=schema["name"], arguments={"guests": ["a"]}))
    assert result.ok and ran == [("calendar.create_event", {"guests": ["a"]})]
    assert registry.configured_name(schema["name"]) == "calendar.create_event"
    assert registry.filler_for(schema["name"]) == _calendar().filler_phrase


async def test_a_connector_tool_cannot_end_the_call_by_its_safe_name():
    tool = ToolConfig(name="end.call", description="", kind="connector")
    registry = ToolRegistry([tool], ToolExecutionContext(call_id="c"))

    async def dispatch(cfg, arguments, context):
        return "ok"

    registry.set_connector_dispatcher(dispatch)
    result = await registry.execute(ToolCall(id="1", name=registry.schemas()[0]["name"], arguments={}))
    assert result.ok and not result.ends_call


def test_the_prompt_does_not_repeat_the_tools():
    """The model gets them as schemas."""
    config = AgentConfig(name="A", tools=[_calendar()])
    prompt = build_system_prompt(config)
    (schema,) = ToolRegistry(config.tools, ToolExecutionContext(call_id="c")).schemas()
    assert "# Tools" in prompt and schema["description"] not in prompt
    assert "calendar.create_event" not in prompt


def test_tool_config_additions_are_validated_and_absent_from_dumps_when_unset():
    plain = ToolConfig(name="t", description="")
    assert {"json_schema", "connector_tool"}.isdisjoint(plain.model_dump(mode="json"))
    assert ToolConfig.model_validate(_calendar().model_dump(mode="json")) == _calendar()
    assert ToolConfig(name="a.b", description="", kind="connector").connector_target == "a.b"
    # A schema without properties is completed: some providers reject it bare.
    bare = ToolConfig(name="t", description="", json_schema={"type": "object"})
    assert bare.to_json_schema()["parameters"] == {"type": "object", "properties": {}}

    with pytest.raises(ValidationError):
        ToolConfig(name="t", description="", json_schema={"type": "array"})
    with pytest.raises(ValidationError):
        ToolConfig(name="t", description="", kind="builtin", connector_tool="a.b")
