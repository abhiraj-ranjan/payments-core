/**
 * Load test: create + confirm N payments over real HTTP, C at a time.
 * Reports throughput and latency percentiles for the confirm call.
 *
 *   npm run bench                       # defaults: 2000 payments, 50 concurrent
 *   BENCH_PAYMENTS=5000 BENCH_CONCURRENCY=100 npm run bench
 *
 * Uses the database from DATABASE_URL with "_bench" appended, recreated each run.
 */
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import pg from "pg";
import { buildServer } from "../src/api/server";
import { createContext } from "../src/app";
import { loadConfig } from "../src/config";
import { verifyLedger } from "../src/ledger/ledger";

const N = Number(process.env.BENCH_PAYMENTS ?? 2000);
const C = Number(process.env.BENCH_CONCURRENCY ?? 50);
const LATENCY = Number(process.env.BENCH_PROCESSOR_LATENCY_MS ?? 0);

const base = loadConfig();
const dbUrl = new URL(base.databaseUrl);
const dbName = `${dbUrl.pathname.slice(1)}_bench`;
const adminUrl = new URL(base.databaseUrl);
adminUrl.pathname = "/postgres";

const admin = new pg.Client({ connectionString: adminUrl.toString() });
await admin.connect();
await admin.query(`DROP DATABASE IF EXISTS "${dbName}" WITH (FORCE)`);
await admin.query(`CREATE DATABASE "${dbName}"`);
await admin.end();
dbUrl.pathname = `/${dbName}`;
const setup = new pg.Client({ connectionString: dbUrl.toString() });
await setup.connect();
await setup.query(readFileSync(new URL("../db/schema.sql", import.meta.url), "utf8"));
await setup.end();

const config = loadConfig({ databaseUrl: dbUrl.toString() });
const ctx = createContext(config, { poolSize: 40, processorLatencyMs: LATENCY });
const server = buildServer(ctx);
await server.listen({ port: 0, host: "127.0.0.1" });
const address = server.server.address() as { port: number };
const url = `http://127.0.0.1:${address.port}`;

async function post(path: string, body: unknown, key?: string) {
  const res = await fetch(url + path, {
    method: "POST",
    headers: { "content-type": "application/json", ...(key ? { "idempotency-key": key } : {}) },
    body: JSON.stringify(body),
  });
  return { status: res.status, body: (await res.json()) as any };
}

// A few merchants, so not every payment hits the same merchant account.
const merchants: string[] = [];
for (let i = 0; i < 10; i++) merchants.push((await post("/v1/merchants", { name: `Bench ${i}` })).body.id);

const confirmLatencies: number[] = [];
let failures = 0;
let next = 0;
const started = performance.now();
await Promise.all(
  Array.from({ length: C }, async () => {
    while (next < N) {
      const i = next++;
      const pi = await post(
        "/v1/payment_intents",
        { amount: 1000 + (i % 5000), currency: "usd", merchant: merchants[i % merchants.length] },
        randomUUID(),
      );
      const t0 = performance.now();
      const res = await post(`/v1/payment_intents/${pi.body.id}/confirm`, { payment_method: "pm_card_visa" }, randomUUID());
      confirmLatencies.push(performance.now() - t0);
      if (res.status !== 200) failures++;
    }
  }),
);
const seconds = (performance.now() - started) / 1000;

confirmLatencies.sort((a, b) => a - b);
const pct = (p: number) => confirmLatencies[Math.min(confirmLatencies.length - 1, Math.floor((p / 100) * confirmLatencies.length))]!;
const audit = await verifyLedger(ctx.pool);

console.log(`
payments:            ${N} (concurrency ${C}, simulated processor latency 0-${LATENCY} ms)
failures:            ${failures}
total time:          ${seconds.toFixed(1)} s
throughput:          ${(N / seconds).toFixed(0)} payments/s (each = create + confirm)
confirm latency:     p50 ${pct(50).toFixed(1)} ms | p95 ${pct(95).toFixed(1)} ms | p99 ${pct(99).toFixed(1)} ms
ledger audit:        ${audit.ok ? "OK" : "FAILED " + audit.problems.slice(0, 3).join("; ")} (${audit.stats.entries} entries)
`);

await server.close();
await ctx.pool.end();
