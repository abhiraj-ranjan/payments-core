from __future__ import annotations

import asyncio
import uuid

from payments_core.idempotency.idempotency import canonical_json, compute_request_hash

from .helpers import TestEnv


def new_key() -> str:
    return str(uuid.uuid4())


async def count_intents(env: TestEnv) -> int:
    return int(await env.scalar("SELECT count(*) FROM payment_intents"))


async def test_requires_an_idempotency_key_on_money_moving_endpoints(env: TestEnv) -> None:
    merchant = await env.merchant()
    res = await env.post("/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant})
    assert res.status == 400
    assert res.body["error"]["code"] == "idempotency_key_missing"


async def test_same_key_same_request_twice_gives_identical_response_and_one_payment(env: TestEnv) -> None:
    merchant = await env.merchant()
    before = await count_intents(env)
    key = new_key()
    body = {"amount": 1000, "currency": "usd", "merchant": merchant}
    first = await env.post("/v1/payment_intents", body, key)
    second = await env.post("/v1/payment_intents", body, key)
    assert first.status == 200
    assert second == first
    assert await count_intents(env) == before + 1


async def test_same_json_with_keys_in_a_different_order_is_the_same_request(env: TestEnv) -> None:
    merchant = await env.merchant()
    key = new_key()
    a = await env.post("/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant}, key)
    b = await env.post("/v1/payment_intents", {"merchant": merchant, "currency": "usd", "amount": 1000}, key)
    assert b == a


async def test_same_key_different_request_is_rejected_and_nothing_is_created(env: TestEnv) -> None:
    merchant = await env.merchant()
    key = new_key()
    await env.post("/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant}, key)
    before = await count_intents(env)
    res = await env.post("/v1/payment_intents", {"amount": 2000, "currency": "usd", "merchant": merchant}, key)
    assert res.status == 400
    assert res.body["error"]["code"] == "idempotency_key_reused"
    assert await count_intents(env) == before


async def test_saves_4xx_errors_and_replays_them_instead_of_rerunning(env: TestEnv) -> None:
    merchant = await env.merchant()
    key = new_key()
    bad = await env.post("/v1/payment_intents", {"amount": 10, "currency": "usd", "merchant": merchant}, key)
    assert bad.status == 400
    assert bad.body["error"]["code"] == "amount_too_small"
    again = await env.post("/v1/payment_intents", {"amount": 10, "currency": "usd", "merchant": merchant}, key)
    assert again == bad
    row = (await env.rows("SELECT recovery_point, response_code FROM idempotency_keys WHERE key = %s", (key,)))[0]
    assert row == {"recovery_point": "finished", "response_code": 400}


async def test_10_identical_requests_at_the_same_instant_execute_exactly_once(env: TestEnv) -> None:
    merchant = await env.merchant()
    before = await count_intents(env)
    key = new_key()
    body = {"amount": 1234, "currency": "usd", "merchant": merchant}
    results = await asyncio.gather(*(env.post("/v1/payment_intents", body, key) for _ in range(10)))

    ok = [r for r in results if r.status == 200]
    in_progress = [r for r in results if r.status == 409]
    assert len(ok) + len(in_progress) == 10, [r.status for r in results]
    assert len(ok) >= 1
    # Every 200 is the replay of the same single payment.
    assert len({r.body["id"] for r in ok}) == 1
    assert all(r.body["error"]["code"] == "idempotency_key_in_use" for r in in_progress)
    assert await count_intents(env) == before + 1


async def test_confirming_one_payment_with_two_different_keys_charges_once(env: TestEnv) -> None:
    merchant = await env.merchant()
    created = await env.post("/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant}, new_key())
    pi = created.body["id"]
    a, b = await asyncio.gather(
        env.post(f"/v1/payment_intents/{pi}/confirm", {"payment_method": "pm_card_visa"}, new_key()),
        env.post(f"/v1/payment_intents/{pi}/confirm", {"payment_method": "pm_card_visa"}, new_key()),
    )
    assert sorted([a.status, b.status]) == [200, 400]
    loser = a if a.status == 400 else b
    assert loser.body["error"]["code"] == "payment_intent_unexpected_state"
    charges = await env.scalar("SELECT count(*) FROM processor.charges WHERE idempotency_key LIKE %s", (f"{pi}%",))
    assert charges == 1


def test_hashes_requests_canonically() -> None:
    assert canonical_json({"b": 1, "a": [2, {"d": 1, "c": 2}]}) == '{"a":[2,{"c":2,"d":1}],"b":1}'

    def h(params: object, path: str = "/x") -> str:
        return compute_request_hash("POST", path, params)

    assert h({"a": 1, "b": 2}) == h({"b": 2, "a": 1})
    assert h({"a": 1}) != h({"a": 2})
    assert h({}, "/x") != h({}, "/y")
