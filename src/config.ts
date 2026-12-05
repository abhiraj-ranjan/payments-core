export interface Config {
  databaseUrl: string;
  port: number;
  /** A crashed request's lock on its idempotency key is taken over after this long. */
  idempotencyLockTimeoutMs: number;
  webhook: {
    maxAttempts: number;
    /** Backoff for attempt n is a random delay in [0, min(maxDelay, baseDelay * 2^n)]. */
    baseDelayMs: number;
    maxDelayMs: number;
    requestTimeoutMs: number;
    /** How long a worker owns a delivery it claimed before another worker may retry it. */
    claimTtlMs: number;
  };
}

export function loadConfig(overrides: Partial<Config> = {}): Config {
  const env = process.env;
  return {
    databaseUrl: env.DATABASE_URL ?? "postgres://postgres@127.0.0.1:5432/payments",
    port: Number(env.PORT ?? 3000),
    idempotencyLockTimeoutMs: Number(env.IDEMPOTENCY_LOCK_TIMEOUT_MS ?? 60_000),
    webhook: {
      maxAttempts: 8,
      baseDelayMs: 1_000,
      maxDelayMs: 60 * 60 * 1_000,
      requestTimeoutMs: 10_000,
      claimTtlMs: 30_000,
    },
    ...overrides,
  };
}
