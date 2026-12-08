"""A stand-in for a real card processor's API.

What matters is how it behaves, not how it is stored:
 - It lives OUTSIDE our database transactions (it uses its own autocommitted
   queries), so a charge it makes is NOT rolled back if our code fails
   afterwards. That is exactly the problem real payment systems face.
 - It is idempotent: the same idempotency key always returns the same charge.
   That is what makes it safe for us to retry after a crash.
 - It can fail in the two ways that matter (see faults.py):
     network_error  - request never arrived, nothing happened
     response_lost  - the charge happened, but we never heard back

Test payment methods (same names as Stripe's test cards):
  pm_card_visa, pm_card_mastercard  -> succeed
  pm_card_chargeDeclined            -> declined (generic_decline)
  pm_card_insufficientFunds         -> declined (insufficient_funds)
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass

from ..db import Pool, execute, fetch_one
from ..errors import RetryableError
from ..faults import Faults
from ..ids import new_id

TEST_PAYMENT_METHODS: dict[str, str | None] = {
    "pm_card_visa": None,
    "pm_card_mastercard": None,
    "pm_card_chargeDeclined": "generic_decline",
    "pm_card_insufficientFunds": "insufficient_funds",
}


@dataclass(frozen=True)
class ProcessorCharge:
    id: str
    status: str  # "succeeded" | "declined"
    decline_code: str | None


class FakeProcessor:
    def __init__(self, pool: Pool, faults: Faults, latency_ms: int = 0) -> None:
        self._pool = pool
        self._faults = faults
        self._latency_ms = latency_ms

    async def _network(self) -> None:
        if self._latency_ms > 0:
            await asyncio.sleep(random.random() * self._latency_ms / 1000)
        if self._faults.should_fire("processor.network_error"):
            raise RetryableError("processor unreachable (simulated network error)")

    def _after_side_effect(self) -> None:
        if self._faults.should_fire("processor.response_lost"):
            raise RetryableError("processor response lost after the operation completed (simulated timeout)")

    async def charge(self, *, idempotency_key: str, amount: int, currency: str, payment_method: str) -> ProcessorCharge:
        await self._network()
        decline_code = TEST_PAYMENT_METHODS.get(payment_method)
        status = "declined" if decline_code else "succeeded"

        # INSERT ... ON CONFLICT DO NOTHING, then read back: whichever request
        # arrives first wins and every repeat gets the same charge.
        await execute(
            self._pool,
            """INSERT INTO processor.charges (id, idempotency_key, amount, currency, payment_method, status, decline_code)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING""",
            (new_id("ch"), idempotency_key, amount, currency, payment_method, status, decline_code),
        )
        row = await fetch_one(
            self._pool,
            "SELECT id, status, decline_code, amount, currency FROM processor.charges WHERE idempotency_key = %s",
            (idempotency_key,),
        )
        assert row is not None
        if row["amount"] != amount or row["currency"] != currency:
            raise RuntimeError(f"processor idempotency key {idempotency_key} reused with different parameters")
        self._after_side_effect()
        return ProcessorCharge(id=row["id"], status=row["status"], decline_code=row["decline_code"])

    async def refund(self, *, idempotency_key: str, charge_id: str, amount: int) -> str:
        await self._network()
        await execute(
            self._pool,
            """INSERT INTO processor.refunds (id, idempotency_key, charge_id, amount)
               VALUES (%s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING""",
            (new_id("pr"), idempotency_key, charge_id, amount),
        )
        row = await fetch_one(self._pool, "SELECT id FROM processor.refunds WHERE idempotency_key = %s", (idempotency_key,))
        assert row is not None
        self._after_side_effect()
        return str(row["id"])
