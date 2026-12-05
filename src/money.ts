import { invalid } from "./errors";

/**
 * Amounts are integers in the currency's minor unit (cents for USD, paise for
 * INR). Floats are never used for money: 0.1 + 0.2 !== 0.3.
 */
export interface CurrencyRules {
  minAmount: number;   // smallest chargeable amount
  fixedFee: number;    // per-transaction fixed fee
}

export const CURRENCIES: Record<string, CurrencyRules> = {
  usd: { minAmount: 50, fixedFee: 30 },
  eur: { minAmount: 50, fixedFee: 25 },
  gbp: { minAmount: 30, fixedFee: 20 },
  inr: { minAmount: 5000, fixedFee: 300 },
};

/** Largest amount accepted, like Stripe's 8-digit limit. Keeps all sums far below 2^53. */
export const MAX_AMOUNT = 99_999_999;

/** Percentage part of the fee, in basis points (290 bps = 2.9%). */
export const FEE_BPS = 290;

export function parseCurrency(value: unknown): string {
  if (typeof value !== "string" || !(value.toLowerCase() in CURRENCIES)) {
    throw invalid("currency_invalid", `currency must be one of: ${Object.keys(CURRENCIES).join(", ")}`, "currency");
  }
  return value.toLowerCase();
}

export function parseAmount(
  value: unknown,
  currency: string,
  opts: { param?: string; enforceMinimum?: boolean } = {},
): number {
  const param = opts.param ?? "amount";
  if (typeof value !== "number" || !Number.isInteger(value) || value <= 0) {
    throw invalid("amount_invalid", `${param} must be a positive integer in the currency's smallest unit`, param);
  }
  if (value > MAX_AMOUNT) {
    throw invalid("amount_too_large", `${param} must be at most ${MAX_AMOUNT}`, param);
  }
  const min = CURRENCIES[currency]!.minAmount;
  if ((opts.enforceMinimum ?? true) && value < min) {
    throw invalid("amount_too_small", `${param} must be at least ${min} ${currency}`, param);
  }
  return value;
}

/**
 * How much of the original fee goes back with a refund.
 *
 * Rounding each refund separately loses fractions (three refunds of a third
 * each would return 19 + 19 + 19 = 57 of a 59 fee). Instead we round the
 * CUMULATIVE amount: after refunding R of A in total, exactly
 * floor(fee * R / A) has been returned. Each refund's share is the
 * difference between two of those totals, so:
 *   - after a full refund (R = A) the shares add up to exactly `fee`;
 *   - each share is between 0 and the refund amount (because fee <= A).
 */
export function feeShareForRefund(p: {
  paymentAmount: number;
  fee: number;
  refundAmount: number;
  alreadyRefunded: number;
  feeAlreadyRefunded: number;
}): number {
  // BigInt: fee * amount can exceed 2^53, where ordinary JS numbers silently
  // lose precision. BigInt division rounds down.
  const cumulative = (BigInt(p.fee) * BigInt(p.alreadyRefunded + p.refundAmount)) / BigInt(p.paymentAmount);
  const share = Number(cumulative) - p.feeAlreadyRefunded;
  return Math.max(0, Math.min(share, p.refundAmount));
}

/**
 * Fee = 2.9% + fixed, rounded half-up to the nearest minor unit, using only
 * integer arithmetic. Example: 1000 cents -> 29 + 30 = 59.
 */
export function calculateFee(amount: number, currency: string): number {
  const percentage = Math.floor((amount * FEE_BPS + 5_000) / 10_000);
  return Math.min(amount, percentage + CURRENCIES[currency]!.fixedFee);
}
