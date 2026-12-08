"""Refunds use the same phase pattern as confirm, with one important twist:

  RESERVE THE MONEY IN THE LEDGER FIRST, THEN CALL THE PROCESSOR.

If we called the processor first and only then found the merchant could not
cover the refund, the money would already be gone. Debiting the ledger first
means the processor is only ever asked to refund money we have set aside.

Ledger posting for a refund of R with fee share F:
  debit  mer_<merchant>_<ccy>            R - F
  debit  sys_fee_revenue_<ccy>           F
  credit sys_processor_receivable_<ccy>  R
"""

from __future__ import annotations

from typing import Any

from ..context import AppContext
from ..db import Conn, Pool, fetch_one
from ..errors import ApiError, invalid, not_found
from ..events.events import record_event
from ..idempotency.idempotency import ApiResponse, KeyRow, MoveTo, PhaseContext, Respond
from ..ids import new_id
from ..ledger.ledger import Entry, fee_revenue_account, merchant_account, post_transaction, processor_receivable_account
from ..money import fee_share_for_refund, parse_amount
from .payment_intents import get_payment_intent, serialize_payment_intent


def serialize_refund(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"],
        "object": "refund",
        "amount": r["amount"],
        "currency": r["currency"],
        "payment_intent": r["payment_intent_id"],
        "fee_refunded": r["fee_refunded"],
        "status": r["status"],
        "created": int(r["created_at"].timestamp()),
    }


async def get_refund(db: Conn | Pool, refund_id: str) -> dict[str, Any]:
    row = await fetch_one(db, "SELECT * FROM refunds WHERE id = %s", (refund_id,))
    if row is None:
        raise not_found("refund", refund_id)
    return row


async def create_refund(ctx: AppContext, idempotency_key: str, params: dict[str, Any]) -> ApiResponse:
    # Phase 1 (atomic): validate, create the refund, reserve the money.
    async def started(_key: KeyRow, phase: PhaseContext) -> KeyRow:
        async def work(conn: Conn) -> MoveTo:
            intent_id = params.get("payment_intent")
            if not isinstance(intent_id, str):
                raise invalid("parameter_missing", "payment_intent is required", "payment_intent")
            # Locking the intent serialises concurrent refunds of the same
            # payment, so together they can never exceed the amount.
            pi = await get_payment_intent(conn, intent_id, for_update=True)
            if pi["status"] != "succeeded":
                raise ApiError(
                    400, "invalid_request_error", "payment_intent_unexpected_state",
                    f"Only succeeded payments can be refunded; this one is {pi['status']}.",
                )

            # Count pending refunds too: their money is already reserved.
            totals = await fetch_one(
                conn,
                """SELECT COALESCE(sum(amount), 0)::bigint AS refunded,
                          COALESCE(sum(fee_refunded), 0)::bigint AS fee_refunded
                     FROM refunds WHERE payment_intent_id = %s""",
                (pi["id"],),
            )
            assert totals is not None
            remaining = pi["amount"] - totals["refunded"]
            if remaining == 0:
                raise ApiError(
                    400, "invalid_request_error", "charge_already_refunded", "This payment is already fully refunded."
                )
            amount = (
                remaining
                if params.get("amount") is None
                else parse_amount(params.get("amount"), pi["currency"], enforce_minimum=False)
            )
            if amount > remaining:
                raise invalid(
                    "amount_too_large", f"Refund amount {amount} is greater than the unrefunded amount {remaining}",
                    "amount",
                )

            fee_share = fee_share_for_refund(
                payment_amount=pi["amount"],
                fee=pi["application_fee"] or 0,
                refund_amount=amount,
                already_refunded=totals["refunded"],
                fee_already_refunded=totals["fee_refunded"],
            )
            refund = await fetch_one(
                conn,
                """INSERT INTO refunds (id, payment_intent_id, amount, currency, status, fee_refunded)
                   VALUES (%s, %s, %s, %s, 'pending', %s) RETURNING *""",
                (new_id("re"), pi["id"], amount, pi["currency"], fee_share),
            )
            assert refund is not None

            entries = [
                Entry(merchant_account(pi["merchant_id"], pi["currency"]), "debit", amount - fee_share),
                Entry(fee_revenue_account(pi["currency"]), "debit", fee_share),
                Entry(processor_receivable_account(pi["currency"]), "credit", amount),
            ]
            await post_transaction(
                conn,
                description=f"Refund {refund['id']} of {pi['id']}",
                reference=f"refund:{refund['id']}",
                currency=pi["currency"],
                entries=[e for e in entries if e.amount > 0],
            )
            await record_event(conn, "refund.created", serialize_refund(refund))
            return MoveTo("refund_reserved", refund_id=refund["id"])

        key = await phase.atomic(work)
        # Test hook: die after the money is reserved but before the processor call.
        ctx.faults.crash_point("refund.crash_after_ledger")
        return key

    # Phase 2 (external): ask the processor to refund. Phase 3 (atomic): mark it done.
    async def refund_reserved(key: KeyRow, phase: PhaseContext) -> KeyRow:
        refund = await get_refund(ctx.pool, key["refund_id"])
        pi = await get_payment_intent(ctx.pool, refund["payment_intent_id"])

        # The refund's own id is the processor idempotency key: repeat-safe.
        processor_refund_id = await ctx.processor.refund(
            idempotency_key=refund["id"], charge_id=pi["processor_charge_id"], amount=refund["amount"]
        )

        ctx.faults.crash_point("refund.crash_after_processor")

        async def work(conn: Conn) -> Respond:
            updated = await fetch_one(
                conn,
                """UPDATE refunds SET status = 'succeeded', processor_refund_id = %s, updated_at = now()
                    WHERE id = %s AND status = 'pending' RETURNING *""",
                (processor_refund_id, refund["id"]),
            )
            if updated is None:
                raise RuntimeError(f"invariant violated: refund {refund['id']} is not pending")
            pi_row = await fetch_one(
                conn,
                """UPDATE payment_intents SET amount_refunded = amount_refunded + %s, updated_at = now()
                    WHERE id = %s RETURNING *""",
                (refund["amount"], pi["id"]),
            )
            assert pi_row is not None
            body = serialize_refund(updated)
            await record_event(
                conn, "charge.refunded", {"refund": body, "payment_intent": serialize_payment_intent(pi_row)}
            )
            return Respond(200, body)

        return await phase.atomic(work)

    return await ctx.idempotency.run(
        key=idempotency_key,
        method="POST",
        path="/v1/refunds",
        params=params,
        phases={"started": started, "refund_reserved": refund_reserved},
    )
