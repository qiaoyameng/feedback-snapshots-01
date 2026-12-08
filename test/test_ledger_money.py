"""Exact money encoding regressions."""

import pytest

from msgpack.ledger import (
    CENTS,
    YUAN_TEXT,
    amount_cents,
    canonical_yuan_text,
    decode_amount,
)


def test_integer_cents_are_exact():
    assert decode_amount(12345) == (CENTS, 12345)
    assert decode_amount(0) == (CENTS, 0)
    assert decode_amount(-7) == (CENTS, -7)


def test_decimal_yuan_text_maps_to_the_same_cents():
    assert decode_amount("123.45") == (YUAN_TEXT, 12345)
    assert decode_amount("0.01") == (YUAN_TEXT, 1)
    assert decode_amount("-9.99") == (YUAN_TEXT, -999)
    assert decode_amount("1.50") == (YUAN_TEXT, 150)
    assert decode_amount("7") == (YUAN_TEXT, 700)
    assert amount_cents("123.45") == amount_cents(12345)


def test_canonical_text_round_trip():
    for cents in (0, 1, 99, 100, 123456789, -4205):
        text = canonical_yuan_text(cents)
        assert decode_amount(text) == (YUAN_TEXT, cents)


@pytest.mark.parametrize(
    "bad",
    [
        "1.234",
        "123.450",
        " 12.34",
        "12.34 ",
        "1e2",
        "1_2.34",
        "+12.34",
        "NaN",
        "Infinity",
        "",
    ],
)
def test_non_canonical_or_imprecise_text_is_rejected(bad):
    with pytest.raises(ValueError):
        decode_amount(bad)


def test_booleans_and_floats_are_never_amounts():
    with pytest.raises(ValueError):
        decode_amount(True)
    with pytest.raises(ValueError):
        decode_amount(1.5)
