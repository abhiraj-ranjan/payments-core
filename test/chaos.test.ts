import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { after, before, describe, it } from "node:test";
import { systemAccountId } from "../src/ledger/ledger";
import { createTestEnv, postUntilFinal, runWithConcurrency, type TestEnv } from "./helpers";

/**
 * The final proof. Hundreds of payments and refunds run in parallel while
 * random failures fire everywhere: processor unreachable, processor responses
 * lost after charging, and our own process "crashing" between phases.
 *
 * Clients behave like real ones: they retry with the same idempotency key
 * until they get a final answer. Afterwards we compare our records with the
 * processor's records. Any double charge, lost charge, double refund or
 * ledger drift fails the test.
 */

const PAYMENTS = Number(process.env.CHAOS_PAYMENTS ?? 300);

describe("chaos", () => {
  let env: TestEnv;
  before(async () => {
    env = await createTestEnv({ idempotencyLockTimeoutMs: 100 });
  });
  after(() => env.close());

  it(`${PAYMENTS} payments + refunds under random faults: no double charges, books balance`, async () => {
    const merchants = [await env.merchant(), await env.merchant(), await env.merchant()];

    env.ctx.faults
      .inject("processor.network_error", { probability: 0.1 })
      .inject("processor.response_lost", { probability: 0.1 })
      .inject("confirm.crash_after_processor", { probability: 0.08 })
      .inject("refund.crash_after_ledger", { probability: 0.08 })
      .inject("refund.crash_after_processor", { probability: 0.08 });

    const outcomes = { succeeded: 0, declined: 0, refunds: 0 };

    const tasks = Array.from({ length: PAYMENTS }, (_, i) => async () => {
      const merchant = merchants[i % merchants.length]!;
      const amount = 50 + Math.floor(Math.random() * 100_000);
      const created = await postUntilFinal(env, "/v1/payment_intents", { amount, currency: "usd", merchant }, randomUUID());
      assert.equal(created.status, 200, JSON.stringify(created.body));
      const id = created.body.id;

      const paymentMethod = Math.random() < 0.85 ? "pm_card_visa" : "pm_card_chargeDeclined";
      const confirmed = await postUntilFinal(
        env,
        `/v1/payment_intents/${id}/confirm`,
        { payment_method: paymentMethod },
        randomUUID(),
      );
      if (paymentMethod === "pm_card_visa") {
        assert.equal(confirmed.status, 200, JSON.stringify(confirmed.body));
        assert.equal(confirmed.body.status, "succeeded");
        outcomes.succeeded++;
      } else {
        assert.equal(confirmed.status, 402, JSON.stringify(confirmed.body));
        outcomes.declined++;
        return;
      }

      // Half the payments get refunded: sometimes partially, sometimes in two parts.
      if (Math.random() < 0.5) {
        const first = 1 + Math.floor(Math.random() * amount);
        const r1 = await postUntilFinal(env, "/v1/refunds", { payment_intent: id, amount: first }, randomUUID());
        assert.equal(r1.status, 200, JSON.stringify(r1.body));
        outcomes.refunds++;
        if (first < amount && Math.random() < 0.5) {
          const r2 = await postUntilFinal(env, "/v1/refunds", { payment_intent: id }, randomUUID());
          assert.equal(r2.status, 200, JSON.stringify(r2.body));
          outcomes.refunds++;
        }
      }
    });

    await runWithConcurrency(tasks, 25);
    env.ctx.faults.clear();
    const db = env.ctx.pool;
    const one = async (sql: string) => (await db.query(sql)).rows[0];

    // 1. Nothing is stuck half-way.
    assert.equal((await one(`SELECT count(*)::int AS n FROM payment_intents WHERE status = 'processing'`)).n, 0);
    assert.equal((await one(`SELECT count(*)::int AS n FROM refunds WHERE status = 'pending'`)).n, 0);

    // 2. Every succeeded payment has exactly one successful processor charge,
    //    and it is the one we recorded. No charge exists without a payment.
    const succeeded = await db.query(`SELECT id, processor_charge_id, amount FROM payment_intents WHERE status = 'succeeded'`);
    assert.equal(succeeded.rowCount, outcomes.succeeded);
    const charges = await db.query(`SELECT id, idempotency_key, amount FROM processor.charges WHERE status = 'succeeded'`);
    assert.equal(charges.rowCount, outcomes.succeeded, "processor successful charges == succeeded payments");
    const chargeById = new Map(charges.rows.map((c) => [c.id, c]));
    for (const pi of succeeded.rows) {
      const charge = chargeById.get(pi.processor_charge_id);
      assert.ok(charge, `payment ${pi.id} points at a real charge`);
      assert.ok(charge.idempotency_key.startsWith(`${pi.id}_attempt_`));
      assert.equal(charge.amount, pi.amount);
    }

    // 3. Exactly one ledger capture per succeeded payment.
    assert.equal(
      (await one(`SELECT count(*)::int AS n FROM ledger_transactions WHERE reference LIKE 'capture:%'`)).n,
      outcomes.succeeded,
    );

    // 4. Every refund we report happened exactly once at the processor.
    const ours = await one(`SELECT count(*)::int AS n, COALESCE(sum(amount), 0)::bigint AS total FROM refunds WHERE status = 'succeeded'`);
    const theirs = await one(`SELECT count(*)::int AS n, COALESCE(sum(amount), 0)::bigint AS total FROM processor.refunds`);
    assert.equal(ours.n, outcomes.refunds);
    assert.deepEqual(theirs, ours, "processor refunds == our refunds");

    // 5. The ledger matches the outside world: what the processor owes us is
    //    exactly its successful charges minus its refunds.
    const receivable = (await one(`SELECT balance FROM accounts WHERE id = '${systemAccountId.processorReceivable("usd")}'`)).balance;
    const chargedTotal = charges.rows.reduce((s, c) => s + c.amount, 0);
    assert.equal(receivable, chargedTotal - theirs.total);
    // ...and it is fully split between merchants and fees.
    const owed = (await one(`SELECT sum(balance)::bigint AS s FROM accounts WHERE id LIKE 'mer\\_%' OR id = '${systemAccountId.feeRevenue("usd")}'`)).s;
    assert.equal(owed, receivable);

    // 6. The full ledger audit passes.
    await env.assertLedgerOk();

    // 7. Prove the chaos actually happened.
    const fired = Object.fromEntries(env.ctx.faults.fired);
    console.log("chaos outcomes:", outcomes, "faults fired:", fired);
    for (const point of [
      "processor.network_error",
      "processor.response_lost",
      "confirm.crash_after_processor",
      "refund.crash_after_ledger",
      "refund.crash_after_processor",
    ] as const) {
      assert.ok((env.ctx.faults.fired.get(point) ?? 0) > 0, `fault ${point} never fired`);
    }
  });
});
