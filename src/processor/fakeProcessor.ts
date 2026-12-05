import type { Pool } from "../db";
import { RetryableError } from "../errors";
import type { Faults } from "../faults";
import { newId } from "../ids";

/**
 * A stand-in for a real card processor's API.
 *
 * What matters is how it behaves, not how it is stored:
 *  - It lives OUTSIDE our database transactions (it uses its own autocommit
 *    queries), so a charge it makes is NOT rolled back if our code fails
 *    afterwards. That is exactly the problem real payment systems face.
 *  - It is idempotent: the same idempotency key always returns the same
 *    charge. That is what makes it safe for us to retry after a crash.
 *  - It can fail in the two ways that matter (see faults.ts):
 *      network_error  - request never arrived, nothing happened
 *      response_lost  - the charge happened, but we never heard back
 *
 * Test payment methods (same names as Stripe's test cards):
 *   pm_card_visa                -> succeeds
 *   pm_card_chargeDeclined      -> declined (generic_decline)
 *   pm_card_insufficientFunds   -> declined (insufficient_funds)
 */

export interface ProcessorCharge {
  id: string;
  status: "succeeded" | "declined";
  declineCode: string | null;
}

export const TEST_PAYMENT_METHODS: Record<string, string | null> = {
  pm_card_visa: null,
  pm_card_mastercard: null,
  pm_card_chargeDeclined: "generic_decline",
  pm_card_insufficientFunds: "insufficient_funds",
};

export class FakeProcessor {
  constructor(
    private readonly pool: Pool,
    private readonly faults: Faults,
    private readonly latencyMs = 0,
  ) {}

  private async network(): Promise<void> {
    if (this.latencyMs > 0) await new Promise((r) => setTimeout(r, Math.random() * this.latencyMs));
    if (this.faults.shouldFire("processor.network_error")) {
      throw new RetryableError("processor unreachable (simulated network error)");
    }
  }

  private afterSideEffect(): void {
    if (this.faults.shouldFire("processor.response_lost")) {
      throw new RetryableError("processor response lost after the operation completed (simulated timeout)");
    }
  }

  async charge(req: {
    idempotencyKey: string;
    amount: number;
    currency: string;
    paymentMethod: string;
  }): Promise<ProcessorCharge> {
    await this.network();
    const declineCode = TEST_PAYMENT_METHODS[req.paymentMethod] ?? null;
    const status = declineCode ? "declined" : "succeeded";

    // INSERT ... ON CONFLICT DO NOTHING, then read back: whichever request
    // arrives first wins and every repeat gets the same charge.
    await this.pool.query(
      `INSERT INTO processor.charges (id, idempotency_key, amount, currency, payment_method, status, decline_code)
       VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (idempotency_key) DO NOTHING`,
      [newId("ch"), req.idempotencyKey, req.amount, req.currency, req.paymentMethod, status, declineCode],
    );
    const { rows } = await this.pool.query(
      `SELECT id, status, decline_code, amount, currency FROM processor.charges WHERE idempotency_key = $1`,
      [req.idempotencyKey],
    );
    const row = rows[0];
    if (row.amount !== req.amount || row.currency !== req.currency) {
      throw new Error(`processor idempotency key ${req.idempotencyKey} reused with different parameters`);
    }
    this.afterSideEffect();
    return { id: row.id, status: row.status, declineCode: row.decline_code };
  }

  async refund(req: { idempotencyKey: string; chargeId: string; amount: number }): Promise<{ id: string }> {
    await this.network();
    await this.pool.query(
      `INSERT INTO processor.refunds (id, idempotency_key, charge_id, amount)
       VALUES ($1, $2, $3, $4) ON CONFLICT (idempotency_key) DO NOTHING`,
      [newId("pr"), req.idempotencyKey, req.chargeId, req.amount],
    );
    const { rows } = await this.pool.query(
      `SELECT id FROM processor.refunds WHERE idempotency_key = $1`,
      [req.idempotencyKey],
    );
    this.afterSideEffect();
    return { id: rows[0].id };
  }
}
