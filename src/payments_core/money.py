"""Money.

Amounts are integers in the currency's minor unit (cents for USD, paise for
INR). Floats are never used for money: 0.1 + 0.2 != 0.3.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import invalid


@dataclass(frozen=True)
class CurrencyRules:
    min_amount: int  # smallest chargeable amount
    fixed_fee: int  # per-transaction fixed fee


CURRENCIES: dict[str, CurrencyRules] = {
    "usd": CurrencyRules(min_amount=50, fixed_fee=30),
    "eur": CurrencyRules(min_amount=50, fixed_fee=25),
    "gbp": CurrencyRules(min_amount=30, fixed_fee=20),
    "inr": CurrencyRules(min_amount=5000, fixed_fee=300),
}

# Largest amount accepted, like Stripe's 8-digit limit.
MAX_AMOUNT = 99_999_999

# Percentage part of the fee, in basis points (290 bps = 2.9%).
FEE_BPS = 290


def parse_currency(value: object) -> str:
    if not isinstance(value, str) or value.lower() not in CURRENCIES:
        raise invalid("currency_invalid", f"currency must be one of: {', '.join(CURRENCIES)}", "currency")
    return value.lower()


def parse_amount(value: object, currency: str, *, param: str = "amount", enforce_minimum: bool = True) -> int:
    # bool is a subclass of int in Python, so True would otherwise pass as 1.
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise invalid("amount_invalid", f"{param} must be a positive integer in the currency's smallest unit", param)
    if value > MAX_AMOUNT:
        raise invalid("amount_too_large", f"{param} must be at most {MAX_AMOUNT}", param)
    minimum = CURRENCIES[currency].min_amount
    if enforce_minimum and value < minimum:
        raise invalid("amount_too_small", f"{param} must be at least {minimum} {currency}", param)
    return value


def calculate_fee(amount: int, currency: str) -> int:
    """Fee = 2.9% + fixed, rounded half-up to the nearest minor unit, using only
    integer arithmetic. Example: 1000 cents -> 29 + 30 = 59."""
    percentage = (amount * FEE_BPS + 5_000) // 10_000
    return min(amount, percentage + CURRENCIES[currency].fixed_fee)


def fee_share_for_refund(
    *,
    payment_amount: int,
    fee: int,
    refund_amount: int,
    already_refunded: int,
    fee_already_refunded: int,
) -> int:
    """How much of the original fee goes back with a refund.

    Rounding each refund separately loses fractions (three refunds of a third
    each would return 19 + 19 + 19 = 57 of a 59 fee). Instead we round the
    CUMULATIVE amount: after refunding R of A in total, exactly
    floor(fee * R / A) has been returned. Each refund's share is the difference
    between two of those totals, so:
      - after a full refund (R = A) the shares add up to exactly `fee`;
      - each share is between 0 and the refund amount (because fee <= A).

    Python integers have no size limit, so fee * amount can't overflow.
    """
    cumulative = fee * (already_refunded + refund_amount) // payment_amount
    share = cumulative - fee_already_refunded
    return max(0, min(share, refund_amount))
