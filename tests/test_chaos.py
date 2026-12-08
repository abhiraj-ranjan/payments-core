"""The final proof. Hundreds of payments and refunds run in parallel while
random failures fire everywhere: processor unreachable, processor responses
lost after charging, and our own process "crashing" between phases.

Clients behave like real ones: they retry with the same idempotency key until
they get a final answer. Afterwards we compare our records with the
processor's records. Any double charge, lost charge, double refund or ledger
drift fails the test.

  CHAOS_PAYMENTS=1000 python -m pytest tests/test_chaos.py -s
"""

from __future__ import annotations

import os
import random
import uuid
from collections.abc import AsyncIterator

import pytest

from payments_core.ledger.ledger import fee_revenue_account, processor_receivable_account

from .helpers import TestEnv, close_test_env, create_test_env, post_until_final, run_with_concurrency

PAYMENTS = int(os.environ.get("CHAOS_PAYMENTS", "300"))
FAULT_POINTS = (
    "processor.network_error",
    "processor.response_lost",
    "confirm.crash_after_processor",
    "refund.crash_after_ledger",
    "refund.crash_after_processor",
)


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[TestEnv]:
    e = await create_test_env(idempotency_lock_timeout_ms=100)
    yield e
    await close_test_env(e)


async def test_payments_and_refunds_under_random_faults_no_double_charges_books_balance(env: TestEnv) -> None:
    merchants = [await env.merchant() for _ in range(3)]
    (
        env.ctx.faults.inject("processor.network_error", probability=0.1)
        .inject("processor.response_lost", probability=0.1)
        .inject("confirm.crash_after_processor", probability=0.08)
        .inject("refund.crash_after_ledger", probability=0.08)
        .inject("refund.crash_after_processor", probability=0.08)
    )
    outcomes = {"succeeded": 0, "declined": 0, "refunds": 0}

    def make_task(i: int):  # type: ignore[no-untyped-def]
        async def task() -> None:
            amount = 50 + random.randrange(100_000)
            created = await post_until_final(
                env, "/v1/payment_intents",
                {"amount": amount, "currency": "usd", "merchant": merchants[i % 3]}, str(uuid.uuid4()),
            )
            assert created.status == 200, created.body
            pi = created.body["id"]

            payment_method = "pm_card_visa" if random.random() < 0.85 else "pm_card_chargeDeclined"
            confirmed = await post_until_final(
                env, f"/v1/payment_intents/{pi}/confirm", {"payment_method": payment_method}, str(uuid.uuid4())
            )
            if payment_method == "pm_card_visa":
                assert confirmed.status == 200, confirmed.body
                assert confirmed.body["status"] == "succeeded"
                outcomes["succeeded"] += 1
            else:
                assert confirmed.status == 402, confirmed.body
                outcomes["declined"] += 1
                return

            # Half the payments get refunded: sometimes partially, sometimes in two parts.
            if random.random() < 0.5:
                first = 1 + random.randrange(amount)
                r1 = await post_until_final(env, "/v1/refunds", {"payment_intent": pi, "amount": first}, str(uuid.uuid4()))
                assert r1.status == 200, r1.body
                outcomes["refunds"] += 1
                if first < amount and random.random() < 0.5:
                    r2 = await post_until_final(env, "/v1/refunds", {"payment_intent": pi}, str(uuid.uuid4()))
                    assert r2.status == 200, r2.body
                    outcomes["refunds"] += 1

        return task

    await run_with_concurrency([make_task(i) for i in range(PAYMENTS)], 25)
    env.ctx.faults.clear()

    # 1. Nothing is stuck half-way.
    assert await env.scalar("SELECT count(*) FROM payment_intents WHERE status = 'processing'") == 0
    assert await env.scalar("SELECT count(*) FROM refunds WHERE status = 'pending'") == 0

    # 2. Every succeeded payment has exactly one successful processor charge,
    #    and it is the one we recorded. No charge exists without a payment.
    succeeded = await env.rows("SELECT id, processor_charge_id, amount FROM payment_intents WHERE status = 'succeeded'")
    assert len(succeeded) == outcomes["succeeded"]
    charges = await env.rows("SELECT id, idempotency_key, amount FROM processor.charges WHERE status = 'succeeded'")
    assert len(charges) == outcomes["succeeded"], "processor successful charges == succeeded payments"
    by_id = {c["id"]: c for c in charges}
    for pi in succeeded:
        charge = by_id.get(pi["processor_charge_id"])
        assert charge is not None, f"payment {pi['id']} points at a real charge"
        assert charge["idempotency_key"].startswith(f"{pi['id']}_attempt_")
        assert charge["amount"] == pi["amount"]

    # 3. Exactly one ledger capture per succeeded payment.
    assert await env.scalar("SELECT count(*) FROM ledger_transactions WHERE reference LIKE 'capture:%%'") == outcomes["succeeded"]

    # 4. Every refund we report happened exactly once at the processor.
    ours = (await env.rows("SELECT count(*)::int AS n, COALESCE(sum(amount), 0)::bigint AS total FROM refunds WHERE status = 'succeeded'"))[0]
    theirs = (await env.rows("SELECT count(*)::int AS n, COALESCE(sum(amount), 0)::bigint AS total FROM processor.refunds"))[0]
    assert ours["n"] == outcomes["refunds"]
    assert theirs == ours, "processor refunds == our refunds"

    # 5. The ledger matches the outside world: what the processor owes us is
    #    exactly its successful charges minus its refunds, and that is fully
    #    split between merchants and fees.
    receivable = await env.scalar("SELECT balance FROM accounts WHERE id = %s", (processor_receivable_account("usd"),))
    assert receivable == sum(c["amount"] for c in charges) - theirs["total"]
    owed = await env.scalar(
        r"SELECT sum(balance)::bigint FROM accounts WHERE id LIKE 'mer\_%%' OR id = %s", (fee_revenue_account("usd"),)
    )
    assert owed == receivable

    # 6. The full ledger audit passes.
    await env.assert_ledger_ok()

    # 7. Prove the chaos actually happened.
    fired = dict(env.ctx.faults.fired)
    print(f"\nchaos outcomes: {outcomes} faults fired: {fired} (total {sum(fired.values())})")
    for point in FAULT_POINTS:
        assert fired.get(point, 0) > 0, f"fault {point} never fired"  # type: ignore[call-overload]
