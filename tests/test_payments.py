from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from payments_core.db import Conn
from payments_core.idempotency.idempotency import KeyRow, LostLockError, PhaseContext, Respond
from payments_core.ledger.ledger import fee_revenue_account, merchant_account

from .helpers import Res, TestEnv


def new_key() -> str:
    return str(uuid.uuid4())


@pytest.fixture(scope="module")
async def merchant(env: TestEnv) -> str:
    return await env.merchant()


async def create(env: TestEnv, merchant: str, amount: int = 1000) -> str:
    res = await env.post("/v1/payment_intents", {"amount": amount, "currency": "usd", "merchant": merchant}, new_key())
    assert res.status == 200
    return str(res.body["id"])


async def confirm(env: TestEnv, pi: str, key: str, payment_method: str = "pm_card_visa") -> Res:
    return await env.post(f"/v1/payment_intents/{pi}/confirm", {"payment_method": payment_method}, key)


async def processor_charges(env: TestEnv, pi: str) -> list[dict[str, Any]]:
    """Charges the fake processor holds for this intent (all attempts)."""
    return await env.rows(
        r"SELECT id, status FROM processor.charges WHERE idempotency_key LIKE %s", (f"{pi}\\_attempt\\_%",)
    )


async def captures(env: TestEnv, pi: str) -> int:
    return int(await env.scalar("SELECT count(*) FROM ledger_transactions WHERE reference = %s", (f"capture:{pi}",)))


async def balance(env: TestEnv, account: str) -> int:
    value = await env.scalar("SELECT balance FROM accounts WHERE id = %s", (account,))
    return int(value or 0)


async def test_happy_path_create_confirm_succeeded_with_correct_ledger_entries(env: TestEnv, merchant: str) -> None:
    merchant_before = await balance(env, merchant_account(merchant, "usd"))
    fees_before = await balance(env, fee_revenue_account("usd"))
    pi = await create(env, merchant, 1000)
    res = await confirm(env, pi, new_key())
    assert res.status == 200
    assert res.body["status"] == "succeeded"
    assert res.body["application_fee_amount"] == 59
    assert await balance(env, merchant_account(merchant, "usd")) == merchant_before + 941
    assert await balance(env, fee_revenue_account("usd")) == fees_before + 59
    assert len(await processor_charges(env, pi)) == 1
    assert await captures(env, pi) == 1

    events = await env.rows("SELECT type FROM events WHERE data->>'id' = %s ORDER BY created_at", (pi,))
    assert [e["type"] for e in events] == ["payment_intent.created", "payment_intent.succeeded"]


async def test_declined_card_then_a_new_card_succeeds(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    declined = await confirm(env, pi, new_key(), "pm_card_chargeDeclined")
    assert declined.status == 402
    assert declined.body["error"]["code"] == "card_declined"
    assert declined.body["error"]["payment_intent"]["status"] == "requires_payment_method"
    assert await captures(env, pi) == 0  # no money moved

    retry = await confirm(env, pi, new_key(), "pm_card_visa")
    assert retry.status == 200
    assert retry.body["status"] == "succeeded"
    assert sorted(c["status"] for c in await processor_charges(env, pi)) == ["declined", "succeeded"]
    assert await captures(env, pi) == 1


async def test_rejects_confirming_an_already_succeeded_payment(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    await confirm(env, pi, new_key())
    again = await confirm(env, pi, new_key())
    assert again.status == 400
    assert again.body["error"]["code"] == "payment_intent_unexpected_state"
    assert len(await processor_charges(env, pi)) == 1


async def test_rejects_unknown_payment_methods_and_unknown_intents(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    bad = await confirm(env, pi, new_key(), "pm_made_up")
    assert bad.status == 400
    assert bad.body["error"]["param"] == "payment_method"
    missing = await confirm(env, "pi_doesnotexist", new_key())
    assert missing.status == 404


async def test_network_error_before_the_processor_then_retry_charges_once(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    key = new_key()
    env.ctx.faults.inject("processor.network_error", remaining=1)
    first = await confirm(env, pi, key)
    assert first.status == 503
    assert len(await processor_charges(env, pi)) == 0

    second = await confirm(env, pi, key)
    assert second.status == 200
    assert second.body["status"] == "succeeded"
    assert len(await processor_charges(env, pi)) == 1
    assert await captures(env, pi) == 1


async def test_processor_charged_but_response_lost_retry_finds_same_charge(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    key = new_key()
    env.ctx.faults.inject("processor.response_lost", remaining=1)
    first = await confirm(env, pi, key)
    assert first.status == 503
    # The card really was charged, but we don't know it yet.
    assert len(await processor_charges(env, pi)) == 1
    assert (await env.get(f"/v1/payment_intents/{pi}")).body["status"] == "processing"

    second = await confirm(env, pi, key)
    assert second.status == 200
    assert second.body["status"] == "succeeded"
    charges = await processor_charges(env, pi)
    assert len(charges) == 1, "must not charge twice"
    assert second.body["latest_charge"] == charges[0]["id"]
    assert await captures(env, pi) == 1


async def test_server_crash_right_after_charging_recovers_after_lock_timeout(env: TestEnv, merchant: str) -> None:
    pi = await create(env, merchant)
    key = new_key()
    env.ctx.faults.inject("confirm.crash_after_processor", remaining=1)
    crashed = await confirm(env, pi, key)
    assert crashed.status == 500
    assert crashed.body["error"]["code"] == "simulated_crash"
    assert len(await processor_charges(env, pi)) == 1

    # The "dead" request still holds the key: an immediate retry must wait.
    too_soon = await confirm(env, pi, key)
    assert too_soon.status == 409
    assert too_soon.body["error"]["code"] == "idempotency_key_in_use"

    await asyncio.sleep(0.4)  # longer than the 300 ms lock timeout used in tests
    recovered = await confirm(env, pi, key)
    assert recovered.status == 200
    assert recovered.body["status"] == "succeeded"
    assert len(await processor_charges(env, pi)) == 1, "must not charge twice"
    assert await captures(env, pi) == 1

    # And from now on the result is simply replayed.
    assert await confirm(env, pi, key) == recovered


async def test_fencing_a_slow_request_whose_lock_was_taken_over_cannot_commit(env: TestEnv) -> None:
    # Request A is mid-way through (between phases) when its lock expires and
    # request B takes the key over. When A finally tries to commit its next
    # phase, its lock token no longer matches, so its writes are rolled back.
    key = new_key()
    wrote_row = False

    async def started(_k: KeyRow, phase: PhaseContext) -> KeyRow:
        # Simulate B taking over while A was paused.
        async with env.ctx.pool.connection() as conn:
            await conn.execute(
                "UPDATE idempotency_keys SET lock_token = 'request-B', locked_at = now() WHERE key = %s", (key,)
            )

        async def work(conn: Conn) -> Respond:
            nonlocal wrote_row
            await conn.execute("INSERT INTO merchants (id, name) VALUES ('acct_fenced', 'should not exist')")
            wrote_row = True
            return Respond(200, {})

        return await phase.atomic(work)

    with pytest.raises(LostLockError):
        await env.ctx.idempotency.run(key=key, method="POST", path="/test/fencing", params={}, phases={"started": started})

    assert wrote_row is False, "A's phase must be stopped before it runs"
    assert await env.scalar("SELECT count(*) FROM merchants WHERE id = 'acct_fenced'") == 0
    assert await env.scalar("SELECT lock_token FROM idempotency_keys WHERE key = %s", (key,)) == "request-B"


async def test_merchant_endpoints_and_balance_from_the_ledger(env: TestEnv) -> None:
    created = await env.post("/v1/merchants", {"name": "  Chai Shop  "})
    assert created.status == 200
    merchant_id = created.body["id"]
    assert (await env.get(f"/v1/merchants/{merchant_id}")).body["name"] == "Chai Shop"
    assert (await env.get(f"/v1/merchants/{merchant_id}/balance")).body["available"] == []

    await env.paid_intent(1000, "usd", merchant_id)
    await env.paid_intent(5000, "inr", merchant_id)
    balance = await env.get(f"/v1/merchants/{merchant_id}/balance")
    assert balance.status == 200
    assert balance.body["available"] == [
        {"currency": "inr", "amount": 5000 - (145 + 300)},
        {"currency": "usd", "amount": 1000 - 59},
    ]

    assert (await env.post("/v1/merchants", {"name": ""})).status == 400
    assert (await env.get("/v1/merchants/acct_missing")).status == 404
    assert (await env.get("/v1/merchants/acct_missing/balance")).status == 404
