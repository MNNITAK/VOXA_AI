"""One form for every number (core/utils/phone.py): a second form is a second person."""

from __future__ import annotations

import pytest

from core.utils.phone import caller_number, to_e164

INDIAN = "+919876543210"


@pytest.mark.parametrize(
    "raw",
    [
        "09876543210",  # what the carrier sends
        "919876543210", "+919876543210", "9876543210", "00919876543210", "0919876543210",
        "+9109876543210", "+09876543210", " +91 98765-43210 ", "(0) 98765 43210", "+91.98765.43210",
    ],
)
def test_every_way_of_writing_an_indian_number_is_one_number(raw):
    assert to_e164(raw) == caller_number(raw) == INDIAN


@pytest.mark.parametrize(
    "raw,number",
    [
        ("+14155551234", "+14155551234"), ("0014155551234", "+14155551234"), ("+442071234567", "+442071234567"),
        ("+4155551234", "+4155551234"),  # ten digits after a + are not ours
        ("08071582859", "+918071582859"), ("01123456789", "+911123456789"),  # landlines
    ],
)
def test_foreign_numbers_and_landlines(raw, number):
    assert to_e164(raw) == number


@pytest.mark.parametrize(
    "raw",
    [
        None, "", " ", "0", "00", "+", "unknown", "anonymous", "Restricted", "112", "98765", "0000000000",
        "+91987654321", "+9198765432101", "14155551234", "98765432109876543210", "९८७६५४३२१०", "98765x43210",
    ],
)
def test_what_is_not_certainly_a_number_is_none(raw):
    assert to_e164(raw) is None


@pytest.mark.parametrize(
    "raw,number",
    [
        ("sip_09876543210", INDIAN), ("sip:09876543210@203.0.113.9;user=phone", INDIAN),
        ("<sip:+919876543210@carrier.example>", INDIAN), ("tel:+919876543210", INDIAN),
        ("sip:+14155551234@x", "+14155551234"),
        ("sip:anonymous@anonymous.invalid", None), ("sip_anonymous", None), (None, None),
    ],
)
def test_callers_as_sip_writes_them(raw, number):
    assert caller_number(raw) == number


def test_it_is_stable():
    assert to_e164(to_e164("09876543210")) == INDIAN
