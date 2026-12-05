import type { Config } from "./config";
import type { Pool } from "./db";
import type { Faults } from "./faults";
import type { IdempotencyService } from "./idempotency/idempotency";
import type { FakeProcessor } from "./processor/fakeProcessor";

/** Everything the services need, passed explicitly (no globals), so tests can swap parts. */
export interface AppContext {
  config: Config;
  pool: Pool;
  faults: Faults;
  processor: FakeProcessor;
  idempotency: IdempotencyService;
}
