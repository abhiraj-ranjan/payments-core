from __future__ import annotations

from typing import Any

from ..db import Conn, Pool, fetch_all, fetch_one
from ..errors import invalid, not_found
from ..ids import new_id
from ..ledger.ledger import merchant_account
from ..money import CURRENCIES


def serialize_merchant(m: dict[str, Any]) -> dict[str, Any]:
    return {"id": m["id"], "object": "merchant", "name": m["name"], "created": int(m["created_at"].timestamp())}


async def create_merchant(db: Conn | Pool, params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        raise invalid("parameter_invalid", "name is required (1-200 characters)", "name")
    row = await fetch_one(
        db, "INSERT INTO merchants (id, name) VALUES (%s, %s) RETURNING *", (new_id("acct", 16), name.strip())
    )
    assert row is not None
    return serialize_merchant(row)


async def get_merchant(db: Conn | Pool, merchant_id: str) -> dict[str, Any]:
    row = await fetch_one(db, "SELECT * FROM merchants WHERE id = %s", (merchant_id,))
    if row is None:
        raise not_found("merchant", merchant_id)
    return row


async def get_merchant_balance(db: Conn | Pool, merchant_id: str) -> dict[str, Any]:
    """The merchant's balance per currency, read from the ledger."""
    await get_merchant(db, merchant_id)
    # Exact ids, not LIKE: in LIKE "_" is a wildcard, so a pattern for merchant
    # acct_ABC could also match acct_ABCD's accounts.
    ids = [merchant_account(merchant_id, ccy) for ccy in CURRENCIES]
    rows = await fetch_all(
        db, "SELECT currency, balance FROM accounts WHERE id = ANY(%s) ORDER BY currency", (ids,)
    )
    return {
        "object": "balance",
        "merchant": merchant_id,
        "available": [{"currency": r["currency"], "amount": r["balance"]} for r in rows],
    }
