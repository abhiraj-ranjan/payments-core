import { randomBytes } from "node:crypto";
import type { Queryable } from "../db";
import { invalid } from "../errors";
import { getEvent } from "../events/events";
import { notFound } from "../errors";
import { newId } from "../ids";

export interface WebhookEndpointRow {
  id: string;
  url: string;
  secret: string;
  enabled: boolean;
  created_at: Date;
}

export async function createWebhookEndpoint(db: Queryable, params: { url?: unknown }) {
  let url: URL;
  try {
    url = new URL(String(params.url));
  } catch {
    throw invalid("url_invalid", "url must be an absolute http(s) URL", "url");
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") {
    throw invalid("url_invalid", "url must be an absolute http(s) URL", "url");
  }
  const secret = `whsec_${randomBytes(24).toString("base64url")}`;
  const { rows } = await db.query<WebhookEndpointRow>(
    `INSERT INTO webhook_endpoints (id, url, secret) VALUES ($1, $2, $3) RETURNING *`,
    [newId("we"), url.toString(), secret],
  );
  const ep = rows[0]!;
  // The secret is shown once, at creation, like Stripe does.
  return { id: ep.id, object: "webhook_endpoint", url: ep.url, secret: ep.secret, enabled: ep.enabled };
}

/** Queue the event again for every enabled endpoint (manual replay). */
export async function resendEvent(db: Queryable, eventId: string) {
  const event = await getEvent(db, eventId);
  if (!event) throw notFound("event", eventId);
  const { rowCount } = await db.query(
    `INSERT INTO webhook_deliveries (event_id, endpoint_id, status)
     SELECT $1, id, 'pending' FROM webhook_endpoints WHERE enabled`,
    [eventId],
  );
  return { object: "event_resend", event: eventId, deliveries_queued: rowCount ?? 0 };
}
