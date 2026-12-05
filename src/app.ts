import type { Config } from "./config";
import type { AppContext } from "./context";
import { createPool } from "./db";
import { Faults } from "./faults";
import { IdempotencyService } from "./idempotency/idempotency";
import { FakeProcessor } from "./processor/fakeProcessor";

/** Wire up all the parts. main.ts and the tests both use this. */
export function createContext(config: Config, opts: { poolSize?: number; processorLatencyMs?: number } = {}): AppContext {
  const pool = createPool(config.databaseUrl, opts.poolSize ?? 20);
  const faults = new Faults();
  return {
    config,
    pool,
    faults,
    processor: new FakeProcessor(pool, faults, opts.processorLatencyMs ?? 0),
    idempotency: new IdempotencyService(pool, config.idempotencyLockTimeoutMs),
  };
}
