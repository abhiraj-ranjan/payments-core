import type { AppContext } from "../context";
import type { Client, Queryable } from "../db";
import { ApiError, invalid, notFound } from "../errors";
import { recordEvent } from "../events/events";
import type { ApiResponse } from "../idempotency/idempotency";
import { moveTo, respond } from "../idempotency/idempotency";
import { newId } from "../ids";
import { ensurePaymentAccounts, merchantAccountId, postTransaction, systemAccountId } from "../ledger/ledger";
import { calculateFee, parseAmount, parseCurrency } from "../money";
import { TEST_PAYMENT_METHODS } from "../processor/fakeProcessor";
import { getMerchant } from "./merchants";

/**
 * PaymentIntent: one attempt by a merchant to collect an amount from a customer.
 *
 * State machine (only these transitions are allowed):
 *
 *   requires_confirmation --confirm--> processing --charge ok-----> succeeded
 *                                          |
 *                                          +--card declined--> requires_payment_method
 *   requires_payment_method --confirm again (new card)--> processing ...
 *
 * Moving to `processing` happens under a row lock, so two concurrent confirms
 * of the same intent can never both reach the card processor.
 */

export type PaymentIntentStatus = "requires_confirmation" | "processing" | "requires_payment_method" | "succeeded";

export interface PaymentIntentRow {
  id: string;
  merchant_id: string;
  amount: number;
  currency: string;
  description: string | null;
  status: PaymentIntentStatus;
  payment_method: string | null;
  confirm_attempts: number;
  processor_idempotency_key: string | null;
  processor_charge_id: string | null;
  application_fee: number | null;
  amount_refunded: number;
  last_payment_error: unknown;
  created_at: Date;
  updated_at: Date;
}

const CONFIRMABLE: PaymentIntentStatus[] = ["requires_confirmation", "requires_payment_method"];

export function serializePaymentIntent(pi: PaymentIntentRow) {
  return {
    id: pi.id,
    object: "payment_intent",
    amount: pi.amount,
    amount_refunded: pi.amount_refunded,
    application_fee_amount: pi.application_fee,
    currency: pi.currency,
    description: pi.description,
    latest_charge: pi.processor_charge_id,
    last_payment_error: pi.last_payment_error ?? null,
    merchant: pi.merchant_id,
    payment_method: pi.payment_method,
    status: pi.status,
    created: Math.floor(new Date(pi.created_at).getTime() / 1000),
  };
}

export async function getPaymentIntent(db: Queryable, id: string, opts: { forUpdate?: boolean } = {}) {
  const { rows } = await db.query<PaymentIntentRow>(
    `SELECT * FROM payment_intents WHERE id = $1 ${opts.forUpdate ? "FOR UPDATE" : ""}`,
    [id],
  );
  if (!rows[0]) throw notFound("payment_intent", id);
  return rows[0];
}

// -----------------------------------------------------------------------------
// POST /v1/payment_intents
// -----------------------------------------------------------------------------

export function createPaymentIntent(ctx: AppContext, idempotencyKey: string, params: Record<string, unknown>) {
  return ctx.idempotency.run(
    { key: idempotencyKey, method: "POST", path: "/v1/payment_intents", params },
    {
      // A single atomic phase: nothing external happens.
      started: (_key, phase) =>
        phase.atomic(async (client) => {
          const currency = parseCurrency(params.currency);
          const amount = parseAmount(params.amount, currency);
          if (typeof params.merchant !== "string") throw invalid("parameter_missing", "merchant is required", "merchant");
          if (params.description !== undefined && typeof params.description !== "string") {
            throw invalid("parameter_invalid", "description must be a string", "description");
          }
          const merchant = await getMerchant(client, params.merchant);
          await ensurePaymentAccounts(client, merchant.id, currency);

          const { rows } = await client.query<PaymentIntentRow>(
            `INSERT INTO payment_intents (id, merchant_id, amount, currency, description, status)
             VALUES ($1, $2, $3, $4, $5, 'requires_confirmation') RETURNING *`,
            [newId("pi"), merchant.id, amount, currency, params.description ?? null],
          );
          const pi = serializePaymentIntent(rows[0]!);
          await recordEvent(client, "payment_intent.created", pi);
          return respond(200, pi);
        }),
    },
  );
}

// -----------------------------------------------------------------------------
// POST /v1/payment_intents/:id/confirm
// -----------------------------------------------------------------------------

export function confirmPaymentIntent(
  ctx: AppContext,
  idempotencyKey: string,
  intentId: string,
  params: Record<string, unknown>,
): Promise<ApiResponse> {
  return ctx.idempotency.run(
    { key: idempotencyKey, method: "POST", path: `/v1/payment_intents/${intentId}/confirm`, params },
    {
      // Phase 1 (atomic): validate and move the intent to `processing`.
      started: (_key, phase) =>
        phase.atomic(async (client) => {
          const pi = await getPaymentIntent(client, intentId, { forUpdate: true });
          const paymentMethod = params.payment_method;
          if (typeof paymentMethod !== "string" || !(paymentMethod in TEST_PAYMENT_METHODS)) {
            throw new ApiError(
              400,
              "invalid_request_error",
              "resource_missing",
              `No such payment_method. Test methods: ${Object.keys(TEST_PAYMENT_METHODS).join(", ")}`,
              "payment_method",
            );
          }
          if (!CONFIRMABLE.includes(pi.status)) {
            throw new ApiError(
              400,
              "invalid_request_error",
              "payment_intent_unexpected_state",
              `This PaymentIntent's status is ${pi.status}; it can only be confirmed when ${CONFIRMABLE.join(" or ")}.`,
            );
          }
          const attempt = pi.confirm_attempts + 1;
          await client.query(
            `UPDATE payment_intents
                SET status = 'processing', payment_method = $2, confirm_attempts = $3,
                    processor_idempotency_key = $4, last_payment_error = NULL, updated_at = now()
              WHERE id = $1`,
            // The processor key comes from the intent and attempt number, not
            // from the client's key: two different client requests can never
            // produce two charges for the same attempt.
            [pi.id, paymentMethod, attempt, `${pi.id}_attempt_${attempt}`],
          );
          return moveTo("charge_requested", { payment_intent_id: pi.id });
        }),

      // Phase 2 (external): charge the card. Phase 3 (atomic): save the result.
      charge_requested: async (key, phase) => {
        const pi = await getPaymentIntent(ctx.pool, key.payment_intent_id!);

        // Safe to repeat after a crash: same processor key -> same charge.
        const charge = await ctx.processor.charge({
          idempotencyKey: pi.processor_idempotency_key!,
          amount: pi.amount,
          currency: pi.currency,
          paymentMethod: pi.payment_method!,
        });

        // Test hook: the process "dies" here, after the card was charged but
        // before we saved anything. A retry must not charge again.
        ctx.faults.crashPoint("confirm.crash_after_processor");

        return phase.atomic(async (client) => {
          const current = await getPaymentIntent(client, pi.id, { forUpdate: true });
          if (current.status !== "processing") {
            throw new Error(`invariant violated: ${pi.id} is ${current.status}, expected processing`);
          }
          return charge.status === "succeeded"
            ? recordSuccess(client, current, charge.id)
            : recordDecline(client, current, charge.id, charge.declineCode ?? "generic_decline");
        });
      },
    },
  );
}

async function recordSuccess(client: Client, pi: PaymentIntentRow, chargeId: string) {
  const fee = calculateFee(pi.amount, pi.currency);
  const entries = [
    { accountId: systemAccountId.processorReceivable(pi.currency), direction: "debit" as const, amount: pi.amount },
    { accountId: merchantAccountId(pi.merchant_id, pi.currency), direction: "credit" as const, amount: pi.amount - fee },
    { accountId: systemAccountId.feeRevenue(pi.currency), direction: "credit" as const, amount: fee },
  ].filter((e) => e.amount > 0);

  await postTransaction(client, {
    description: `Capture of ${pi.id}`,
    reference: `capture:${pi.id}`,
    currency: pi.currency,
    entries,
  });
  const { rows } = await client.query<PaymentIntentRow>(
    `UPDATE payment_intents
        SET status = 'succeeded', processor_charge_id = $2, application_fee = $3, updated_at = now()
      WHERE id = $1 RETURNING *`,
    [pi.id, chargeId, fee],
  );
  const body = serializePaymentIntent(rows[0]!);
  await recordEvent(client, "payment_intent.succeeded", body);
  return respond(200, body);
}

async function recordDecline(client: Client, pi: PaymentIntentRow, chargeId: string, declineCode: string) {
  const error = {
    type: "card_error",
    code: "card_declined",
    decline_code: declineCode,
    message: "Your card was declined.",
    charge: chargeId,
  };
  const { rows } = await client.query<PaymentIntentRow>(
    `UPDATE payment_intents
        SET status = 'requires_payment_method', processor_charge_id = $2,
            last_payment_error = $3, updated_at = now()
      WHERE id = $1 RETURNING *`,
    [pi.id, chargeId, JSON.stringify(error)],
  );
  const body = serializePaymentIntent(rows[0]!);
  await recordEvent(client, "payment_intent.payment_failed", body);
  // 402 like Stripe. Saved on the idempotency key, so retrying this exact
  // request returns the same decline; a new card needs a new key.
  return respond(402, { error: { ...error, payment_intent: body } });
}
