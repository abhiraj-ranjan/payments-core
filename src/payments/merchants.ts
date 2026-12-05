import type { Queryable } from "../db";
import { invalid, notFound } from "../errors";
import { newId } from "../ids";
import { merchantAccountId } from "../ledger/ledger";
import { CURRENCIES } from "../money";

export interface MerchantRow {
  id: string;
  name: string;
  created_at: Date;
}

export async function createMerchant(db: Queryable, params: { name?: unknown }) {
  if (typeof params.name !== "string" || params.name.trim() === "" || params.name.length > 200) {
    throw invalid("parameter_invalid", "name is required (1-200 characters)", "name");
  }
  const { rows } = await db.query<MerchantRow>(
    `INSERT INTO merchants (id, name) VALUES ($1, $2) RETURNING *`,
    [newId("acct", 16), params.name.trim()],
  );
  return serializeMerchant(rows[0]!);
}

export async function getMerchant(db: Queryable, id: string): Promise<MerchantRow> {
  const { rows } = await db.query<MerchantRow>(`SELECT * FROM merchants WHERE id = $1`, [id]);
  if (!rows[0]) throw notFound("merchant", id);
  return rows[0];
}

export function serializeMerchant(m: MerchantRow) {
  return { id: m.id, object: "merchant", name: m.name, created: Math.floor(m.created_at.getTime() / 1000) };
}

/** The merchant's balance per currency, read from the ledger. */
export async function getMerchantBalance(db: Queryable, merchantId: string) {
  await getMerchant(db, merchantId);
  // Exact ids, not LIKE: in LIKE "_" is a wildcard, so a pattern for merchant
  // acct_ABC could also match acct_ABCD's accounts.
  const ids = Object.keys(CURRENCIES).map((ccy) => merchantAccountId(merchantId, ccy));
  const { rows } = await db.query<{ currency: string; balance: number }>(
    `SELECT currency, balance FROM accounts WHERE id = ANY($1) ORDER BY currency`,
    [ids],
  );
  return {
    object: "balance",
    merchant: merchantId,
    available: rows.map((r) => ({ currency: r.currency, amount: r.balance })),
  };
}
