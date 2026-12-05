import { createHash, randomUUID } from "node:crypto";
import { withTransaction, type Client, type Pool } from "../db";
import { ApiError } from "../errors";
import { SimulatedCrash } from "../faults";

/**
 * Idempotency keys with atomic phases and recovery points.
 *
 * Ported from the design in Brandur Leach's "Implementing Stripe-like
 * Idempotency Keys in Postgres" (https://brandur.org/idempotency-keys) and
 * his Ruby reference implementation, rocket-rides-atomic.
 *
 * A request that has to talk to the outside world is split into phases:
 *
 *   started --(atomic phase)--> phase_2 --(external call + atomic phase)--> finished
 *
 * - An ATOMIC phase runs inside one database transaction, and moves the key's
 *   recovery_point forward IN THE SAME TRANSACTION. Either its writes and the
 *   new recovery point both commit, or neither does.
 * - An EXTERNAL call (the card processor) happens between atomic phases. It
 *   cannot be rolled back, so it must itself be idempotent; a retry after a
 *   crash repeats it safely.
 *
 * If the process dies anywhere, a retry with the same key reloads the key,
 * sees the last committed recovery point, and continues from there.
 */

export interface IdempotencyKeyRow {
  id: number;
  key: string;
  request_method: string;
  request_path: string;
  request_hash: string;
  locked_at: Date | null;
  lock_token: string | null;
  recovery_point: string;
  payment_intent_id: string | null;
  refund_id: string | null;
  response_code: number | null;
  response_body: unknown;
}

export interface ApiResponse {
  code: number;
  body: unknown;
}

/** What an atomic phase decides: move to another recovery point, or finish with a response. */
export type PhaseOutcome =
  | { kind: "recovery_point"; point: string; set?: { payment_intent_id?: string; refund_id?: string } }
  | { kind: "response"; code: number; body: unknown };

export const moveTo = (point: string, set?: { payment_intent_id?: string; refund_id?: string }): PhaseOutcome => ({
  kind: "recovery_point",
  point,
  set,
});
export const respond = (code: number, body: unknown): PhaseOutcome => ({ kind: "response", code, body });

/**
 * A phase receives the current key row and returns the updated row. Inside,
 * it normally does some work and then calls ctx.atomic(...).
 */
export type Phase = (key: IdempotencyKeyRow, ctx: PhaseContext) => Promise<IdempotencyKeyRow>;

export interface PhaseContext {
  /** Run `fn` in a transaction and persist its outcome on the key atomically. */
  atomic(fn: (client: Client) => Promise<PhaseOutcome>): Promise<IdempotencyKeyRow>;
}

export interface IdempotentRequest {
  key: string;
  method: string;
  path: string;
  params: unknown;
}

/** Thrown when another request took over our lock (fencing). Our writes are rolled back. */
export class LostLockError extends Error {}

export const FINISHED = "finished";

export class IdempotencyService {
  constructor(
    private readonly pool: Pool,
    private readonly lockTimeoutMs: number,
  ) {}

  /**
   * Execute a request idempotently. `phases` maps each recovery point to the
   * phase that runs from it; every request starts at "started".
   */
  async run(req: IdempotentRequest, phases: Record<string, Phase>): Promise<ApiResponse> {
    validateKey(req.key);
    const lockToken = randomUUID();
    let key = await this.acquire(req, lockToken);

    const ctx: PhaseContext = { atomic: (fn) => this.atomicPhase(key, lockToken, fn) };

    try {
      while (key.recovery_point !== FINISHED) {
        const phase = phases[key.recovery_point];
        if (!phase) throw new Error(`no phase for recovery point "${key.recovery_point}"`);
        key = await phase(key, ctx);
      }
      return { code: key.response_code!, body: key.response_body };
    } catch (err) {
      if (err instanceof SimulatedCrash) {
        // A real crash runs no cleanup code, so neither do we: the lock stays
        // held until it times out. This is what the crash tests exercise.
        throw err;
      }
      // Any other unexpected error: release the lock so the client can retry
      // straight away. The recovery point is unchanged, so the retry resumes
      // from the last completed phase.
      await this.pool
        .query(`UPDATE idempotency_keys SET locked_at = NULL, lock_token = NULL WHERE id = $1 AND lock_token = $2`, [
          key.id,
          lockToken,
        ])
        .catch(() => {});
      throw err;
    }
  }

  /**
   * Insert the key, or load and lock the existing one. Decides between:
   * new request / replay saved response / reject (in use or reused).
   */
  private async acquire(req: IdempotentRequest, lockToken: string): Promise<IdempotencyKeyRow> {
    const hash = requestHash(req);
    return withTransaction(this.pool, async (client) => {
      // If two identical requests race here, the unique index makes the
      // second INSERT wait for the first to commit, then do nothing.
      const inserted = await client.query<IdempotencyKeyRow>(
        `INSERT INTO idempotency_keys (key, request_method, request_path, request_hash, locked_at, lock_token)
         VALUES ($1, $2, $3, $4, now(), $5)
         ON CONFLICT (key) DO NOTHING
         RETURNING *`,
        [req.key, req.method, req.path, hash, lockToken],
      );
      if (inserted.rows[0]) return inserted.rows[0];

      const { rows } = await client.query<IdempotencyKeyRow & { lock_active: boolean }>(
        `SELECT *, (locked_at IS NOT NULL AND locked_at > now() - make_interval(secs => $2::float8 / 1000)) AS lock_active
           FROM idempotency_keys WHERE key = $1 FOR UPDATE`,
        [req.key, this.lockTimeoutMs],
      );
      const existing = rows[0]!;

      if (existing.request_hash !== hash) {
        throw new ApiError(
          400,
          "idempotency_error",
          "idempotency_key_reused",
          "This idempotency key was already used with a different request. Use a new key for a new request.",
        );
      }
      if (existing.recovery_point === FINISHED) return existing; // replay the saved response
      if (existing.lock_active) {
        throw new ApiError(
          409,
          "idempotency_error",
          "idempotency_key_in_use",
          "A request with this idempotency key is already in progress. Retry later.",
        );
      }
      // The key is unfinished and unlocked (an earlier attempt failed or its
      // lock expired after a crash): take it over and resume.
      const taken = await client.query<IdempotencyKeyRow>(
        `UPDATE idempotency_keys SET locked_at = now(), lock_token = $2, last_run_at = now()
          WHERE id = $1 RETURNING *`,
        [existing.id, lockToken],
      );
      return taken.rows[0]!;
    });
  }

  private async atomicPhase(
    key: IdempotencyKeyRow,
    lockToken: string,
    fn: (client: Client) => Promise<PhaseOutcome>,
  ): Promise<IdempotencyKeyRow> {
    try {
      return await withTransaction(this.pool, async (client) => {
        // Fencing check: lock the key row and make sure the lock is still ours.
        const { rows } = await client.query<{ lock_token: string | null }>(
          `SELECT lock_token FROM idempotency_keys WHERE id = $1 FOR UPDATE`,
          [key.id],
        );
        if (rows[0]?.lock_token !== lockToken) {
          throw new LostLockError(`lost the lock on idempotency key ${key.key}`);
        }
        const outcome = await fn(client);
        return this.saveOutcome(client, key.id, lockToken, outcome);
      });
    } catch (err) {
      // A 4xx raised inside the phase is the request's final answer: the
      // phase's writes are rolled back, and the error is saved on the key so
      // retries get the same error. 5xx errors are NOT saved, so a retry can
      // still succeed.
      if (err instanceof ApiError && err.status < 500) {
        return withTransaction(this.pool, (client) =>
          this.saveOutcome(client, key.id, lockToken, respond(err.status, err.toBody())),
        );
      }
      throw err;
    }
  }

  /** Persist the phase outcome, but only if we still hold the lock (fencing). */
  private async saveOutcome(
    client: Client,
    keyId: number,
    lockToken: string,
    outcome: PhaseOutcome,
  ): Promise<IdempotencyKeyRow> {
    const { rows } =
      outcome.kind === "response"
        ? await client.query<IdempotencyKeyRow>(
            `UPDATE idempotency_keys
                SET recovery_point = $3, response_code = $4, response_body = $5,
                    locked_at = NULL, lock_token = NULL
              WHERE id = $1 AND lock_token = $2 RETURNING *`,
            [keyId, lockToken, FINISHED, outcome.code, JSON.stringify(outcome.body)],
          )
        : await client.query<IdempotencyKeyRow>(
            `UPDATE idempotency_keys
                SET recovery_point = $3,
                    payment_intent_id = COALESCE($4, payment_intent_id),
                    refund_id = COALESCE($5, refund_id)
              WHERE id = $1 AND lock_token = $2 RETURNING *`,
            [keyId, lockToken, outcome.point, outcome.set?.payment_intent_id ?? null, outcome.set?.refund_id ?? null],
          );
    if (!rows[0]) throw new LostLockError(`lost the lock on idempotency key ${keyId}`);
    return rows[0];
  }
}

function validateKey(key: string): void {
  if (!key || key.length > 255) {
    throw new ApiError(400, "idempotency_error", "idempotency_key_invalid", "Idempotency-Key must be 1-255 characters");
  }
}

/** Hash of the request, so a key reused for a different request is detected. */
export function requestHash(req: Omit<IdempotentRequest, "key">): string {
  return createHash("sha256")
    .update(`${req.method}\n${req.path}\n${canonicalJson(req.params)}`)
    .digest("hex");
}

/** JSON with object keys sorted, so {a,b} and {b,a} hash the same. */
export function canonicalJson(value: unknown): string {
  if (value === undefined) return "null";
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, v]) => v !== undefined)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${canonicalJson(v)}`).join(",")}}`;
}
