"""No card number, PIN or OTP is kept: not in a transcript, an event, the live monitor or a prompt."""

from __future__ import annotations

import json
import random
import uuid

import pytest

from control_plane.briefs import analysis, lifecycle
from control_plane.db.models import Call
from control_plane.db.session import session_scope
from control_plane.services.monitor import MonitorHub
from core.engine.events import EventBus, EventType
from core.nlp.cards import mask, mask_dialogue, mask_events, mask_pieces, mask_transcript, mask_value
from core.sim import HangUp, ScriptedAgent, ScriptedCaller, SimCall, run_virtual, sim_agent_config
from tests.events import make_tenant

VISA = "4111 1111 1111 1111"
WORDS = "four one one one, " + "one one one one, " * 3


@pytest.mark.parametrize(
    "text,masked",
    [
        (f"It is {VISA}, okay?", "It is •••• 1111, okay?"),
        ("4111111111111111", "•••• 1111"),
        ("4111-1111-1111-1111 expiry 12/27", "•••• 1111 expiry 12/27"),
        ("4111, 1111, 1111, 1111.", "•••• 1111."),
        ("mera card 4111111111111111है", "mera card •••• 1111है"),
        ("amex 3782 822463 10005", "amex •••• 0005"),
        ("rupay 6521 1111 1111 1110 cvv 123", "rupay •••• 1110 cvv ••••"),
        ("४१११ ११११ ११११ ११११", "•••• 1111"),
        ("5555 5555 5555 4444 12 27 123", "•••• 4444 12 27 123"),
        (WORDS.strip(", "), "•••• 1111"),
        ("four triple one, double one double one, uh, double one double one, double one double one", "•••• 1111"),
        ("forty one eleven eleven eleven eleven eleven eleven eleven", "•••• 1111"),
        (("चार एक एक एक " + "एक एक एक एक " * 3).strip(), "•••• 1111"),
        (("chaar ek ek ek " + "ek ek ek ek " * 3).strip(), "•••• 1111"),
        ("6011000990139424 and 4111111111111111", "•••• 9424 and •••• 1111"),
        ("My OTP is 452189.", "My OTP is ••••."),
        ("4521 is the PIN", "•••• is the PIN"),
        ("otp four five two one eight nine", "otp ••••"),
        ("ओटीपी 4521 है", "ओटीपी •••• है"),
        ("The verification code is 4 5 2 1", "The verification code is ••••"),
        ("CVV 123 and I pay ₹1500", "CVV •••• and I pay ₹1500"),
    ],
)
def test_secrets_are_masked(text, masked):
    assert mask(text) == masked
    assert mask(masked) == masked, "masking twice changes nothing"


@pytest.mark.parametrize(
    "text",
    [
        "Call me on +91 98765 43210.", "0091 98765 43210", "98765 43210, 98765 43211", "9876543210 9876543210",
        "nine eight seven six five four three two one zero", "₹1,50,000 or 1500, 1600, 1700, 1800",
        "45000, 46000, 47000", "on 25/12/2026 at 10:30, or 26/12/2026", "2026-12-25 2026-12-26",
        "order A4111111111111111", "4111 1111 1111 1112", "Aadhaar 2345 6789 0123", "ten twenty thirty", "",
        "My pin code is 411001", "पिन कोड 411001", "The OTP expires on 25/12/2026 at 10:30", "I pay 1500 rupees by OTP",
        "Ask for the OTP, I am at 98765 43210",
    ],
)
def test_everything_else_stays(text):
    assert mask(text) == text


def test_phone_numbers_are_never_taken_for_cards():
    rng = random.Random(1)
    for _ in range(3000):
        one, two = (f"{rng.randrange(6, 10)}{rng.randrange(10**9):09}" for _ in range(2))
        for text in (f"+91{one}", f"0091{one}", f"{one} {two}", f"{one[:5]} {one[5:]}, {two[:5]} {two[5:]}"):
            assert mask(text) == text


def test_a_number_in_pieces():
    assert mask_pieces(["My card is 4111 1111", "and then 1111", "1111. Thanks."]) == [
        "My card is ••••", "••••", "•••• 1111. Thanks.",
    ]
    said = [("user", "4111 1111"), ("agent", "Please don't."), ("user", "1111 1111")]
    lines = mask_transcript([{"speaker": who, "text": text} for who, text in said])
    assert [line["text"] for line in lines] == ["••••", "Please don't.", "•••• 1111"]


def test_a_code_is_the_answer_to_a_line_that_mentions_one():
    said = [("agent", "Please don't share any PIN or OTP."), ("user", "It is 4521."), ("user", "I can pay ₹1500."),
            ("agent", "Fine."), ("user", "Order 4521.")]
    assert mask_dialogue(said) == ["Please don't share any PIN or OTP.", "It is ••••.", "I can pay ₹1500.", "Fine.", "Order 4521."]


def test_structured_values():
    value = {"card": 4111111111111111, "note": [VISA], "at": 1766000000000, "call_id": "4111111111111111", "n": 2}
    assert mask_value(value) == {**value, "card": "•••• 1111", "note": ["•••• 1111"]}
    assert mask_value({"otp": 452189, "upi_pin": "4521", "pincode": "411001", "pinned": 1500}) == {
        "otp": "••••", "upi_pin": "••••", "pincode": "411001", "pinned": 1500,
    }


def test_events_are_masked_before_anybody_sees_them():
    bus, seen = EventBus("c"), []
    bus.subscribe(None, lambda e: seen.append(json.dumps(e.data, ensure_ascii=False)))
    bus.emit(EventType.USER_TRANSCRIPT_INTERIM, text="It is 4111 1111 1111")
    bus.emit(EventType.USER_TRANSCRIPT_INTERIM, text="I can pay 1500")
    bus.emit(EventType.USER_TRANSCRIPT_FINAL, text="It is 4111 1111")
    bus.emit(EventType.USER_TRANSCRIPT_FINAL, text="1111 1111")
    bus.emit(EventType.TURN_COMPLETED, text=f"It is {VISA}")
    bus.emit(EventType.TOOL_CALL_STARTED, tool="note", arguments={"text": VISA})
    bus.emit(EventType.AGENT_TRANSCRIPT, text="What is the OTP?")
    for kind in (EventType.USER_TRANSCRIPT_INTERIM, EventType.USER_TRANSCRIPT_FINAL, EventType.TURN_COMPLETED):
        bus.emit(kind, text="4521 89")
    assert [json.loads(s).get("text") for s in seen[:3]] == ["It is ••••", "I can pay 1500", "It is 4111 1111"]
    assert "1111 1111" not in "".join(seen[3:]) and "4521" not in "".join(seen)
    # The first half is corrected once the rest shows what it was.
    assert "1111 1111" not in json.dumps([e.to_dict() for e in bus.history()])


async def test_the_live_monitor_masks_what_an_older_worker_sends():
    hub = MonitorHub()
    queue = await hub.subscribe("w")
    await queue.get()
    for text in ("4111 1111", "1111 1111"):
        event = {"type": "user.transcript_final", "data": {"text": text}}
        await hub.publish_event("c", event, workspace_id="w")
    await hub.publish_snapshot("c", {"transcript": [{"speaker": "user", "text": VISA}]}, workspace_id="w")
    assert "1111 1111" not in json.dumps([queue.get_nowait() for _ in range(3)])
    assert "1111 1111" not in json.dumps(hub.active_calls("w"))


def test_a_whole_call_keeps_no_card_number_or_otp():
    prompts = []

    class Brain(ScriptedAgent):
        async def reply(self, messages, *args, **kwargs):
            prompts.append(" ".join(m.content for m in messages))
            return await super().reply(messages, *args, **kwargs)

    said = [f"Take my card, {VISA}.", "Or 5555 5555", "5555 4444.", "The OTP is 452189.", "Ring 98765 43210.", HangUp()]
    sim = SimCall(sim_agent_config(), Brain(replies=["Please don't."] * 5), ScriptedCaller(said))
    result = run_virtual(sim.run)
    kept = json.dumps(result.payload, default=str, ensure_ascii=False) + json.dumps(
        [e.to_dict() for e in result.events], default=str, ensure_ascii=False
    )
    for text in (kept, prompts[-1]):
        for secret in ("1111 1111", "5555 5555", "5555 4444", "452189"):
            assert secret not in text
        assert "•••• 1111" in text and "•••• 4444" in text and "98765 43210" in text


async def test_every_stored_call_is_masked_whatever_reported_it():
    tenant = await make_tenant()
    call = await tenant.add(Call(id=str(uuid.uuid4()), direction="inbound", status="in_progress"))
    with tenant.scope():
        async with session_scope() as session:
            await lifecycle.finalise(
                session, call.id, status="completed", transcript=[{"speaker": "user", "text": VISA}],
                events=[{"type": "turn.completed", "timestamp": 1.0, "data": {"text": VISA}}],
                summary=f"Paid with {VISA}.", outcome="unknown", extracted={"card": VISA},
            )
        (stored,) = await tenant.rows(Call)
        row = json.dumps([stored.transcript, stored.events, stored.summary, stored.extracted], ensure_ascii=False)
        assert "1111 1111" not in row and row.count("•••• 1111") == 4

        await analysis._store(
            call.id, stored.analysis_rev,
            {"summary": "The OTP was 452189.", "outcome": "unknown", "sentiment": "neutral", "follow_up": "",
             "extracted": {"otp": "452189", "card": VISA}},
        )
    (stored,) = await tenant.rows(Call)
    assert (stored.summary, stored.extracted) == ("The OTP was ••••.", {"otp": "••••", "card": "•••• 1111"})


def test_events_without_text_pass_unchanged():
    events = [{"type": "metrics.latency", "data": {"ms": 12.5}}, {"type": "x"}, None]
    assert mask_events(events) == events
