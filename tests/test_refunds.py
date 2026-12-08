from __future__ import annotations

import asyncio
import uuid
from typing import Any

from payments_core.ledger.ledger import merchant_account

from .helpers import Res, TestEnv


def new_key() -> str:
    return str(uuid.uuid4())


async def refund(env: TestEnv, pi: str, amount: int | None = None, key: str | None = None) -> Res:
    body: dict[str, Any] = {"payment_intent": pi}
    if amount is not None:
        body["amount"] = amount
    return await env.post("/v1/refunds", body, key or new_key())


async def processor_refunds(env: TestEnv, pi: str) -> list[dict[str, Any]]:
    return await env.rows(
        """SELECT pr.amount FROM processor.refunds pr JOIN refunds r ON r.id = pr.idempotency_key
            WHERE r.payment_intent_id = %s""",
        (pi,),
    )


async def merchant_balance(env: TestEnv, merchant: str) -> int:
    return int(await env.scalar("SELECT balance FROM accounts WHERE id = %s", (merchant_account(merchant, "usd"),)))


async def test_partial_then_full_refund_amounts_and_fee_shares_add_up_exactly(env: TestEnv) -> None:
    merchant = await env.merchant()
    pi = await env.paid_intent(1000, "usd", merchant)  # fee 59, merchant gets 941
    assert await merchant_balance(env, merchant) == 941

    r1 = await refund(env, pi["id"], 300)
    r2 = await refund(env, pi["id"], 300)
    r3 = await refund(env, pi["id"])  # the remaining 400
    for r in (r1, r2, r3):
        assert r.status == 200, r.body
    assert [r.body["amount"] for r in (r1, r2, r3)] == [300, 300, 400]
    # floor(59*300/1000)=17, floor(59*600/1000)=35 -> 18, then 59-35=24
    assert [r.body["fee_refunded"] for r in (r1, r2, r3)] == [17, 18, 24]

    # Fully refunded: the merchant is back to exactly zero, nothing lost to rounding.
    assert await merchant_balance(env, merchant) == 0
    assert (await env.get(f"/v1/payment_intents/{pi['id']}")).body["amount_refunded"] == 1000
    assert len(await processor_refunds(env, pi["id"])) == 3


async def test_rejects_over_refunds_and_refunding_a_fully_refunded_payment(env: TestEnv) -> None:
    pi = await env.paid_intent(1000)
    too_much = await refund(env, pi["id"], 1001)
    assert too_much.status == 400
    assert too_much.body["error"]["code"] == "amount_too_large"
    assert (await refund(env, pi["id"])).status == 200
    again = await refund(env, pi["id"], 1)
    assert again.status == 400
    assert again.body["error"]["code"] == "charge_already_refunded"


async def test_rejects_refunding_a_payment_that_has_not_succeeded(env: TestEnv) -> None:
    merchant = await env.merchant()
    created = await env.post("/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant}, new_key())
    res = await refund(env, created.body["id"], 100)
    assert res.status == 400
    assert res.body["error"]["code"] == "payment_intent_unexpected_state"


async def test_concurrent_refunds_can_never_exceed_the_payment_amount(env: TestEnv) -> None:
    pi = await env.paid_intent(1000)
    # 10 refunds of 300 at once: at most 3 fit into 1000.
    results = await asyncio.gather(*(refund(env, pi["id"], 300) for _ in range(10)))
    ok = [r for r in results if r.status == 200]
    assert len(ok) == 3, [r.status for r in results]
    assert all(r.body["error"]["code"] == "amount_too_large" for r in results if r.status != 200)
    assert sum(r["amount"] for r in await processor_refunds(env, pi["id"])) == 900


async def test_crash_after_reserving_funds_then_retry_refunds_exactly_once(env: TestEnv) -> None:
    pi = await env.paid_intent(1000)
    key = new_key()
    env.ctx.faults.inject("refund.crash_after_ledger", remaining=1)
    crashed = await refund(env, pi["id"], 500, key)
    assert crashed.status == 500
    assert len(await processor_refunds(env, pi["id"])) == 0, "processor not called yet"

    await asyncio.sleep(0.4)
    done = await refund(env, pi["id"], 500, key)
    assert done.status == 200
    assert done.body["status"] == "succeeded"
    assert len(await processor_refunds(env, pi["id"])) == 1
    reserved = await env.scalar(
        "SELECT count(*) FROM ledger_transactions WHERE reference LIKE 'refund:%%' AND description LIKE %s",
        (f"%{pi['id']}",),
    )
    assert reserved == 1, "money reserved only once"


async def test_crash_after_processor_refunded_then_retry_refunds_exactly_once(env: TestEnv) -> None:
    pi = await env.paid_intent(1000)
    key = new_key()
    env.ctx.faults.inject("refund.crash_after_processor", remaining=1)
    assert (await refund(env, pi["id"], 500, key)).status == 500
    assert len(await processor_refunds(env, pi["id"])) == 1

    await asyncio.sleep(0.4)
    done = await refund(env, pi["id"], 500, key)
    assert done.status == 200
    assert len(await processor_refunds(env, pi["id"])) == 1, "must not refund twice"
    assert (await env.get(f"/v1/payment_intents/{pi['id']}")).body["amount_refunded"] == 500


async def test_lost_processor_response_on_refund_then_retry_refunds_once(env: TestEnv) -> None:
    pi = await env.paid_intent(1000)
    key = new_key()
    env.ctx.faults.inject("processor.response_lost", remaining=1)
    assert (await refund(env, pi["id"], 200, key)).status == 503
    done = await refund(env, pi["id"], 200, key)
    assert done.status == 200
    assert len(await processor_refunds(env, pi["id"])) == 1
