"""Double-entry ledger.

Every movement of money is a *transaction* made of two or more *entries*.
Each entry debits or credits one account, and in every transaction
total debits == total credits. Money is never created or destroyed, only
moved, so the books always balance.

Accounts used by the payments flow (one set per currency):

  sys_processor_receivable_<ccy>  asset,     debit-normal   money the card processor owes us
  sys_fee_revenue_<ccy>           revenue,   credit-normal  our fees
  mer_<merchant>_<ccy>            liability, credit-normal  money we owe the merchant

A $10.00 payment with a $0.59 fee is posted as:
  debit  sys_processor_receivable_usd  1000
  credit mer_acct123_usd                 941
  credit sys_fee_revenue_usd              59
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from psycopg import errors

from ..db import Conn, Pool, execute, fetch_all, fetch_one
from ..errors import ApiError
from ..ids import new_id

Direction = Literal["debit", "credit"]


@dataclass(frozen=True)
class Entry:
    account_id: str
    direction: Direction
    amount: int


def processor_receivable_account(ccy: str) -> str:
    return f"sys_processor_receivable_{ccy}"


def fee_revenue_account(ccy: str) -> str:
    return f"sys_fee_revenue_{ccy}"


def merchant_account(merchant_id: str, ccy: str) -> str:
    return f"mer_{merchant_id}_{ccy}"


async def create_account(
    db: Conn | Pool,
    *,
    id: str,
    name: str,
    currency: str,
    normal_balance: Direction,
    allow_negative: bool = False,
) -> None:
    # ON CONFLICT DO NOTHING makes this safe to call repeatedly and concurrently.
    await execute(
        db,
        """INSERT INTO accounts (id, name, currency, normal_balance, allow_negative)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
        (id, name, currency, normal_balance, allow_negative),
    )


async def ensure_payment_accounts(db: Conn | Pool, merchant_id: str, ccy: str) -> None:
    """Make sure the system accounts and the merchant's account exist for a currency."""
    await create_account(
        db, id=processor_receivable_account(ccy), name=f"Processor receivable ({ccy})",
        currency=ccy, normal_balance="debit",
    )
    await create_account(
        db, id=fee_revenue_account(ccy), name=f"Fee revenue ({ccy})",
        currency=ccy, normal_balance="credit",
    )
    await create_account(
        db, id=merchant_account(merchant_id, ccy), name=f"Merchant balance {merchant_id} ({ccy})",
        currency=ccy, normal_balance="credit",
    )


async def post_transaction(
    conn: Conn, *, description: str, reference: str, currency: str, entries: list[Entry]
) -> str:
    """Post a balanced transaction. MUST be called inside a database transaction
    so the entries, the balance updates and the caller's own writes commit or
    roll back together.

    Steps:
     1. Validate: positive integer amounts, debits == credits.
     2. Lock every touched account with SELECT ... FOR UPDATE, always in sorted
        id order. A consistent lock order means two concurrent transfers can
        never deadlock waiting on each other.
     3. Check the new balances (no overdrafts unless allowed).
     4. Insert the transaction and its entries; update the cached balances.

    The database re-checks the important rules (balanced transaction,
    non-negative balance, append-only) with triggers and constraints, so a bug
    here cannot corrupt the books.
    """
    if len(entries) < 2:
        raise ValueError("a ledger transaction needs at least two entries")

    net = 0
    deltas: dict[str, dict[str, int]] = {}
    for e in entries:
        if not isinstance(e.amount, int) or e.amount <= 0:
            raise ValueError(f"invalid ledger amount {e.amount}")
        net += e.amount if e.direction == "debit" else -e.amount
        d = deltas.setdefault(e.account_id, {"debit": 0, "credit": 0})
        d[e.direction] += e.amount
    if net != 0:
        raise ValueError(f"unbalanced ledger transaction ({reference}): net {net}")

    account_ids = sorted(deltas)
    accounts = await fetch_all(
        conn,
        """SELECT id, currency, normal_balance, allow_negative, balance
             FROM accounts WHERE id = ANY(%s) ORDER BY id FOR UPDATE""",
        (account_ids,),
    )
    if len(accounts) != len(account_ids):
        found = {a["id"] for a in accounts}
        raise ValueError(f"unknown ledger account(s): {', '.join(i for i in account_ids if i not in found)}")

    new_balances: dict[str, int] = {}
    for acct in accounts:
        if acct["currency"] != currency:
            raise ValueError(f"account {acct['id']} is {acct['currency']}, transaction is {currency}")
        d = deltas[acct["id"]]
        # Balance is kept in the account's "normal" direction: a credit-normal
        # account goes up on credits and down on debits, and vice versa.
        change = d["debit"] - d["credit"] if acct["normal_balance"] == "debit" else d["credit"] - d["debit"]
        new_balance = acct["balance"] + change
        if new_balance < 0 and not acct["allow_negative"]:
            raise ApiError(
                402, "invalid_request_error", "insufficient_funds",
                f"Account {acct['id']} has insufficient funds for this operation",
            )
        new_balances[acct["id"]] = new_balance

    txn_id = new_id("ltx")
    try:
        await execute(
            conn,
            "INSERT INTO ledger_transactions (id, description, reference) VALUES (%s, %s, %s)",
            (txn_id, description, reference),
        )
    except errors.UniqueViolation as err:
        raise ValueError(f"ledger reference already posted: {reference}") from err

    cur = conn.cursor()
    await cur.executemany(
        """INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
           VALUES (%s, %s, %s, %s, %s)""",
        [(txn_id, e.account_id, e.direction, e.amount, currency) for e in entries],
    )
    for account_id, balance in new_balances.items():
        await execute(conn, "UPDATE accounts SET balance = %s WHERE id = %s", (balance, account_id))
    return txn_id


async def get_account(db: Conn | Pool, account_id: str) -> dict[str, Any] | None:
    return await fetch_one(
        db,
        "SELECT id, name, currency, normal_balance, allow_negative, balance FROM accounts WHERE id = %s",
        (account_id,),
    )


@dataclass
class VerifyResult:
    ok: bool
    problems: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)


async def verify_ledger(db: Conn | Pool) -> VerifyResult:
    """Audit the whole ledger from scratch. In production you'd run this as a
    scheduled job and page someone if it ever fails.
     - every transaction balances
     - every cached balance equals the sum of its entries
     - across the whole ledger, debits == credits in each currency
    """
    problems: list[str] = []

    for r in await fetch_all(
        db,
        """SELECT transaction_id, sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) AS net
             FROM ledger_entries GROUP BY transaction_id, currency
           HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0""",
    ):
        problems.append(f"transaction {r['transaction_id']} is off by {r['net']}")

    for r in await fetch_all(
        db,
        """SELECT a.id, a.balance AS cached, computed FROM accounts a
             CROSS JOIN LATERAL (
               SELECT COALESCE(sum(CASE WHEN e.direction = a.normal_balance THEN e.amount ELSE -e.amount END), 0)::bigint
                      AS computed
                 FROM ledger_entries e WHERE e.account_id = a.id) c
            WHERE a.balance <> c.computed""",
    ):
        problems.append(f"account {r['id']}: cached balance {r['cached']} != computed {r['computed']}")

    for r in await fetch_all(
        db,
        """SELECT currency, sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) AS net
             FROM ledger_entries GROUP BY currency
           HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0""",
    ):
        problems.append(f"ledger is off by {r['net']} in {r['currency']}")

    counts = await fetch_one(
        db,
        """SELECT (SELECT count(*) FROM accounts)::int            AS accounts,
                  (SELECT count(*) FROM ledger_transactions)::int AS transactions,
                  (SELECT count(*) FROM ledger_entries)::int      AS entries""",
    )
    return VerifyResult(ok=not problems, problems=problems, stats=dict(counts or {}))
