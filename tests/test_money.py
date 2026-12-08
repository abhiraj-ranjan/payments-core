from __future__ import annotations

import random

import pytest

from payments_core.errors import ApiError
from payments_core.money import MAX_AMOUNT, calculate_fee, fee_share_for_refund, parse_amount, parse_currency


def test_calculates_fees_with_integer_maths_rounded_half_up() -> None:
    assert calculate_fee(1000, "usd") == 29 + 30  # $10.00 -> 59c
    assert calculate_fee(50, "usd") == 1 + 30  # 1.45 rounds down to 1
    assert calculate_fee(1500, "usd") == 44 + 30  # 43.5 rounds up to 44
    assert calculate_fee(50000, "inr") == 1450 + 300  # Rs 500 -> Rs 17.50
    assert calculate_fee(MAX_AMOUNT, "usd") == (MAX_AMOUNT * 290 + 5000) // 10000 + 30


def test_never_charges_a_fee_larger_than_the_amount() -> None:
    for amount in range(1, 101):
        assert calculate_fee(amount, "usd") <= amount


@pytest.mark.parametrize("bad", [10.5, -100, 0, "1000", None, True, float("nan")])
def test_rejects_invalid_amounts(bad: object) -> None:
    with pytest.raises(ApiError):
        parse_amount(bad, "usd")


def test_amount_limits() -> None:
    with pytest.raises(ApiError, match="at least 50"):
        parse_amount(49, "usd")
    with pytest.raises(ApiError, match="at most"):
        parse_amount(MAX_AMOUNT + 1, "usd")
    assert parse_amount(49, "usd", enforce_minimum=False) == 49
    assert parse_amount(50, "usd") == 50


def test_accepts_known_currencies_case_insensitively() -> None:
    assert parse_currency("USD") == "usd"
    assert parse_currency("inr") == "inr"
    with pytest.raises(ApiError):
        parse_currency("xyz")
    with pytest.raises(ApiError):
        parse_currency(None)


def test_fee_shares_add_up_to_exactly_the_fee_across_any_refund_sequence() -> None:
    # Property test: random payments split into random partial refunds. The fee
    # shares must always add up to exactly the fee, never more or less.
    for _ in range(2_000):
        amount = 50 + random.randrange(1_000_000)
        fee = calculate_fee(amount, "usd")
        refunded = fee_refunded = 0
        while refunded < amount:
            left = amount - refunded
            part = left if random.random() < 0.3 else 1 + random.randrange(left)
            share = fee_share_for_refund(
                payment_amount=amount, fee=fee, refund_amount=part,
                already_refunded=refunded, fee_already_refunded=fee_refunded,
            )
            assert 0 <= share <= part
            refunded += part
            fee_refunded += share
        assert fee_refunded == fee, f"amount={amount}"


def test_exact_for_very_large_amounts() -> None:
    # In JavaScript fee * amount above 2^53 loses precision; Python ints don't.
    amount = MAX_AMOUNT
    fee = calculate_fee(amount, "usd")
    share = fee_share_for_refund(
        payment_amount=amount, fee=fee, refund_amount=amount - 1, already_refunded=0, fee_already_refunded=0
    )
    assert share == fee * (amount - 1) // amount
