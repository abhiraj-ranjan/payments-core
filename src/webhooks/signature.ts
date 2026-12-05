import { createHmac, timingSafeEqual } from "node:crypto";

/**
 * Webhook signatures, in the same format Stripe uses:
 *
 *   Payments-Signature: t=1733450000,v1=<hex HMAC-SHA256 of "t.body">
 *
 * - The HMAC proves the request came from us: only we and the merchant know
 *   the endpoint secret.
 * - Signing the timestamp together with the body, and rejecting old
 *   timestamps, stops an attacker from replaying a captured webhook later.
 * - The comparison uses timingSafeEqual, so an attacker can't learn the
 *   correct signature byte by byte from response times.
 *
 * Merchants copy verifyWebhookSignature into their own server.
 * See https://docs.stripe.com/webhooks#verify-events
 */

export const SIGNATURE_HEADER = "payments-signature";
export const DEFAULT_TOLERANCE_SECONDS = 300;

export function sign(payload: string, secret: string, timestamp: number): string {
  return createHmac("sha256", secret).update(`${timestamp}.${payload}`).digest("hex");
}

export function signatureHeader(payload: string, secret: string, timestamp = Math.floor(Date.now() / 1000)): string {
  return `t=${timestamp},v1=${sign(payload, secret, timestamp)}`;
}

export class SignatureVerificationError extends Error {}

/** Throws SignatureVerificationError unless the header is valid for this payload and secret. */
export function verifyWebhookSignature(
  payload: string,
  header: string | undefined,
  secret: string,
  opts: { toleranceSeconds?: number; now?: number } = {},
): void {
  if (!header) throw new SignatureVerificationError("missing signature header");

  let timestamp: number | undefined;
  const signatures: string[] = [];
  for (const part of header.split(",")) {
    const [k, v] = part.split("=", 2);
    if (k === "t" && v) timestamp = Number(v);
    if (k === "v1" && v) signatures.push(v);
  }
  if (timestamp === undefined || !Number.isInteger(timestamp) || signatures.length === 0) {
    throw new SignatureVerificationError("malformed signature header");
  }

  const now = opts.now ?? Math.floor(Date.now() / 1000);
  if (Math.abs(now - timestamp) > (opts.toleranceSeconds ?? DEFAULT_TOLERANCE_SECONDS)) {
    throw new SignatureVerificationError("timestamp outside the tolerance window");
  }

  const expected = Buffer.from(sign(payload, secret, timestamp), "hex");
  const ok = signatures.some((s) => {
    const given = Buffer.from(s, "hex");
    return given.length === expected.length && timingSafeEqual(given, expected);
  });
  if (!ok) throw new SignatureVerificationError("signature does not match");
}
