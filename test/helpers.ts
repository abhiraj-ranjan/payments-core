import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import pg from "pg";
import { buildServer } from "../src/api/server";
import { createContext } from "../src/app";
import { loadConfig, type Config } from "../src/config";
import type { AppContext } from "../src/context";
import { verifyLedger } from "../src/ledger/ledger";

/**
 * Every test file gets its own brand-new database, created from
 * db/schema.sql and dropped at the end. Tests run against REAL Postgres:
 * locks, constraints and triggers are exactly what we are testing, and a mock
 * would hide the bugs that matter.
 */

const ADMIN_URL = process.env.TEST_DATABASE_ADMIN_URL ?? "postgres://postgres@127.0.0.1:5432/postgres";
const SCHEMA = readFileSync(new URL("../db/schema.sql", import.meta.url), "utf8");

export interface Res<T = any> {
  status: number;
  body: T;
}

export interface TestEnv {
  ctx: AppContext;
  dbName: string;
  post<T = any>(path: string, body?: unknown, idempotencyKey?: string): Promise<Res<T>>;
  get<T = any>(path: string): Promise<Res<T>>;
  /** Create a merchant and return its id. */
  merchant(): Promise<string>;
  /** Create and successfully confirm a payment; returns the payment intent body. */
  paidIntent(amount: number, currency?: string, merchantId?: string): Promise<any>;
  /** Fail the test if the ledger is not perfectly consistent. */
  assertLedgerOk(): Promise<void>;
  close(): Promise<void>;
}

export async function createTestEnv(overrides: Partial<Config> = {}): Promise<TestEnv> {
  const dbName = `test_${randomBytes(6).toString("hex")}`;
  const admin = new pg.Client({ connectionString: ADMIN_URL });
  await admin.connect();
  await admin.query(`CREATE DATABASE ${dbName}`);
  await admin.end();

  const dbUrl = new URL(ADMIN_URL);
  dbUrl.pathname = `/${dbName}`;
  const setup = new pg.Client({ connectionString: dbUrl.toString() });
  await setup.connect();
  await setup.query(SCHEMA);
  await setup.end();

  const config = loadConfig({
    databaseUrl: dbUrl.toString(),
    idempotencyLockTimeoutMs: 300,
    ...overrides,
  });
  const ctx = createContext(config, { poolSize: 40 });
  const server = buildServer(ctx);

  const env: TestEnv = {
    ctx,
    dbName,
    async post(path, body, idempotencyKey) {
      const res = await server.inject({
        method: "POST",
        url: path,
        headers: idempotencyKey ? { "idempotency-key": idempotencyKey } : {},
        payload: (body ?? {}) as object,
      });
      return { status: res.statusCode, body: res.json() };
    },
    async get(path) {
      const res = await server.inject({ method: "GET", url: path });
      return { status: res.statusCode, body: res.json() };
    },
    async merchant() {
      const res = await env.post("/v1/merchants", { name: "Test merchant" });
      assert.equal(res.status, 200);
      return res.body.id;
    },
    async paidIntent(amount, currency = "usd", merchantId) {
      const merchant = merchantId ?? (await env.merchant());
      const created = await env.post("/v1/payment_intents", { amount, currency, merchant }, randomUUID());
      assert.equal(created.status, 200, JSON.stringify(created.body));
      const confirmed = await env.post(
        `/v1/payment_intents/${created.body.id}/confirm`,
        { payment_method: "pm_card_visa" },
        randomUUID(),
      );
      assert.equal(confirmed.status, 200, JSON.stringify(confirmed.body));
      return confirmed.body;
    },
    async assertLedgerOk() {
      const result = await verifyLedger(ctx.pool);
      assert.deepEqual(result.problems, [], "ledger verification failed");
    },
    async close() {
      await server.close();
      await ctx.pool.end();
      // pool.end() resolves slightly before every socket has closed, so wait
      // for the connections to go away instead of force-killing them.
      const a = new pg.Client({ connectionString: ADMIN_URL });
      await a.connect();
      for (let i = 0; ; i++) {
        try {
          await a.query(`DROP DATABASE IF EXISTS ${dbName}`);
          break;
        } catch (err) {
          if (i >= 50) throw err;
          await sleep(100);
        }
      }
      await a.end();
    },
  };
  return env;
}

export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Run `tasks` with at most `limit` in flight at once. */
export async function runWithConcurrency<T>(tasks: (() => Promise<T>)[], limit: number): Promise<T[]> {
  const results: T[] = new Array(tasks.length);
  let next = 0;
  async function worker() {
    while (next < tasks.length) {
      const i = next++;
      results[i] = await tasks[i]!();
    }
  }
  await Promise.all(Array.from({ length: Math.min(limit, tasks.length) }, worker));
  return results;
}

/**
 * Behave like a well-written client: keep retrying with the SAME idempotency
 * key on 5xx and 409 (in progress) until a final answer comes back.
 */
export async function postUntilFinal(
  env: TestEnv,
  path: string,
  body: unknown,
  key: string,
  maxTries = 200,
): Promise<Res> {
  for (let i = 0; i < maxTries; i++) {
    const res = await env.post(path, body, key);
    const retryable = res.status >= 500 || (res.status === 409 && res.body?.error?.code === "idempotency_key_in_use");
    if (!retryable) return res;
    await sleep(10 + Math.random() * 40);
  }
  throw new Error(`no final answer for ${path} after ${maxTries} tries`);
}
