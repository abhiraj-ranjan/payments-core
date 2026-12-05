import type { AppContext } from "../context";
import type { Queryable } from "../db";
import { ApiError, invalid, notFound } from "../errors";
import { recordEvent } from "../events/events";
import type { ApiResponse } from "../idempotency/idempotency";
import { moveTo, respond } from "../idempotency/idempotency";
import { newId } from "../ids";
import { merchantAccountId, postTransaction, systemAccountId } from "../ledger/ledger";
import { feeShareForRefund, parseAmount } from "../money";
import { getPaymentIntent, serializePaymentIntent } from "./paymentIntents";

/**
 * Refunds use the same phase pattern as confirm, with one important twist:
 *
 *   RESERVE THE MONEY IN THE LEDGER FIRST, THEN CALL THE PROCESSOR.
 *
 * If we called the processor first and only then found the merchant could not
 * cover the refund, the money would already be gone. Debiting the ledger first
 * means the processor is only ever asked to refund money we have set aside.
 *
 * Ledger posting for a refund of R with fee share F:
 *   debit  mer_<merchant>_<ccy>            R - F
 *   debit  sys_fee_revenue_<ccy>           F
 *   credit sys_processor_receivable_<ccy>  R
 */

export interface RefundRow {
  id: string;
  payment_intent_id: string;
  amount: number;
  currency: string;
  status: "pending" | "succeeded";
  fee_refunded: number;
  processor_refund_id: string | null;
  created_at: Date;
}

export function serializeRefund(r: RefundRow) {
  return {
    id: r.id,
    object: "refund",
    amount: r.amount,
    currency: r.currency,
    payment_intent: r.payment_intent_id,
    fee_refunded: r.fee_refunded,
    status: r.status,
    created: Math.floor(new Date(r.created_at).getTime() / 1000),
  };
}

export async function getRefund(db: Queryable, id: string): Promise<RefundRow> {
  const { rows } = await db.query<RefundRow>(`SELECT * FROM refunds WHERE id = $1`, [id]);
  if (!rows[0]) throw notFound("refund", id);
  return rows[0];
}

export function createRefund(
  ctx: AppContext,
  idempotencyKey: string,
  params: Record<string, unknown>,
): Promise<ApiResponse> {
  return ctx.idempotency.run(
    { key: idempotencyKey, method: "POST", path: "/v1/refunds", params },
    {
      // Phase 1 (atomic): validate, create the refund, reserve the money.
      started: async (_key, phase) => {
        const key = await phase.atomic(async (client) => {
          if (typeof params.payment_intent !== "string") {
            throw invalid("parameter_missing", "payment_intent is required", "payment_intent");
          }
          // Locking the intent serialises concurrent refunds of the same
          // payment, so together they can never exceed the amount.
          const pi = await getPaymentIntent(client, params.payment_intent, { forUpdate: true });
          if (pi.status !== "succeeded") {
            throw new ApiError(
              400,
              "invalid_request_error",
              "payment_intent_unexpected_state",
              `Only succeeded payments can be refunded; this one is ${pi.status}.`,
            );
          }

          // Count pending refunds too: their money is already reserved.
          const { rows: totals } = await client.query<{ refunded: number; fee_refunded: number }>(
            `SELECT COALESCE(sum(amount), 0)::bigint AS refunded, COALESCE(sum(fee_refunded), 0)::bigint AS fee_refunded
               FROM refunds WHERE payment_intent_id = $1`,
            [pi.id],
          );
          const already = totals[0]!;
          const remaining = pi.amount - already.refunded;
          if (remaining === 0) {
            throw new ApiError(400, "invalid_request_error", "charge_already_refunded", "This payment is already fully refunded.");
          }
          const amount =
            params.amount === undefined
              ? remaining
              : parseAmount(params.amount, pi.currency, { enforceMinimum: false });
          if (amount > remaining) {
            throw invalid(
              "amount_too_large",
              `Refund amount ${amount} is greater than the unrefunded amount ${remaining}`,
              "amount",
            );
          }

          const feeShare = feeShareForRefund({
            paymentAmount: pi.amount,
            fee: pi.application_fee ?? 0,
            refundAmount: amount,
            alreadyRefunded: already.refunded,
            feeAlreadyRefunded: already.fee_refunded,
          });

          const { rows } = await client.query<RefundRow>(
            `INSERT INTO refunds (id, payment_intent_id, amount, currency, status, fee_refunded)
             VALUES ($1, $2, $3, $4, 'pending', $5) RETURNING *`,
            [newId("re"), pi.id, amount, pi.currency, feeShare],
          );
          const refund = rows[0]!;

          await postTransaction(client, {
            description: `Refund ${refund.id} of ${pi.id}`,
            reference: `refund:${refund.id}`,
            currency: pi.currency,
            entries: [
              { accountId: merchantAccountId(pi.merchant_id, pi.currency), direction: "debit" as const, amount: amount - feeShare },
              { accountId: systemAccountId.feeRevenue(pi.currency), direction: "debit" as const, amount: feeShare },
              { accountId: systemAccountId.processorReceivable(pi.currency), direction: "credit" as const, amount },
            ].filter((e) => e.amount > 0),
          });
          await recordEvent(client, "refund.created", serializeRefund(refund));
          return moveTo("refund_reserved", { refund_id: refund.id });
        });

        // Test hook: die after the money is reserved but before the processor call.
        ctx.faults.crashPoint("refund.crash_after_ledger");
        return key;
      },

      // Phase 2 (external): ask the processor to refund. Phase 3 (atomic): mark it done.
      refund_reserved: async (key, phase) => {
        const refund = await getRefund(ctx.pool, key.refund_id!);
        const pi = await getPaymentIntent(ctx.pool, refund.payment_intent_id);

        // The refund's own id is the processor idempotency key: repeat-safe.
        const processorRefund = await ctx.processor.refund({
          idempotencyKey: refund.id,
          chargeId: pi.processor_charge_id!,
          amount: refund.amount,
        });

        ctx.faults.crashPoint("refund.crash_after_processor");

        return phase.atomic(async (client) => {
          const { rows } = await client.query<RefundRow>(
            `UPDATE refunds SET status = 'succeeded', processor_refund_id = $2, updated_at = now()
              WHERE id = $1 AND status = 'pending' RETURNING *`,
            [refund.id, processorRefund.id],
          );
          if (!rows[0]) throw new Error(`invariant violated: refund ${refund.id} is not pending`);
          const { rows: piRows } = await client.query(
            `UPDATE payment_intents SET amount_refunded = amount_refunded + $2, updated_at = now()
              WHERE id = $1 RETURNING *`,
            [pi.id, refund.amount],
          );
          const body = serializeRefund(rows[0]);
          await recordEvent(client, "charge.refunded", {
            refund: body,
            payment_intent: serializePaymentIntent(piRows[0]),
          });
          return respond(200, body);
        });
      },
    },
  );
}
