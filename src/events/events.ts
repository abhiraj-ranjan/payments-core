import type { Client, Queryable } from "../db";
import { newId } from "../ids";

/**
 * Transactional outbox.
 *
 * Problem (the "dual write"): we must both update the database AND notify the
 * merchant over HTTP. Doing them separately means a crash in between either
 * loses the notification or announces something that never committed.
 *
 * Solution: write the event (and one pending delivery per webhook endpoint)
 * in the SAME transaction as the state change. If the payment update commits,
 * the event is guaranteed to exist; if it rolls back, the event never existed.
 * A separate worker (webhooks/worker.ts) does the HTTP sending later.
 * See https://microservices.io/patterns/data/transactional-outbox.html
 */

export type EventType =
  | "payment_intent.created"
  | "payment_intent.succeeded"
  | "payment_intent.payment_failed"
  | "refund.created"
  | "charge.refunded";

export async function recordEvent(client: Client, type: EventType, data: unknown): Promise<string> {
  const id = newId("evt");
  await client.query(`INSERT INTO events (id, type, data) VALUES ($1, $2, $3)`, [id, type, JSON.stringify(data)]);
  await client.query(
    `INSERT INTO webhook_deliveries (event_id, endpoint_id, status)
     SELECT $1, id, 'pending' FROM webhook_endpoints WHERE enabled`,
    [id],
  );
  return id;
}

export interface EventRow {
  id: string;
  type: string;
  data: unknown;
  created_at: Date;
}

export function serializeEvent(e: EventRow) {
  return {
    id: e.id,
    object: "event",
    type: e.type,
    created: Math.floor(new Date(e.created_at).getTime() / 1000),
    data: { object: e.data },
  };
}

export async function getEvent(db: Queryable, id: string): Promise<EventRow | undefined> {
  const { rows } = await db.query<EventRow>(`SELECT id, type, data, created_at FROM events WHERE id = $1`, [id]);
  return rows[0];
}
