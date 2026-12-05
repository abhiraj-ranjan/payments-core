import type { Client, Queryable } from "../db";
import { ApiError } from "../errors";
import { newId } from "../ids";

/**
 * Double-entry ledger.
 *
 * Every movement of money is a *transaction* made of two or more *entries*.
 * Each entry debits or credits one account, and in every transaction
 * total debits == total credits. Money is never created or destroyed, only
 * moved, so the books always balance.
 *
 * Accounts used by the payments flow (one set per currency):
 *
 *   sys_processor_receivable_<ccy>  asset,     debit-normal   money the card processor owes us
 *   sys_fee_revenue_<ccy>           revenue,   credit-normal  our fees
 *   mer_<merchant>_<ccy>            liability, credit-normal  money we owe the merchant
 *
 * A $10.00 payment with a $0.59 fee is posted as:
 *   debit  sys_processor_receivable_usd  1000
 *   credit mer_acct123_usd                 941
 *   credit sys_fee_revenue_usd              59
 */

export type Direction = "debit" | "credit";

export interface EntryInput {
  accountId: string;
  direction: Direction;
  amount: number;
}

export interface PostInput {
  description: string;
  /** Unique business reference, e.g. "capture:pi_123". Posting it twice fails. */
  reference: string;
  currency: string;
  entries: EntryInput[];
}

export interface AccountRow {
  id: string;
  name: string;
  currency: string;
  normal_balance: Direction;
  allow_negative: boolean;
  balance: number;
}

export const systemAccountId = {
  processorReceivable: (ccy: string) => `sys_processor_receivable_${ccy}`,
  feeRevenue: (ccy: string) => `sys_fee_revenue_${ccy}`,
};
export const merchantAccountId = (merchantId: string, ccy: string) => `mer_${merchantId}_${ccy}`;

export async function createAccount(
  db: Queryable,
  a: { id: string; name: string; currency: string; normalBalance: Direction; allowNegative?: boolean },
): Promise<void> {
  // ON CONFLICT DO NOTHING makes this safe to call repeatedly and concurrently.
  await db.query(
    `INSERT INTO accounts (id, name, currency, normal_balance, allow_negative)
     VALUES ($1, $2, $3, $4, $5) ON CONFLICT (id) DO NOTHING`,
    [a.id, a.name, a.currency, a.normalBalance, a.allowNegative ?? false],
  );
}

/** Make sure the system accounts and the merchant's account exist for a currency. */
export async function ensurePaymentAccounts(db: Queryable, merchantId: string, ccy: string): Promise<void> {
  await createAccount(db, {
    id: systemAccountId.processorReceivable(ccy),
    name: `Processor receivable (${ccy})`,
    currency: ccy,
    normalBalance: "debit",
  });
  await createAccount(db, {
    id: systemAccountId.feeRevenue(ccy),
    name: `Fee revenue (${ccy})`,
    currency: ccy,
    normalBalance: "credit",
  });
  await createAccount(db, {
    id: merchantAccountId(merchantId, ccy),
    name: `Merchant balance ${merchantId} (${ccy})`,
    currency: ccy,
    normalBalance: "credit",
  });
}

/**
 * Post a balanced transaction. MUST be called inside a database transaction
 * so the entries, the balance updates and the caller's own writes commit or
 * roll back together.
 *
 * Steps:
 *  1. Validate: positive integer amounts, debits == credits.
 *  2. Lock every touched account with SELECT ... FOR UPDATE, always in sorted
 *     id order. A consistent lock order means two concurrent transfers can
 *     never deadlock waiting on each other.
 *  3. Check the new balances (no overdrafts unless allowed).
 *  4. Insert the transaction and its entries; update the cached balances.
 *
 * The database re-checks the important rules (balanced transaction,
 * non-negative balance, append-only) with triggers and constraints, so a bug
 * here cannot corrupt the books.
 */
export async function postTransaction(client: Client, input: PostInput): Promise<string> {
  if (input.entries.length < 2) throw new Error("a ledger transaction needs at least two entries");

  let net = 0;
  const deltas = new Map<string, { debit: number; credit: number }>();
  for (const e of input.entries) {
    if (!Number.isSafeInteger(e.amount) || e.amount <= 0) {
      throw new Error(`invalid ledger amount ${e.amount}`);
    }
    net += e.direction === "debit" ? e.amount : -e.amount;
    const d = deltas.get(e.accountId) ?? { debit: 0, credit: 0 };
    d[e.direction] += e.amount;
    deltas.set(e.accountId, d);
  }
  if (net !== 0) throw new Error(`unbalanced ledger transaction (${input.reference}): net ${net}`);

  const accountIds = [...deltas.keys()].sort();
  const { rows: accounts } = await client.query<AccountRow>(
    `SELECT id, name, currency, normal_balance, allow_negative, balance
       FROM accounts WHERE id = ANY($1) ORDER BY id FOR UPDATE`,
    [accountIds],
  );
  if (accounts.length !== accountIds.length) {
    const found = new Set(accounts.map((a) => a.id));
    throw new Error(`unknown ledger account(s): ${accountIds.filter((id) => !found.has(id)).join(", ")}`);
  }

  const newBalances = new Map<string, number>();
  for (const acct of accounts) {
    if (acct.currency !== input.currency) {
      throw new Error(`account ${acct.id} is ${acct.currency}, transaction is ${input.currency}`);
    }
    const d = deltas.get(acct.id)!;
    // Balance is kept in the account's "normal" direction: a credit-normal
    // account goes up on credits and down on debits, and vice versa.
    const change = acct.normal_balance === "debit" ? d.debit - d.credit : d.credit - d.debit;
    const next = acct.balance + change;
    if (next < 0 && !acct.allow_negative) {
      throw new ApiError(
        402,
        "invalid_request_error",
        "insufficient_funds",
        `Account ${acct.id} has insufficient funds for this operation`,
      );
    }
    newBalances.set(acct.id, next);
  }

  const txnId = newId("ltx");
  try {
    await client.query(
      `INSERT INTO ledger_transactions (id, description, reference) VALUES ($1, $2, $3)`,
      [txnId, input.description, input.reference],
    );
  } catch (err) {
    if ((err as { code?: string }).code === "23505") {
      throw new Error(`ledger reference already posted: ${input.reference}`);
    }
    throw err;
  }

  // One multi-row INSERT for all entries.
  const values: unknown[] = [];
  const placeholders = input.entries.map((e, i) => {
    values.push(txnId, e.accountId, e.direction, e.amount, input.currency);
    const b = i * 5;
    return `($${b + 1}, $${b + 2}, $${b + 3}, $${b + 4}, $${b + 5})`;
  });
  await client.query(
    `INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, currency)
     VALUES ${placeholders.join(", ")}`,
    values,
  );

  for (const [id, balance] of newBalances) {
    await client.query(`UPDATE accounts SET balance = $2 WHERE id = $1`, [id, balance]);
  }
  return txnId;
}

export async function getAccount(db: Queryable, id: string): Promise<AccountRow | undefined> {
  const { rows } = await db.query<AccountRow>(
    `SELECT id, name, currency, normal_balance, allow_negative, balance FROM accounts WHERE id = $1`,
    [id],
  );
  return rows[0];
}

export interface VerifyResult {
  ok: boolean;
  problems: string[];
  stats: { accounts: number; transactions: number; entries: number };
}

/**
 * Audit the whole ledger from scratch. In production you'd run this as a
 * scheduled job and page someone if it ever fails.
 *  - every transaction balances
 *  - every cached balance equals the sum of its entries
 *  - across the whole ledger, debits == credits in each currency
 */
export async function verifyLedger(db: Queryable): Promise<VerifyResult> {
  const problems: string[] = [];

  const unbalanced = await db.query<{ transaction_id: string; net: number }>(
    `SELECT transaction_id, sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) AS net
       FROM ledger_entries GROUP BY transaction_id, currency
     HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0`,
  );
  for (const r of unbalanced.rows) problems.push(`transaction ${r.transaction_id} is off by ${r.net}`);

  const drift = await db.query<{ id: string; cached: number; computed: number }>(
    `SELECT a.id, a.balance AS cached,
            COALESCE(sum(CASE
              WHEN e.direction = a.normal_balance THEN e.amount
              WHEN e.direction IS NOT NULL THEN -e.amount END), 0)::bigint AS computed
       FROM accounts a LEFT JOIN ledger_entries e ON e.account_id = a.id
      GROUP BY a.id
     HAVING a.balance <> COALESCE(sum(CASE
              WHEN e.direction = a.normal_balance THEN e.amount
              WHEN e.direction IS NOT NULL THEN -e.amount END), 0)`,
  );
  for (const r of drift.rows) {
    problems.push(`account ${r.id}: cached balance ${r.cached} != computed ${r.computed}`);
  }

  const global = await db.query<{ currency: string; net: number }>(
    `SELECT currency, sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) AS net
       FROM ledger_entries GROUP BY currency
     HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0`,
  );
  for (const r of global.rows) problems.push(`ledger is off by ${r.net} in ${r.currency}`);

  const counts = await db.query<{ accounts: number; transactions: number; entries: number }>(
    `SELECT (SELECT count(*) FROM accounts)::bigint            AS accounts,
            (SELECT count(*) FROM ledger_transactions)::bigint AS transactions,
            (SELECT count(*) FROM ledger_entries)::bigint      AS entries`,
  );
  return { ok: problems.length === 0, problems, stats: counts.rows[0]! };
}
