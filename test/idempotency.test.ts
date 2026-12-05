import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { after, afterEach, before, describe, it } from "node:test";
import { canonicalJson, requestHash } from "../src/idempotency/idempotency";
import { createTestEnv, type TestEnv } from "./helpers";

describe("idempotency keys", () => {
  let env: TestEnv;
  let merchant: string;
  before(async () => {
    env = await createTestEnv();
    merchant = await env.merchant();
  });
  afterEach(() => env.assertLedgerOk());
  after(() => env.close());

  const countIntents = async () => (await env.ctx.pool.query(`SELECT count(*)::int AS n FROM payment_intents`)).rows[0].n;

  it("requires an Idempotency-Key on money-moving endpoints", async () => {
    const res = await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant });
    assert.equal(res.status, 400);
    assert.equal(res.body.error.code, "idempotency_key_missing");
  });

  it("same key + same request twice -> identical response, one payment", async () => {
    const before = await countIntents();
    const key = randomUUID();
    const body = { amount: 1000, currency: "usd", merchant };
    const first = await env.post("/v1/payment_intents", body, key);
    const second = await env.post("/v1/payment_intents", body, key);
    assert.equal(first.status, 200);
    assert.deepEqual(second, first);
    assert.equal(await countIntents(), before + 1);
  });

  it("treats the same JSON with keys in a different order as the same request", async () => {
    const key = randomUUID();
    const a = await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, key);
    const b = await env.post("/v1/payment_intents", { merchant, currency: "usd", amount: 1000 }, key);
    assert.deepEqual(b, a);
  });

  it("same key + different request -> rejected, nothing created", async () => {
    const key = randomUUID();
    await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, key);
    const before = await countIntents();
    const res = await env.post("/v1/payment_intents", { amount: 2000, currency: "usd", merchant }, key);
    assert.equal(res.status, 400);
    assert.equal(res.body.error.code, "idempotency_key_reused");
    assert.equal(await countIntents(), before);
  });

  it("saves 4xx errors and replays them instead of re-running", async () => {
    const key = randomUUID();
    const bad = await env.post("/v1/payment_intents", { amount: 10, currency: "usd", merchant }, key);
    assert.equal(bad.status, 400);
    assert.equal(bad.body.error.code, "amount_too_small");
    const again = await env.post("/v1/payment_intents", { amount: 10, currency: "usd", merchant }, key);
    assert.deepEqual(again, bad);
    const row = await env.ctx.pool.query(`SELECT recovery_point, response_code FROM idempotency_keys WHERE key = $1`, [key]);
    assert.equal(row.rows[0].recovery_point, "finished");
    assert.equal(row.rows[0].response_code, 400);
  });

  it("10 identical requests at the same instant -> exactly one execution", async () => {
    const before = await countIntents();
    const key = randomUUID();
    const body = { amount: 1234, currency: "usd", merchant };
    const results = await Promise.all(Array.from({ length: 10 }, () => env.post("/v1/payment_intents", body, key)));

    const ok = results.filter((r) => r.status === 200);
    const inProgress = results.filter((r) => r.status === 409);
    assert.equal(ok.length + inProgress.length, 10, JSON.stringify(results.map((r) => r.status)));
    assert.ok(ok.length >= 1);
    // Every 200 is the replay of the same single payment.
    assert.equal(new Set(ok.map((r) => r.body.id)).size, 1);
    for (const r of inProgress) assert.equal(r.body.error.code, "idempotency_key_in_use");
    assert.equal(await countIntents(), before + 1);
  });

  it("confirming one payment with two different keys charges once (state machine guard)", async () => {
    const created = await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, randomUUID());
    const id = created.body.id;
    const [a, b] = await Promise.all([
      env.post(`/v1/payment_intents/${id}/confirm`, { payment_method: "pm_card_visa" }, randomUUID()),
      env.post(`/v1/payment_intents/${id}/confirm`, { payment_method: "pm_card_visa" }, randomUUID()),
    ]);
    const statuses = [a.status, b.status].sort();
    assert.deepEqual(statuses, [200, 400]);
    const loser = a.status === 400 ? a : b;
    assert.equal(loser.body.error.code, "payment_intent_unexpected_state");
    const charges = await env.ctx.pool.query(`SELECT count(*)::int AS n FROM processor.charges WHERE idempotency_key LIKE $1`, [
      `${id}%`,
    ]);
    assert.equal(charges.rows[0].n, 1);
  });

  it("hashes requests canonically", () => {
    assert.equal(canonicalJson({ b: 1, a: [2, { d: 1, c: 2 }] }), '{"a":[2,{"c":2,"d":1}],"b":1}');
    const h = (params: unknown) => requestHash({ method: "POST", path: "/x", params });
    assert.equal(h({ a: 1, b: 2 }), h({ b: 2, a: 1 }));
    assert.notEqual(h({ a: 1 }), h({ a: 2 }));
    assert.notEqual(requestHash({ method: "POST", path: "/x", params: {} }), requestHash({ method: "POST", path: "/y", params: {} }));
  });
});
