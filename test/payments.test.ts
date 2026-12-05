import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { after, afterEach, before, describe, it } from "node:test";
import { merchantAccountId, systemAccountId } from "../src/ledger/ledger";
import { createTestEnv, sleep, type TestEnv } from "./helpers";

describe("payment intents", () => {
  let env: TestEnv;
  let merchant: string;
  before(async () => {
    env = await createTestEnv({ idempotencyLockTimeoutMs: 300 });
    merchant = await env.merchant();
  });
  afterEach(async () => {
    env.ctx.faults.clear();
    await env.assertLedgerOk();
  });
  after(() => env.close());

  const create = async (amount = 1000) => {
    const res = await env.post("/v1/payment_intents", { amount, currency: "usd", merchant }, randomUUID());
    assert.equal(res.status, 200);
    return res.body.id as string;
  };
  const confirm = (id: string, key: string, payment_method = "pm_card_visa") =>
    env.post(`/v1/payment_intents/${id}/confirm`, { payment_method }, key);

  /** Charges the fake processor holds for this intent (all attempts). */
  const processorCharges = async (id: string) =>
    (
      await env.ctx.pool.query(`SELECT id, status FROM processor.charges WHERE idempotency_key LIKE $1`, [
        `${id}\\_attempt\\_%`,
      ])
    ).rows;
  const captures = async (id: string) =>
    (await env.ctx.pool.query(`SELECT count(*)::int AS n FROM ledger_transactions WHERE reference = $1`, [`capture:${id}`]))
      .rows[0].n;
  const balance = async (account: string) =>
    (await env.ctx.pool.query(`SELECT balance FROM accounts WHERE id = $1`, [account])).rows[0]?.balance ?? 0;

  it("happy path: create -> confirm -> succeeded, with correct ledger entries", async () => {
    const merchantBefore = await balance(merchantAccountId(merchant, "usd"));
    const feesBefore = await balance(systemAccountId.feeRevenue("usd"));
    const id = await create(1000);
    const res = await confirm(id, randomUUID());
    assert.equal(res.status, 200);
    assert.equal(res.body.status, "succeeded");
    assert.equal(res.body.application_fee_amount, 59);
    assert.equal(await balance(merchantAccountId(merchant, "usd")), merchantBefore + 941);
    assert.equal(await balance(systemAccountId.feeRevenue("usd")), feesBefore + 59);
    assert.equal((await processorCharges(id)).length, 1);
    assert.equal(await captures(id), 1);

    const events = await env.ctx.pool.query(`SELECT type FROM events WHERE data->>'id' = $1 ORDER BY created_at`, [id]);
    assert.deepEqual(
      events.rows.map((r) => r.type),
      ["payment_intent.created", "payment_intent.succeeded"],
    );
  });

  it("declined card -> requires_payment_method, 402, no money moves; a new card then succeeds", async () => {
    const id = await create(1000);
    const declined = await confirm(id, randomUUID(), "pm_card_chargeDeclined");
    assert.equal(declined.status, 402);
    assert.equal(declined.body.error.code, "card_declined");
    assert.equal(declined.body.error.payment_intent.status, "requires_payment_method");
    assert.equal(await captures(id), 0);

    const retry = await confirm(id, randomUUID(), "pm_card_visa");
    assert.equal(retry.status, 200);
    assert.equal(retry.body.status, "succeeded");
    const charges = await processorCharges(id);
    assert.deepEqual(charges.map((c) => c.status).sort(), ["declined", "succeeded"]);
    assert.equal(await captures(id), 1);
  });

  it("rejects confirming an already succeeded payment", async () => {
    const id = await create();
    await confirm(id, randomUUID());
    const again = await confirm(id, randomUUID());
    assert.equal(again.status, 400);
    assert.equal(again.body.error.code, "payment_intent_unexpected_state");
    assert.equal((await processorCharges(id)).length, 1);
  });

  it("rejects unknown payment methods and unknown intents", async () => {
    const id = await create();
    const bad = await confirm(id, randomUUID(), "pm_made_up");
    assert.equal(bad.status, 400);
    assert.equal(bad.body.error.param, "payment_method");
    const missing = await confirm("pi_doesnotexist", randomUUID());
    assert.equal(missing.status, 404);
  });

  it("network error BEFORE the processor is reached -> 503, retry succeeds, charged once", async () => {
    const id = await create();
    const key = randomUUID();
    env.ctx.faults.inject("processor.network_error", { remaining: 1 });
    const first = await confirm(id, key);
    assert.equal(first.status, 503);
    assert.equal((await processorCharges(id)).length, 0);

    const second = await confirm(id, key);
    assert.equal(second.status, 200);
    assert.equal(second.body.status, "succeeded");
    assert.equal((await processorCharges(id)).length, 1);
    assert.equal(await captures(id), 1);
  });

  it("processor CHARGED but the response was lost -> retry finds the same charge, charged once", async () => {
    const id = await create();
    const key = randomUUID();
    env.ctx.faults.inject("processor.response_lost", { remaining: 1 });
    const first = await confirm(id, key);
    assert.equal(first.status, 503);
    // The card really was charged, but we don't know it yet.
    assert.equal((await processorCharges(id)).length, 1);
    assert.equal((await env.get(`/v1/payment_intents/${id}`)).body.status, "processing");

    const second = await confirm(id, key);
    assert.equal(second.status, 200);
    assert.equal(second.body.status, "succeeded");
    const charges = await processorCharges(id);
    assert.equal(charges.length, 1, "must not charge twice");
    assert.equal(second.body.latest_charge, charges[0].id);
    assert.equal(await captures(id), 1);
  });

  it("server CRASHES right after charging -> lock held until timeout, then retry completes, charged once", async () => {
    const id = await create();
    const key = randomUUID();
    env.ctx.faults.inject("confirm.crash_after_processor", { remaining: 1 });
    const crashed = await confirm(id, key);
    assert.equal(crashed.status, 500);
    assert.equal(crashed.body.error.code, "simulated_crash");
    assert.equal((await processorCharges(id)).length, 1);

    // The "dead" request still holds the key: an immediate retry must wait.
    const tooSoon = await confirm(id, key);
    assert.equal(tooSoon.status, 409);
    assert.equal(tooSoon.body.error.code, "idempotency_key_in_use");

    await sleep(400); // longer than the 300 ms lock timeout used in tests
    const recovered = await confirm(id, key);
    assert.equal(recovered.status, 200);
    assert.equal(recovered.body.status, "succeeded");
    assert.equal((await processorCharges(id)).length, 1, "must not charge twice");
    assert.equal(await captures(id), 1);

    // And from now on the result is simply replayed.
    const replay = await confirm(id, key);
    assert.deepEqual(replay, recovered);
  });

  it("fencing: a slow request whose lock was taken over cannot commit anything", async () => {
    // Request A is mid-way through (between phases) when its lock expires and
    // request B takes the key over. When A finally tries to commit its next
    // phase, its lock token no longer matches, so its writes are rolled back.
    const key = randomUUID();
    let wroteRow = false;
    await assert.rejects(
      env.ctx.idempotency.run(
        { key, method: "POST", path: "/test/fencing", params: {} },
        {
          started: async (_k, phase) => {
            // Simulate B taking over while A was paused.
            await env.ctx.pool.query(`UPDATE idempotency_keys SET lock_token = 'request-B', locked_at = now() WHERE key = $1`, [
              key,
            ]);
            return phase.atomic(async (client) => {
              await client.query(`INSERT INTO merchants (id, name) VALUES ('acct_fenced', 'should not exist')`);
              wroteRow = true;
              return { kind: "response", code: 200, body: {} };
            });
          },
        },
      ),
      (err: Error) => err.constructor.name === "LostLockError",
    );
    assert.equal(wroteRow, false, "A's phase must be stopped before it runs");
    const row = await env.ctx.pool.query(`SELECT 1 FROM merchants WHERE id = 'acct_fenced'`);
    assert.equal(row.rowCount, 0);
    const keyRow = await env.ctx.pool.query(`SELECT lock_token FROM idempotency_keys WHERE key = $1`, [key]);
    assert.equal(keyRow.rows[0].lock_token, "request-B", "B still owns the key");
  });
});
