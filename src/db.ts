import pg from "pg";

// BIGINT (int8) arrives from Postgres as a string by default. Every amount in
// this system is capped well below 2^53, so converting to a JS number is safe.
pg.types.setTypeParser(20, (v) => Number(v));

export type Pool = pg.Pool;
export type Client = pg.PoolClient;
/** Anything that can run a query: the pool itself or a client inside a transaction. */
export type Queryable = Pick<pg.Pool, "query">;

export function createPool(connectionString: string, max = 20): Pool {
  const pool = new pg.Pool({ connectionString, max });
  // An idle connection can be cut by the server (restart, failover, network).
  // Without a listener, Node treats that as an uncaught error and crashes.
  // The pool replaces the dead connection automatically, so logging is enough.
  pool.on("error", (err) => console.error("postgres idle client error:", err.message));
  return pool;
}

const RETRYABLE = new Set(["40001", "40P01"]); // serialization_failure, deadlock_detected

/**
 * Run `fn` inside BEGIN/COMMIT. Rolls back on any error. Retries a few times
 * if Postgres aborts the transaction because of a deadlock or serialization
 * failure, which are safe to retry because nothing was committed.
 */
export async function withTransaction<T>(pool: Pool, fn: (client: Client) => Promise<T>): Promise<T> {
  for (let attempt = 1; ; attempt++) {
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      const result = await fn(client);
      await client.query("COMMIT");
      return result;
    } catch (err) {
      await client.query("ROLLBACK").catch(() => {});
      const code = (err as { code?: string }).code;
      if (code && RETRYABLE.has(code) && attempt < 5) continue;
      throw err;
    } finally {
      client.release();
    }
  }
}
