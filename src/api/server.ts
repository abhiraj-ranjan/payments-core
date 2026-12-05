import Fastify, { type FastifyInstance, type FastifyReply, type FastifyRequest } from "fastify";
import type { AppContext } from "../context";
import { ApiError, RetryableError, invalid, notFound } from "../errors";
import { getEvent, serializeEvent } from "../events/events";
import { SimulatedCrash } from "../faults";
import { LostLockError, type ApiResponse } from "../idempotency/idempotency";
import { getAccount, verifyLedger } from "../ledger/ledger";
import { createMerchant, getMerchant, getMerchantBalance, serializeMerchant } from "../payments/merchants";
import {
  confirmPaymentIntent,
  createPaymentIntent,
  getPaymentIntent,
  serializePaymentIntent,
} from "../payments/paymentIntents";
import { createRefund, getRefund, serializeRefund } from "../payments/refunds";
import { createWebhookEndpoint, resendEvent } from "../webhooks/endpoints";

/**
 * HTTP layer. Kept thin on purpose: it parses the request, calls a service
 * function, and turns errors into the standard error shape. All the real
 * logic lives in the services, so it can be tested without HTTP too.
 */

type Params = { id: string };
type Body = Record<string, unknown>;

function idempotencyKey(req: FastifyRequest): string {
  const key = req.headers["idempotency-key"];
  if (typeof key !== "string" || key.length === 0) {
    throw new ApiError(
      400,
      "idempotency_error",
      "idempotency_key_missing",
      "This endpoint moves money, so it requires an Idempotency-Key header (for example a UUID).",
    );
  }
  return key;
}

function body(req: FastifyRequest): Body {
  const b = req.body;
  if (b === undefined || b === null) return {};
  if (typeof b !== "object" || Array.isArray(b)) throw invalid("body_invalid", "request body must be a JSON object");
  return b as Body;
}

function send(reply: FastifyReply, res: ApiResponse) {
  return reply.code(res.code).send(res.body);
}

export function buildServer(ctx: AppContext, opts: { logger?: boolean } = {}): FastifyInstance {
  const app = Fastify({ logger: opts.logger ?? false });

  app.setErrorHandler((err, req, reply) => {
    if (err instanceof ApiError) return reply.code(err.status).send(err.toBody());
    if (err instanceof LostLockError) {
      return reply.code(409).send(
        new ApiError(409, "idempotency_error", "idempotency_key_in_use", "Another request took over this idempotency key.").toBody(),
      );
    }
    if (err instanceof SimulatedCrash) {
      return reply.code(500).send(new ApiError(500, "api_error", "simulated_crash", err.message).toBody());
    }
    if (err instanceof RetryableError) {
      return reply.code(503).send(
        new ApiError(503, "api_error", "processor_unavailable", `${err.message}. Retry with the same Idempotency-Key.`).toBody(),
      );
    }
    const statusCode = (err as { statusCode?: number }).statusCode;
    if (statusCode && statusCode >= 400 && statusCode < 500) {
      return reply.code(statusCode).send(invalid("request_invalid", (err as Error).message).toBody());
    }
    req.log.error(err);
    return reply
      .code(500)
      .send(new ApiError(500, "api_error", "internal_error", "Something went wrong on our side. Retry with the same Idempotency-Key.").toBody());
  });

  app.setNotFoundHandler((req, reply) => {
    reply.code(404).send(invalid("route_not_found", `Unrecognized request URL (${req.method} ${req.url})`).toBody());
  });

  app.get("/health", async () => ({ ok: true }));

  // Merchants
  app.post("/v1/merchants", async (req) => createMerchant(ctx.pool, body(req)));
  app.get<{ Params: Params }>("/v1/merchants/:id", async (req) =>
    serializeMerchant(await getMerchant(ctx.pool, req.params.id)),
  );
  app.get<{ Params: Params }>("/v1/merchants/:id/balance", async (req) => getMerchantBalance(ctx.pool, req.params.id));

  // Payment intents
  app.post("/v1/payment_intents", async (req, reply) =>
    send(reply, await createPaymentIntent(ctx, idempotencyKey(req), body(req))),
  );
  app.get<{ Params: Params }>("/v1/payment_intents/:id", async (req) =>
    serializePaymentIntent(await getPaymentIntent(ctx.pool, req.params.id)),
  );
  app.post<{ Params: Params }>("/v1/payment_intents/:id/confirm", async (req, reply) =>
    send(reply, await confirmPaymentIntent(ctx, idempotencyKey(req), req.params.id, body(req))),
  );

  // Refunds
  app.post("/v1/refunds", async (req, reply) => send(reply, await createRefund(ctx, idempotencyKey(req), body(req))));
  app.get<{ Params: Params }>("/v1/refunds/:id", async (req) => serializeRefund(await getRefund(ctx.pool, req.params.id)));

  // Webhooks and events
  app.post("/v1/webhook_endpoints", async (req) => createWebhookEndpoint(ctx.pool, body(req)));
  app.get<{ Params: Params }>("/v1/events/:id", async (req) => {
    const event = await getEvent(ctx.pool, req.params.id);
    if (!event) throw notFound("event", req.params.id);
    return serializeEvent(event);
  });
  app.post<{ Params: Params }>("/v1/events/:id/resend", async (req) => resendEvent(ctx.pool, req.params.id));

  // Ledger (in a real system these would be internal/admin-only)
  app.get<{ Params: Params }>("/v1/ledger/accounts/:id", async (req) => {
    const acct = await getAccount(ctx.pool, req.params.id);
    if (!acct) throw notFound("ledger account", req.params.id);
    return { object: "ledger_account", ...acct };
  });
  app.get("/v1/ledger/verify", async () => verifyLedger(ctx.pool));

  return app;
}
