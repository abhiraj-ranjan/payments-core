import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { ApiError } from "../src/errors";
import { calculateFee, feeShareForRefund, MAX_AMOUNT, parseAmount, parseCurrency } from "../src/money";

describe("money", () => {
  it("calculates fees with integer maths: 2.9% + fixed, rounded half-up", () => {
    assert.equal(calculateFee(1000, "usd"), 29 + 30); // $10.00 -> 59c
    assert.equal(calculateFee(50, "usd"), 1 + 30); // 1.45 rounds down to 1
    assert.equal(calculateFee(1500, "usd"), 44 + 30); // 43.5 rounds up to 44
    assert.equal(calculateFee(50000, "inr"), 1450 + 300); // Rs 500 -> Rs 17.50
    assert.equal(calculateFee(MAX_AMOUNT, "usd"), Math.floor((MAX_AMOUNT * 290 + 5000) / 10000) + 30);
  });

  it("never charges a fee larger than the amount", () => {
    for (let amount = 1; amount <= 100; amount++) assert.ok(calculateFee(amount, "usd") <= amount);
  });

  it("rejects non-integer, negative, too-small and too-large amounts", () => {
    for (const bad of [10.5, -100, 0, "1000", null, Number.NaN]) {
      assert.throws(() => parseAmount(bad, "usd"), ApiError, `should reject ${String(bad)}`);
    }
    assert.throws(() => parseAmount(49, "usd"), /at least 50/);
    assert.throws(() => parseAmount(MAX_AMOUNT + 1, "usd"), /at most/);
    assert.equal(parseAmount(49, "usd", { enforceMinimum: false }), 49);
    assert.equal(parseAmount(50, "usd"), 50);
  });

  it("accepts known currencies case-insensitively and rejects others", () => {
    assert.equal(parseCurrency("USD"), "usd");
    assert.equal(parseCurrency("inr"), "inr");
    assert.throws(() => parseCurrency("xyz"), ApiError);
    assert.throws(() => parseCurrency(undefined), ApiError);
  });

  it("returns exactly the original fee across any sequence of partial refunds", () => {
    // Property test: random payments split into random partial refunds. The
    // fee shares must always add up to exactly the fee, never more or less.
    for (let run = 0; run < 2_000; run++) {
      const amount = 50 + Math.floor(Math.random() * 1_000_000);
      const fee = calculateFee(amount, "usd");
      let refunded = 0;
      let feeRefunded = 0;
      while (refunded < amount) {
        const left = amount - refunded;
        const part = Math.random() < 0.3 ? left : 1 + Math.floor(Math.random() * left);
        const share = feeShareForRefund({
          paymentAmount: amount,
          fee,
          refundAmount: part,
          alreadyRefunded: refunded,
          feeAlreadyRefunded: feeRefunded,
        });
        assert.ok(share >= 0 && share <= part, "fee share must be between 0 and the refund amount");
        refunded += part;
        feeRefunded += share;
      }
      assert.equal(feeRefunded, fee, `amount=${amount}`);
    }
  });

  it("stays exact for amounts where fee * amount exceeds 2^53", () => {
    const amount = MAX_AMOUNT;
    const fee = calculateFee(amount, "usd");
    const share = feeShareForRefund({
      paymentAmount: amount,
      fee,
      refundAmount: amount - 1,
      alreadyRefunded: 0,
      feeAlreadyRefunded: 0,
    });
    const exact = (BigInt(fee) * BigInt(amount - 1)) / BigInt(amount);
    assert.equal(BigInt(share), exact);
  });
});
