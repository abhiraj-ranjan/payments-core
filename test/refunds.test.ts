import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { after, afterEach, before, describe, it } from "node:test";
import { merchantAccountId } from "../src/ledger/ledger";
import { createTestEnv, sleep, type TestEnv } from "./helpers";

describe("refunds", () => {
  let env: TestEnv;
  before(async () => {
    env = await createTestEnv({ idempotencyLockTimeoutMs: 300 });
  });
  afterEach(async () => {
    env.ctx.faults.clear();
    await env.assertLedgerOk();
  });
  after(() => env.close());

  const refund = (payment_intent: string, amount?: number, key = randomUUID()) =>
    env.post("/v1/refunds", amount === undefined ? { payment_intent } : { payment_intent, amount }, key);
  const processorRefunds = async (piId: string) =>
    (
      await env.ctx.pool.query(
        `SELECT pr.amount FROM processor.refunds pr JOIN refunds r ON r.id = pr.idempotency_key WHERE r.payment_intent_id = $1`,
        [piId],
      )
    ).rows;
  const merchantBalance = async (merchant: string) =>
    (await env.ctx.pool.query(`SELECT balance FROM accounts WHERE id = $1`, [merchantAccountId(merchant, "usd")])).rows[0]
      .balance;

  it("partial refunds then a full refund: amounts and fee shares add up exactly", async () => {
    const merchant = await env.merchant();
    const pi = await env.paidIntent(1000, "usd", merchant); // fee 59, merchant gets 941
    assert.equal(await merchantBalance(merchant), 941);

    const r1 = await refund(pi.id, 300);
    const r2 = await refund(pi.id, 300);
    const r3 = await refund(pi.id); // the remaining 400
    for (const r of [r1, r2, r3]) assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.deepEqual([r1.body.amount, r2.body.amount, r3.body.amount], [300, 300, 400]);
    // floor(59*300/1000)=17, floor(59*600/1000)=35 -> 18, then 59-35=24
    assert.deepEqual([r1.body.fee_refunded, r2.body.fee_refunded, r3.body.fee_refunded], [17, 18, 24]);
    assert.equal(r1.body.fee_refunded + r2.body.fee_refunded + r3.body.fee_refunded, 59);

    // Fully refunded: the merchant is back to exactly zero, nothing lost to rounding.
    assert.equal(await merchantBalance(merchant), 0);
    const after = await env.get(`/v1/payment_intents/${pi.id}`);
    assert.equal(after.body.amount_refunded, 1000);
    assert.equal((await processorRefunds(pi.id)).length, 3);
  });

  it("rejects refunding more than what is left, and refunding a fully refunded payment", async () => {
    const pi = await env.paidIntent(1000);
    const tooMuch = await refund(pi.id, 1001);
    assert.equal(tooMuch.status, 400);
    assert.equal(tooMuch.body.error.code, "amount_too_large");
    assert.equal((await refund(pi.id)).status, 200);
    const again = await refund(pi.id, 1);
    assert.equal(again.status, 400);
    assert.equal(again.body.error.code, "charge_already_refunded");
  });

  it("rejects refunding a payment that has not succeeded", async () => {
    const merchant = await env.merchant();
    const created = await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, randomUUID());
    const res = await refund(created.body.id, 100);
    assert.equal(res.status, 400);
    assert.equal(res.body.error.code, "payment_intent_unexpected_state");
  });

  it("concurrent refunds can never exceed the payment amount", async () => {
    const pi = await env.paidIntent(1000);
    // 10 refunds of 300 at once: at most 3 fit into 1000.
    const results = await Promise.all(Array.from({ length: 10 }, () => refund(pi.id, 300)));
    const ok = results.filter((r) => r.status === 200);
    assert.equal(ok.length, 3, JSON.stringify(results.map((r) => r.status)));
    for (const r of results.filter((r) => r.status !== 200)) assert.equal(r.body.error.code, "amount_too_large");
    const total = (await processorRefunds(pi.id)).reduce((s, r) => s + r.amount, 0);
    assert.equal(total, 900);
  });

  it("crash after reserving funds -> retry finishes, refunded exactly once", async () => {
    const pi = await env.paidIntent(1000);
    const key = randomUUID();
    env.ctx.faults.inject("refund.crash_after_ledger", { remaining: 1 });
    const crashed = await refund(pi.id, 500, key);
    assert.equal(crashed.status, 500);
    assert.equal((await processorRefunds(pi.id)).length, 0, "processor not called yet");

    await sleep(400);
    const done = await refund(pi.id, 500, key);
    assert.equal(done.status, 200);
    assert.equal(done.body.status, "succeeded");
    assert.equal((await processorRefunds(pi.id)).length, 1);
    const ledgerRefunds = await env.ctx.pool.query(`SELECT count(*)::int AS n FROM ledger_transactions WHERE reference LIKE 'refund:%' AND description LIKE $1`, [
      `%${pi.id}`,
    ]);
    assert.equal(ledgerRefunds.rows[0].n, 1, "money reserved only once");
  });

  it("crash after the processor refunded -> retry finishes, processor refunded exactly once", async () => {
    const pi = await env.paidIntent(1000);
    const key = randomUUID();
    env.ctx.faults.inject("refund.crash_after_processor", { remaining: 1 });
    assert.equal((await refund(pi.id, 500, key)).status, 500);
    assert.equal((await processorRefunds(pi.id)).length, 1);

    await sleep(400);
    const done = await refund(pi.id, 500, key);
    assert.equal(done.status, 200);
    assert.equal((await processorRefunds(pi.id)).length, 1, "must not refund twice");
    assert.equal((await env.get(`/v1/payment_intents/${pi.id}`)).body.amount_refunded, 500);
  });

  it("lost processor response on refund -> retry, refunded once", async () => {
    const pi = await env.paidIntent(1000);
    const key = randomUUID();
    env.ctx.faults.inject("processor.response_lost", { remaining: 1 });
    assert.equal((await refund(pi.id, 200, key)).status, 503);
    const done = await refund(pi.id, 200, key);
    assert.equal(done.status, 200);
    assert.equal((await processorRefunds(pi.id)).length, 1);
  });
});
