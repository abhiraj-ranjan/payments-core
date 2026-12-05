/**
 * A tiny "merchant server" for trying webhooks locally. It verifies each
 * webhook's signature and prints the event.
 *
 *   WEBHOOK_SECRET=whsec_... npm run receiver     # listens on :4000
 *
 * Register it first:
 *   curl -X POST localhost:3000/v1/webhook_endpoints \
 *     -H 'content-type: application/json' -d '{"url":"http://localhost:4000/webhooks"}'
 * and copy the "secret" from the response into WEBHOOK_SECRET.
 *
 * Set FAIL_FIRST=2 to answer 500 to the first 2 deliveries and watch the retries.
 */
import { createServer } from "node:http";
import { SIGNATURE_HEADER, verifyWebhookSignature } from "../src/webhooks/signature";

const secret = process.env.WEBHOOK_SECRET;
if (!secret) {
  console.error("Set WEBHOOK_SECRET to the secret returned when you created the webhook endpoint.");
  process.exit(1);
}
let failFirst = Number(process.env.FAIL_FIRST ?? 0);
const seen = new Set<string>();
const port = Number(process.env.RECEIVER_PORT ?? 4000);

createServer((req, res) => {
  let body = "";
  req.on("data", (chunk) => (body += chunk));
  req.on("end", () => {
    try {
      verifyWebhookSignature(body, req.headers[SIGNATURE_HEADER] as string | undefined, secret);
    } catch (err) {
      console.log(`REJECTED: ${(err as Error).message}`);
      res.statusCode = 400;
      return res.end();
    }
    const event = JSON.parse(body);
    if (failFirst > 0) {
      failFirst--;
      console.log(`(pretending to be down) 500 for ${event.id} ${event.type}`);
      res.statusCode = 500;
      return res.end();
    }
    // At-least-once delivery: the same event may arrive twice. De-duplicate by id.
    const duplicate = seen.has(event.id);
    seen.add(event.id);
    console.log(`${duplicate ? "DUPLICATE (ignored)" : "OK"} ${event.id} ${event.type} ${event.data.object.id}`);
    res.statusCode = 200;
    res.end();
  });
}).listen(port, () => console.log(`webhook receiver listening on http://localhost:${port}/webhooks`));
