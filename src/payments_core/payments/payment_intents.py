"""PaymentIntent: one attempt by a merchant to collect an amount from a customer.

State machine (only these transitions are allowed):

  requires_confirmation --confirm--> processing --charge ok-----> succeeded
                                         |
                                         +--card declined--> requires_payment_method
  requires_payment_method --confirm again (new card)--> processing ...

Moving to `processing` happens under a row lock, so two concurrent confirms of
the same intent can never both reach the card processor.
"""

from __future__ import annotations

from typing import Any

from psycopg.types.json import Json

from ..context import AppContext
from ..db import Conn, Pool, fetch_one
from ..errors import ApiError, invalid, not_found
from ..events.events import record_event
from ..idempotency.idempotency import ApiResponse, KeyRow, MoveTo, PhaseContext, Respond
from ..ids import new_id
from ..ledger.ledger import (
    Entry,
    ensure_payment_accounts,
    fee_revenue_account,
    merchant_account,
    post_transaction,
    processor_receivable_account,
)
from ..money import calculate_fee, parse_amount, parse_currency
from ..processor.fake_processor import TEST_PAYMENT_METHODS
from .merchants import get_merchant

CONFIRMABLE = ("requires_confirmation", "requires_payment_method")


def serialize_payment_intent(pi: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": pi["id"],
        "object": "payment_intent",
        "amount": pi["amount"],
        "amount_refunded": pi["amount_refunded"],
        "application_fee_amount": pi["application_fee"],
        "currency": pi["currency"],
        "description": pi["description"],
        "latest_charge": pi["processor_charge_id"],
        "last_payment_error": pi["last_payment_error"],
        "merchant": pi["merchant_id"],
        "payment_method": pi["payment_method"],
        "status": pi["status"],
        "created": int(pi["created_at"].timestamp()),
    }


async def get_payment_intent(db: Conn | Pool, intent_id: str, *, for_update: bool = False) -> dict[str, Any]:
    sql = "SELECT * FROM payment_intents WHERE id = %s" + (" FOR UPDATE" if for_update else "")
    row = await fetch_one(db, sql, (intent_id,))
    if row is None:
        raise not_found("payment_intent", intent_id)
    return row


# -----------------------------------------------------------------------------
# POST /v1/payment_intents
# -----------------------------------------------------------------------------


async def create_payment_intent(ctx: AppContext, idempotency_key: str, params: dict[str, Any]) -> ApiResponse:
    # A single atomic phase: nothing external happens.
    async def started(_key: KeyRow, phase: PhaseContext) -> KeyRow:
        async def work(conn: Conn) -> Respond:
            # Validation happens INSIDE the phase (not in FastAPI's request
            # parsing) so that a 4xx is saved on the idempotency key and replayed.
            currency = parse_currency(params.get("currency"))
            amount = parse_amount(params.get("amount"), currency)
            merchant_id = params.get("merchant")
            if not isinstance(merchant_id, str):
                raise invalid("parameter_missing", "merchant is required", "merchant")
            description = params.get("description")
            if description is not None and not isinstance(description, str):
                raise invalid("parameter_invalid", "description must be a string", "description")
            merchant = await get_merchant(conn, merchant_id)
            await ensure_payment_accounts(conn, merchant["id"], currency)

            row = await fetch_one(
                conn,
                """INSERT INTO payment_intents (id, merchant_id, amount, currency, description, status)
                   VALUES (%s, %s, %s, %s, %s, 'requires_confirmation') RETURNING *""",
                (new_id("pi"), merchant["id"], amount, currency, description),
            )
            assert row is not None
            body = serialize_payment_intent(row)
            await record_event(conn, "payment_intent.created", body)
            return Respond(200, body)

        return await phase.atomic(work)

    return await ctx.idempotency.run(
        key=idempotency_key, method="POST", path="/v1/payment_intents", params=params, phases={"started": started}
    )


# -----------------------------------------------------------------------------
# POST /v1/payment_intents/{id}/confirm
# -----------------------------------------------------------------------------


async def confirm_payment_intent(
    ctx: AppContext, idempotency_key: str, intent_id: str, params: dict[str, Any]
) -> ApiResponse:
    # Phase 1 (atomic): validate and move the intent to `processing`.
    async def started(_key: KeyRow, phase: PhaseContext) -> KeyRow:
        async def work(conn: Conn) -> MoveTo:
            pi = await get_payment_intent(conn, intent_id, for_update=True)
            payment_method = params.get("payment_method")
            if not isinstance(payment_method, str) or payment_method not in TEST_PAYMENT_METHODS:
                raise ApiError(
                    400, "invalid_request_error", "resource_missing",
                    f"No such payment_method. Test methods: {', '.join(TEST_PAYMENT_METHODS)}",
                    "payment_method",
                )
            if pi["status"] not in CONFIRMABLE:
                raise ApiError(
                    400, "invalid_request_error", "payment_intent_unexpected_state",
                    f"This PaymentIntent's status is {pi['status']}; it can only be confirmed when "
                    f"{' or '.join(CONFIRMABLE)}.",
                )
            attempt = pi["confirm_attempts"] + 1
            await conn.execute(
                """UPDATE payment_intents
                      SET status = 'processing', payment_method = %s, confirm_attempts = %s,
                          processor_idempotency_key = %s, last_payment_error = NULL, updated_at = now()
                    WHERE id = %s""",
                # The processor key comes from the intent and attempt number, not
                # from the client's key: two different client requests can never
                # produce two charges for the same attempt.
                (payment_method, attempt, f"{pi['id']}_attempt_{attempt}", pi["id"]),
            )
            return MoveTo("charge_requested", payment_intent_id=pi["id"])

        return await phase.atomic(work)

    # Phase 2 (external): charge the card. Phase 3 (atomic): save the result.
    async def charge_requested(key: KeyRow, phase: PhaseContext) -> KeyRow:
        pi = await get_payment_intent(ctx.pool, key["payment_intent_id"])

        # Safe to repeat after a crash: same processor key -> same charge.
        charge = await ctx.processor.charge(
            idempotency_key=pi["processor_idempotency_key"],
            amount=pi["amount"],
            currency=pi["currency"],
            payment_method=pi["payment_method"],
        )

        # Test hook: the process "dies" here, after the card was charged but
        # before we saved anything. A retry must not charge again.
        ctx.faults.crash_point("confirm.crash_after_processor")

        async def work(conn: Conn) -> Respond:
            current = await get_payment_intent(conn, pi["id"], for_update=True)
            if current["status"] != "processing":
                raise RuntimeError(f"invariant violated: {pi['id']} is {current['status']}, expected processing")
            if charge.status == "succeeded":
                return await _record_success(conn, current, charge.id)
            return await _record_decline(conn, current, charge.id, charge.decline_code or "generic_decline")

        return await phase.atomic(work)

    return await ctx.idempotency.run(
        key=idempotency_key,
        method="POST",
        path=f"/v1/payment_intents/{intent_id}/confirm",
        params=params,
        phases={"started": started, "charge_requested": charge_requested},
    )


async def _record_success(conn: Conn, pi: dict[str, Any], charge_id: str) -> Respond:
    fee = calculate_fee(pi["amount"], pi["currency"])
    entries = [
        Entry(processor_receivable_account(pi["currency"]), "debit", pi["amount"]),
        Entry(merchant_account(pi["merchant_id"], pi["currency"]), "credit", pi["amount"] - fee),
        Entry(fee_revenue_account(pi["currency"]), "credit", fee),
    ]
    await post_transaction(
        conn,
        description=f"Capture of {pi['id']}",
        reference=f"capture:{pi['id']}",
        currency=pi["currency"],
        entries=[e for e in entries if e.amount > 0],
    )
    row = await fetch_one(
        conn,
        """UPDATE payment_intents
              SET status = 'succeeded', processor_charge_id = %s, application_fee = %s, updated_at = now()
            WHERE id = %s RETURNING *""",
        (charge_id, fee, pi["id"]),
    )
    assert row is not None
    body = serialize_payment_intent(row)
    await record_event(conn, "payment_intent.succeeded", body)
    return Respond(200, body)


async def _record_decline(conn: Conn, pi: dict[str, Any], charge_id: str, decline_code: str) -> Respond:
    error = {
        "type": "card_error",
        "code": "card_declined",
        "decline_code": decline_code,
        "message": "Your card was declined.",
        "charge": charge_id,
    }
    row = await fetch_one(
        conn,
        """UPDATE payment_intents
              SET status = 'requires_payment_method', processor_charge_id = %s,
                  last_payment_error = %s, updated_at = now()
            WHERE id = %s RETURNING *""",
        (charge_id, Json(error), pi["id"]),
    )
    assert row is not None
    body = serialize_payment_intent(row)
    await record_event(conn, "payment_intent.payment_failed", body)
    # 402 like Stripe. Saved on the idempotency key, so retrying this exact
    # request returns the same decline; a new card needs a new key.
    return Respond(402, {"error": {**error, "payment_intent": body}})
