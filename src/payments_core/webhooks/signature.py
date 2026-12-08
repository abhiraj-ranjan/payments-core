"""Webhook signatures, in the same format Stripe uses:

  Payments-Signature: t=1733450000,v1=<hex HMAC-SHA256 of "t.body">

- The HMAC proves the request came from us: only we and the merchant know the
  endpoint secret.
- Signing the timestamp together with the body, and rejecting old timestamps,
  stops an attacker from replaying a captured webhook later.
- The comparison uses hmac.compare_digest (constant time), so an attacker can't
  learn the correct signature byte by byte from response times.

Merchants copy verify_webhook_signature into their own server.
See https://docs.stripe.com/webhooks#verify-events
"""

from __future__ import annotations

import hashlib
import hmac
import time

SIGNATURE_HEADER = "payments-signature"
DEFAULT_TOLERANCE_SECONDS = 300


def sign(payload: str, secret: str, timestamp: int) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()


def signature_header(payload: str, secret: str, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    return f"t={ts},v1={sign(payload, secret, ts)}"


class SignatureVerificationError(Exception):
    pass


def verify_webhook_signature(
    payload: str,
    header: str | None,
    secret: str,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
) -> None:
    """Raise SignatureVerificationError unless the header is valid for this payload and secret."""
    if not header:
        raise SignatureVerificationError("missing signature header")

    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, _, value = part.partition("=")
        if key == "t" and value.isdigit():
            timestamp = int(value)
        elif key == "v1" and value:
            signatures.append(value)
    if timestamp is None or not signatures:
        raise SignatureVerificationError("malformed signature header")

    current = int(time.time()) if now is None else now
    if abs(current - timestamp) > tolerance_seconds:
        raise SignatureVerificationError("timestamp outside the tolerance window")

    expected = sign(payload, secret, timestamp)
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        raise SignatureVerificationError("signature does not match")
