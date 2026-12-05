import assert from "node:assert/strict";
import { after, afterEach, before, describe, it } from "node:test";
import { withTransaction } from "../src/db";
import { ApiError } from "../src/errors";
import { createAccount, getAccount, postTransaction, verifyLedger } from "../src/ledger/ledger";
import { createTestEnv, runWithConcurrency, type TestEnv } from "./helpers";

describe("ledger", () => {
  let env: TestEnv;
  before(async () => {
    env = await createTestEnv();
    // A funding account (allowed to go negative, like a bank's capital account)
    // and some customer wallets that must never go negative.
    await createAccount(env.ctx.pool, {
      id: "funding",
      name: "Funding",
      currency: "usd",
      normalBalance: "debit",
      allowNegative: true,
    });
    for (let i = 0; i < 20; i++) {
      await createAccount(env.ctx.pool, { id: `wallet_${i}`, name: `Wallet ${i}`, currency: "usd", normalBalance: "credit" });
    }
    await createAccount(env.ctx.pool, { id: "eur_wallet", name: "EUR wallet", currency: "eur", normalBalance: "credit" });
  });
  afterEach(() => env.assertLedgerOk());
  after(() => env.close());

  const post = (input: Parameters<typeof postTransaction>[1]) =>
    withTransaction(env.ctx.pool, (c) => postTransaction(c, input));

  const transfer = (from: string, to: string, amount: number, reference: string) =>
    post({
      description: "transfer",
      reference,
      currency: "usd",
      entries: [
        { accountId: from, direction: "debit", amount },
        { accountId: to, direction: "credit", amount },
      ],
    });

  it("posts a balanced transaction and updates balances", async () => {
    // Fund wallet_0 with 10_000: debit funding (asset up), credit wallet (liability up).
    await post({
      description: "fund",
      reference: "fund:0",
      currency: "usd",
      entries: [
        { accountId: "funding", direction: "debit", amount: 10_000 },
        { accountId: "wallet_0", direction: "credit", amount: 10_000 },
      ],
    });
    assert.equal((await getAccount(env.ctx.pool, "wallet_0"))!.balance, 10_000);
    assert.equal((await getAccount(env.ctx.pool, "funding"))!.balance, 10_000);
  });

  it("rejects an unbalanced transaction in the application", async () => {
    await assert.rejects(
      post({
        description: "bad",
        reference: "bad:1",
        currency: "usd",
        entries: [
          { accountId: "funding", direction: "debit", amount: 100 },
          { accountId: "wallet_1", direction: "credit", amount: 99 },
        ],
      }),
      /unbalanced/,
    );
  });

  it("rejects an unbalanced transaction in the DATABASE even if the app check is bypassed", async () => {
    // Raw SQL straight past postTransaction: the deferred trigger must catch it at COMMIT.
    await assert.rejects(
      withTransaction(env.ctx.pool, async (c) => {
        await c.query(`INSERT INTO ledger_transactions (id, description, reference) VALUES ('ltx_raw', 'raw', 'raw:1')`);
        await c.query(
          `INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
           VALUES ('ltx_raw', 'funding', 'debit', 500, 'usd'), ('ltx_raw', 'wallet_1', 'credit', 400, 'usd')`,
        );
      }),
      /does not balance/,
    );
  });

  it("rejects a single-entry transaction in the database", async () => {
    await assert.rejects(
      withTransaction(env.ctx.pool, async (c) => {
        await c.query(`INSERT INTO ledger_transactions (id, description, reference) VALUES ('ltx_one', 'one', 'one:1')`);
        await c.query(
          `INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
           VALUES ('ltx_one', 'funding', 'debit', 500, 'usd')`,
        );
      }),
      /fewer than 2 entries/,
    );
  });

  it("rejects an overdraft and leaves balances unchanged", async () => {
    const before = (await getAccount(env.ctx.pool, "wallet_0"))!.balance;
    await assert.rejects(transfer("wallet_0", "wallet_1", before + 1, "overdraft:1"), (err) => {
      assert.ok(err instanceof ApiError);
      assert.equal(err.code, "insufficient_funds");
      return true;
    });
    assert.equal((await getAccount(env.ctx.pool, "wallet_0"))!.balance, before);
  });

  it("the database refuses a negative balance even via raw SQL", async () => {
    await assert.rejects(env.ctx.pool.query(`UPDATE accounts SET balance = -1 WHERE id = 'wallet_5'`), /balance_not_negative/);
  });

  it("is append-only: UPDATE and DELETE of entries are refused", async () => {
    await assert.rejects(env.ctx.pool.query(`UPDATE ledger_entries SET amount = 1`), /append-only/);
    await assert.rejects(env.ctx.pool.query(`DELETE FROM ledger_entries`), /append-only/);
    await assert.rejects(env.ctx.pool.query(`DELETE FROM ledger_transactions`), /append-only/);
  });

  it("refuses to post the same business reference twice", async () => {
    await transfer("wallet_0", "wallet_1", 10, "once:1");
    await assert.rejects(transfer("wallet_0", "wallet_1", 10, "once:1"), /already posted/);
  });

  it("refuses an entry whose currency does not match the account", async () => {
    await assert.rejects(
      post({
        description: "ccy",
        reference: "ccy:1",
        currency: "usd",
        entries: [
          { accountId: "funding", direction: "debit", amount: 10 },
          { accountId: "eur_wallet", direction: "credit", amount: 10 },
        ],
      }),
      /is eur/,
    );
  });

  it("stays correct under heavy concurrency: 2,000 random transfers, 50 at a time", async () => {
    // Give every wallet 1,000.
    for (let i = 0; i < 20; i++) {
      await post({
        description: "seed",
        reference: `seed:${i}`,
        currency: "usd",
        entries: [
          { accountId: "funding", direction: "debit", amount: 1_000 },
          { accountId: `wallet_${i}`, direction: "credit", amount: 1_000 },
        ],
      });
    }
    const walletTotal = async () =>
      (await env.ctx.pool.query(`SELECT sum(balance)::bigint AS s FROM accounts WHERE id LIKE 'wallet\\_%'`)).rows[0].s;
    const totalBefore = await walletTotal();

    let ok = 0;
    let insufficient = 0;
    const tasks = Array.from({ length: 2_000 }, (_, n) => async () => {
      const from = Math.floor(Math.random() * 20);
      let to = Math.floor(Math.random() * 20);
      if (to === from) to = (to + 1) % 20;
      try {
        await transfer(`wallet_${from}`, `wallet_${to}`, 1 + Math.floor(Math.random() * 300), `t:${n}`);
        ok++;
      } catch (err) {
        if (err instanceof ApiError && err.code === "insufficient_funds") insufficient++;
        else throw err; // any deadlock or other error fails the test
      }
    });
    await runWithConcurrency(tasks, 50);

    assert.equal(ok + insufficient, 2_000);
    assert.ok(ok > 1_000, `expected most transfers to succeed, got ${ok}`);
    // Money only moved between wallets, so their total is unchanged.
    assert.equal(await walletTotal(), totalBefore);
    const negatives = await env.ctx.pool.query(`SELECT id FROM accounts WHERE balance < 0 AND NOT allow_negative`);
    assert.equal(negatives.rowCount, 0);
    const result = await verifyLedger(env.ctx.pool);
    assert.ok(result.ok, result.problems.join("; "));
  });
});
