import assert from "node:assert/strict";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { after, afterEach, before, beforeEach, describe, it } from "node:test";
import { loadConfig } from "../src/config";
import { withTransaction } from "../src/db";
import { recordEvent } from "../src/events/events";
import {
  SIGNATURE_HEADER,
  SignatureVerificationError,
  signatureHeader,
  verifyWebhookSignature,
} from "../src/webhooks/signature";
import { backoffDelayMs, WebhookWorker } from "../src/webhooks/worker";
import { createTestEnv, sleep, type TestEnv } from "./helpers";

const WEBHOOK_CFG = { maxAttempts: 4, baseDelayMs: 10, maxDelayMs: 40, requestTimeoutMs: 2_000, claimTtlMs: 5_000 };

describe("webhook signatures", () => {
  const secret = "whsec_test";
  const payload = JSON.stringify({ id: "evt_1", type: "payment_intent.succeeded" });

  it("accepts a valid signature", () => {
    verifyWebhookSignature(payload, signatureHeader(payload, secret), secret);
  });

  it("rejects a tampered body, a wrong secret, an old timestamp and a malformed header", () => {
    const header = signatureHeader(payload, secret);
    assert.throws(() => verifyWebhookSignature(payload.replace("evt_1", "evt_2"), header, secret), SignatureVerificationError);
    assert.throws(() => verifyWebhookSignature(payload, header, "whsec_wrong"), SignatureVerificationError);
    const old = signatureHeader(payload, secret, Math.floor(Date.now() / 1000) - 3_600);
    assert.throws(() => verifyWebhookSignature(payload, old, secret), /tolerance/);
    assert.throws(() => verifyWebhookSignature(payload, "garbage", secret), /malformed/);
    assert.throws(() => verifyWebhookSignature(payload, undefined, secret), /missing/);
  });
});

describe("webhook backoff", () => {
  it("grows exponentially, is capped, and is jittered between 0 and the cap", () => {
    const cfg = loadConfig().webhook; // base 1s, cap 1h
    assert.equal(backoffDelayMs(1, cfg, () => 0.999999), 999);
    assert.equal(backoffDelayMs(4, cfg, () => 0.999999), 7_999);
    assert.equal(backoffDelayMs(30, cfg, () => 0.999999), 3_599_996); // capped at 1 hour
    assert.equal(backoffDelayMs(4, cfg, () => 0), 0);
    const samples = new Set(Array.from({ length: 50 }, () => backoffDelayMs(5, cfg)));
    assert.ok(samples.size > 40, "jitter spreads retries out");
  });
});

describe("webhook delivery", () => {
  let env: TestEnv;
  let receiver: Server;
  let url: string;
  let received: { body: string; signature: string | undefined }[] = [];
  let respondWith: () => number = () => 200;
  let endpoint: { id: string; secret: string };

  before(async () => {
    env = await createTestEnv();
    receiver = createServer((req, res) => {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        received.push({ body, signature: req.headers[SIGNATURE_HEADER] as string | undefined });
        res.statusCode = respondWith();
        res.end();
      });
    });
    await new Promise<void>((r) => receiver.listen(0, "127.0.0.1", r));
    url = `http://127.0.0.1:${(receiver.address() as AddressInfo).port}/webhooks`;
    const res = await env.post("/v1/webhook_endpoints", { url });
    assert.equal(res.status, 200);
    assert.match(res.body.secret, /^whsec_/);
    endpoint = res.body;
  });
  beforeEach(async () => {
    received = [];
    respondWith = () => 200;
    // Start each test with an empty queue.
    await env.ctx.pool.query(`UPDATE webhook_deliveries SET status = 'succeeded' WHERE status IN ('pending', 'in_flight')`);
  });
  afterEach(() => env.assertLedgerOk());
  after(async () => {
    await new Promise((r) => receiver.close(r));
    await env.close();
  });

  const worker = () => new WebhookWorker(env.ctx.pool, WEBHOOK_CFG);
  /** Run the worker until nothing is pending (or the time runs out). */
  async function drain(w = worker(), timeoutMs = 5_000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      await w.runOnce();
      const { rows } = await env.ctx.pool.query(
        `SELECT count(*)::int AS n FROM webhook_deliveries WHERE status IN ('pending', 'in_flight')`,
      );
      if (rows[0].n === 0) return;
      await sleep(15);
    }
    throw new Error("deliveries still pending");
  }

  it("delivers signed events for a payment, verifiable with the endpoint secret", async () => {
    const pi = await env.paidIntent(1000);
    await drain();
    const events = received.map((r) => {
      verifyWebhookSignature(r.body, r.signature, endpoint.secret); // throws if invalid
      return JSON.parse(r.body);
    });
    const forPi = events.filter((e) => e.data.object.id === pi.id).map((e) => e.type).sort();
    assert.deepEqual(forPi, ["payment_intent.created", "payment_intent.succeeded"]);
    for (const e of events) assert.match(e.id, /^evt_/);
  });

  it("retries with backoff: fails twice, then succeeds on attempt 3", async () => {
    let calls = 0;
    respondWith = () => (++calls <= 2 ? 500 : 200);
    const merchant = await env.merchant();
    await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, `k-${Date.now()}`);
    await drain();
    const { rows } = await env.ctx.pool.query(
      `SELECT status, attempts, last_status FROM webhook_deliveries ORDER BY id DESC LIMIT 1`,
    );
    assert.deepEqual(rows[0], { status: "succeeded", attempts: 3, last_status: 200 });
    assert.equal(received.length, 3);
  });

  it("gives up after maxAttempts (dead letter), and a manual resend delivers it later", async () => {
    respondWith = () => 500;
    const merchant = await env.merchant();
    const created = await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, `k-dl-${Date.now()}`);
    await drain();
    const { rows } = await env.ctx.pool.query(
      `SELECT d.status, d.attempts, d.last_status, d.event_id FROM webhook_deliveries d
         JOIN events e ON e.id = d.event_id WHERE e.data->>'id' = $1`,
      [created.body.id],
    );
    assert.equal(rows[0].status, "failed");
    assert.equal(rows[0].attempts, WEBHOOK_CFG.maxAttempts);
    assert.equal(rows[0].last_status, 500);

    // The merchant fixes their server and asks for a resend.
    respondWith = () => 200;
    received = [];
    const resend = await env.post(`/v1/events/${rows[0].event_id}/resend`);
    assert.equal(resend.body.deliveries_queued, 1);
    await drain();
    assert.equal(received.length, 1);
    assert.equal(JSON.parse(received[0]!.body).id, rows[0].event_id);
  });

  it("outbox: if the business transaction rolls back, the event never exists", async () => {
    const before = (await env.ctx.pool.query(`SELECT count(*)::int AS n FROM events`)).rows[0].n;
    await assert.rejects(
      withTransaction(env.ctx.pool, async (client) => {
        await recordEvent(client, "payment_intent.succeeded", { id: "pi_rolled_back" });
        throw new Error("something failed after the event was written");
      }),
    );
    const afterCount = (await env.ctx.pool.query(`SELECT count(*)::int AS n FROM events`)).rows[0].n;
    assert.equal(afterCount, before);
    const deliveries = await env.ctx.pool.query(
      `SELECT 1 FROM webhook_deliveries d JOIN events e ON e.id = d.event_id WHERE e.data->>'id' = 'pi_rolled_back'`,
    );
    assert.equal(deliveries.rowCount, 0);
  });

  it("two workers in parallel deliver each webhook exactly once (SKIP LOCKED)", async () => {
    const merchant = await env.merchant();
    for (let i = 0; i < 40; i++) {
      await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, `k-par-${Date.now()}-${i}`);
    }
    const w1 = worker();
    const w2 = worker();
    await Promise.all([drain(w1), drain(w2)]);
    // 40 payment_intent.created events, each received exactly once.
    const ids = received.map((r) => JSON.parse(r.body).id);
    assert.equal(ids.length, 40);
    assert.equal(new Set(ids).size, 40, "no event delivered twice");
  });

  it("reclaims deliveries from a worker that died mid-delivery", async () => {
    const merchant = await env.merchant();
    await env.post("/v1/payment_intents", { amount: 1000, currency: "usd", merchant }, `k-dead-${Date.now()}`);
    // A worker claimed it and then died: in_flight, claim already expired.
    await env.ctx.pool.query(
      `UPDATE webhook_deliveries SET status = 'in_flight', attempts = attempts + 1, claimed_until = now() - interval '1 second'
        WHERE status = 'pending'`,
    );
    await drain();
    assert.equal(received.length, 1);
    const { rows } = await env.ctx.pool.query(`SELECT status, attempts FROM webhook_deliveries ORDER BY id DESC LIMIT 1`);
    assert.deepEqual(rows[0], { status: "succeeded", attempts: 2 });
  });
});
