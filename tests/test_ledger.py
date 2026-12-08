from __future__ import annotations

import random
from collections.abc import AsyncIterator

import psycopg
import pytest

from payments_core.db import Conn, with_transaction
from payments_core.errors import ApiError
from payments_core.ledger.ledger import Entry, create_account, get_account, post_transaction, verify_ledger

from .helpers import TestEnv, close_test_env, create_test_env, run_with_concurrency


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[TestEnv]:
    e = await create_test_env()
    # A funding account (allowed to go negative, like a bank's capital account)
    # and customer wallets that must never go negative.
    await create_account(e.ctx.pool, id="funding", name="Funding", currency="usd", normal_balance="debit", allow_negative=True)
    for i in range(20):
        await create_account(e.ctx.pool, id=f"wallet_{i}", name=f"Wallet {i}", currency="usd", normal_balance="credit")
    await create_account(e.ctx.pool, id="eur_wallet", name="EUR wallet", currency="eur", normal_balance="credit")
    yield e
    await close_test_env(e)


async def post(env: TestEnv, reference: str, entries: list[Entry], currency: str = "usd") -> str:
    async def tx(conn: Conn) -> str:
        return await post_transaction(conn, description="test", reference=reference, currency=currency, entries=entries)

    return await with_transaction(env.ctx.pool, tx)


async def transfer(env: TestEnv, src: str, dst: str, amount: int, reference: str) -> str:
    return await post(env, reference, [Entry(src, "debit", amount), Entry(dst, "credit", amount)])


async def raw_tx(env: TestEnv, *statements: str) -> None:
    """Run raw SQL in one transaction, bypassing post_transaction entirely."""

    async def tx(conn: Conn) -> None:
        for s in statements:
            await conn.execute(s)  # type: ignore[arg-type]

    await with_transaction(env.ctx.pool, tx)


async def balance(env: TestEnv, account: str) -> int:
    acct = await get_account(env.ctx.pool, account)
    assert acct is not None
    return int(acct["balance"])


async def test_posts_a_balanced_transaction_and_updates_balances(env: TestEnv) -> None:
    # Fund wallet_0 with 10_000: debit funding (asset up), credit wallet (liability up).
    await post(env, "fund:0", [Entry("funding", "debit", 10_000), Entry("wallet_0", "credit", 10_000)])
    assert await balance(env, "wallet_0") == 10_000
    assert await balance(env, "funding") == 10_000


async def test_rejects_an_unbalanced_transaction_in_the_application(env: TestEnv) -> None:
    with pytest.raises(ValueError, match="unbalanced"):
        await post(env, "bad:1", [Entry("funding", "debit", 100), Entry("wallet_1", "credit", 99)])


async def test_database_rejects_unbalanced_transaction_even_if_app_check_is_bypassed(env: TestEnv) -> None:
    # Raw SQL straight past post_transaction: the deferred trigger must catch it at COMMIT.
    with pytest.raises(psycopg.errors.RaiseException, match="does not balance"):
        await raw_tx(
            env,
            "INSERT INTO ledger_transactions (id, description, reference) VALUES ('ltx_raw', 'raw', 'raw:1')",
            """INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
               VALUES ('ltx_raw', 'funding', 'debit', 500, 'usd'), ('ltx_raw', 'wallet_1', 'credit', 400, 'usd')""",
        )


async def test_database_rejects_a_single_entry_transaction(env: TestEnv) -> None:
    with pytest.raises(psycopg.errors.RaiseException, match="fewer than 2 entries"):
        await raw_tx(
            env,
            "INSERT INTO ledger_transactions (id, description, reference) VALUES ('ltx_one', 'one', 'one:1')",
            """INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
               VALUES ('ltx_one', 'funding', 'debit', 500, 'usd')""",
        )


async def test_rejects_an_overdraft_and_leaves_balances_unchanged(env: TestEnv) -> None:
    before = await balance(env, "wallet_0")
    with pytest.raises(ApiError) as excinfo:
        await transfer(env, "wallet_0", "wallet_1", before + 1, "overdraft:1")
    assert excinfo.value.code == "insufficient_funds"
    assert await balance(env, "wallet_0") == before


async def test_database_refuses_a_negative_balance_even_via_raw_sql(env: TestEnv) -> None:
    with pytest.raises(psycopg.errors.CheckViolation, match="balance_not_negative"):
        await raw_tx(env, "UPDATE accounts SET balance = -1 WHERE id = 'wallet_5'")


async def test_ledger_is_append_only(env: TestEnv) -> None:
    for statement in ("UPDATE ledger_entries SET amount = 1", "DELETE FROM ledger_entries", "DELETE FROM ledger_transactions"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            await raw_tx(env, statement)


async def test_refuses_to_post_the_same_reference_twice(env: TestEnv) -> None:
    await transfer(env, "wallet_0", "wallet_1", 10, "once:1")
    with pytest.raises(ValueError, match="already posted"):
        await transfer(env, "wallet_0", "wallet_1", 10, "once:1")


async def test_refuses_an_entry_whose_currency_does_not_match_the_account(env: TestEnv) -> None:
    with pytest.raises(ValueError, match="is eur"):
        await post(env, "ccy:1", [Entry("funding", "debit", 10), Entry("eur_wallet", "credit", 10)])


async def test_stays_correct_under_heavy_concurrency_2000_transfers_50_at_a_time(env: TestEnv) -> None:
    for i in range(20):  # give every wallet 1,000
        await post(env, f"seed:{i}", [Entry("funding", "debit", 1_000), Entry(f"wallet_{i}", "credit", 1_000)])

    async def wallet_total() -> int:
        return int(await env.scalar(r"SELECT sum(balance)::bigint FROM accounts WHERE id LIKE 'wallet\_%'"))

    total_before = await wallet_total()
    outcome = {"ok": 0, "insufficient": 0}

    def make_task(n: int):  # type: ignore[no-untyped-def]
        async def task() -> None:
            src = random.randrange(20)
            dst = (src + 1 + random.randrange(19)) % 20
            try:
                await transfer(env, f"wallet_{src}", f"wallet_{dst}", 1 + random.randrange(300), f"t:{n}")
                outcome["ok"] += 1
            except ApiError as err:
                assert err.code == "insufficient_funds"  # any deadlock or other error fails the test
                outcome["insufficient"] += 1

        return task

    await run_with_concurrency([make_task(n) for n in range(2_000)], 50)

    assert outcome["ok"] + outcome["insufficient"] == 2_000
    assert outcome["ok"] > 1_000, outcome
    # Money only moved between wallets, so their total is unchanged.
    assert await wallet_total() == total_before
    assert await env.scalar("SELECT count(*) FROM accounts WHERE balance < 0 AND NOT allow_negative") == 0
    result = await verify_ledger(env.ctx.pool)
    assert result.ok, result.problems
