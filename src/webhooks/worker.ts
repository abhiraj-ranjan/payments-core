import type { Config } from "../config";
import type { Pool } from "../db";
import { serializeEvent, type EventRow } from "../events/events";
import { SIGNATURE_HEADER, signatureHeader } from "./signature";

/**
 * Background worker that delivers webhooks from the outbox.
 *
 * Delivery guarantee: AT-LEAST-ONCE. If we deliver successfully and then
 * crash before recording it, the webhook is sent again. Exactly-once delivery
 * over a network is impossible, so receivers must de-duplicate by event id.
 *
 * Lifecycle of a delivery row:
 *   pending --claim--> in_flight --2xx--> succeeded
 *                          |--error--> pending (retry later, with backoff)
 *                          '--error, out of attempts--> failed (dead letter)
 *   in_flight whose claim expired (the worker died) --> claimed again
 *
 * Several workers can run at once: FOR UPDATE SKIP LOCKED lets each one claim
 * different rows without blocking the others.
 */

export type FetchLike = (url: string, init: RequestInit) => Promise<{ status: number }>;

/**
 * Exponential backoff with "full jitter": wait a random time between 0 and
 * min(maxDelay, base * 2^(attempt-1)). The randomness spreads retries out, so
 * thousands of failed deliveries don't all hit a recovering server at once.
 * See https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/
 */
export function backoffDelayMs(attempt: number, cfg: Config["webhook"], random = Math.random): number {
  const cap = Math.min(cfg.maxDelayMs, cfg.baseDelayMs * 2 ** Math.max(0, attempt - 1));
  return Math.floor(random() * cap);
}

interface Claimed {
  id: number;
  attempts: number;
  url: string;
  secret: string;
  event: EventRow;
}

export class WebhookWorker {
  private timer: NodeJS.Timeout | undefined;
  private running: Promise<unknown> | undefined;

  constructor(
    private readonly pool: Pool,
    private readonly cfg: Config["webhook"],
    private readonly fetchImpl: FetchLike = (url, init) => fetch(url, init),
  ) {}

  /** Claim and send up to `limit` due deliveries. Returns how many were attempted. */
  async runOnce(limit = 25): Promise<number> {
    const claimed = await this.claim(limit);
    await Promise.all(claimed.map((d) => this.deliver(d)));
    return claimed.length;
  }

  private async claim(limit: number): Promise<Claimed[]> {
    // One statement: pick due rows nobody else holds, mark them in_flight,
    // and count the attempt. The claim expires if this worker dies.
    const { rows } = await this.pool.query(
      `UPDATE webhook_deliveries d
          SET status = 'in_flight', attempts = d.attempts + 1, updated_at = now(),
              claimed_until = now() + make_interval(secs => $2::float8 / 1000)
        WHERE d.id IN (
          SELECT id FROM webhook_deliveries
           WHERE (status = 'pending' AND next_attempt_at <= now())
              OR (status = 'in_flight' AND claimed_until < now())
           ORDER BY next_attempt_at
           LIMIT $1
           FOR UPDATE SKIP LOCKED)
       RETURNING d.id, d.attempts, d.event_id, d.endpoint_id`,
      [limit, this.cfg.claimTtlMs],
    );
    if (rows.length === 0) return [];
    const details = await this.pool.query(
      `SELECT d.id, w.url, w.secret, e.id AS event_id, e.type, e.data, e.created_at
         FROM webhook_deliveries d
         JOIN webhook_endpoints w ON w.id = d.endpoint_id
         JOIN events e ON e.id = d.event_id
        WHERE d.id = ANY($1)`,
      [rows.map((r) => r.id)],
    );
    const attemptsById = new Map(rows.map((r) => [r.id as number, r.attempts as number]));
    return details.rows.map((r) => ({
      id: r.id,
      attempts: attemptsById.get(r.id)!,
      url: r.url,
      secret: r.secret,
      event: { id: r.event_id, type: r.type, data: r.data, created_at: r.created_at },
    }));
  }

  private async deliver(d: Claimed): Promise<void> {
    const payload = JSON.stringify(serializeEvent(d.event));
    let status: number | null = null;
    let error: string | null = null;
    try {
      const res = await this.fetchImpl(d.url, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "user-agent": "payments-core-webhooks/1.0",
          [SIGNATURE_HEADER]: signatureHeader(payload, d.secret),
        },
        body: payload,
        signal: AbortSignal.timeout(this.cfg.requestTimeoutMs),
      });
      status = res.status;
      if (res.status < 200 || res.status >= 300) error = `HTTP ${res.status}`;
    } catch (err) {
      error = (err as Error).message;
    }

    // Only update the row if it is still our claim (same attempt number);
    // if our claim expired and another worker took it, leave it alone.
    if (!error) {
      await this.pool.query(
        `UPDATE webhook_deliveries
            SET status = 'succeeded', last_status = $3, last_error = NULL, claimed_until = NULL, updated_at = now()
          WHERE id = $1 AND attempts = $2 AND status = 'in_flight'`,
        [d.id, d.attempts, status],
      );
    } else if (d.attempts >= this.cfg.maxAttempts) {
      await this.pool.query(
        `UPDATE webhook_deliveries
            SET status = 'failed', last_status = $3, last_error = $4, claimed_until = NULL, updated_at = now()
          WHERE id = $1 AND attempts = $2 AND status = 'in_flight'`,
        [d.id, d.attempts, status, error],
      );
    } else {
      await this.pool.query(
        `UPDATE webhook_deliveries
            SET status = 'pending', last_status = $3, last_error = $4, claimed_until = NULL, updated_at = now(),
                next_attempt_at = now() + make_interval(secs => $5::float8 / 1000)
          WHERE id = $1 AND attempts = $2 AND status = 'in_flight'`,
        [d.id, d.attempts, status, error, backoffDelayMs(d.attempts, this.cfg)],
      );
    }
  }

  /** Poll for due deliveries until stop() is called. */
  start(pollMs = 500): void {
    const tick = async () => {
      this.running = this.runOnce().catch((err) => console.error("webhook worker error:", err));
      await this.running;
      if (this.timer !== undefined) this.timer = setTimeout(tick, pollMs);
    };
    this.timer = setTimeout(tick, 0);
  }

  async stop(): Promise<void> {
    if (this.timer) clearTimeout(this.timer);
    this.timer = undefined;
    await this.running;
  }
}
