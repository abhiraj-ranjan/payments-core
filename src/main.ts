import { buildServer } from "./api/server";
import { createContext } from "./app";
import { loadConfig } from "./config";
import { WebhookWorker } from "./webhooks/worker";

/**
 * Starts the API server and the webhook worker in one process. In
 * production they would run as separate deployments so they scale
 * independently; nothing in the code requires them to share a process.
 */
async function main() {
  const config = loadConfig();
  const ctx = createContext(config, { processorLatencyMs: 20 });
  const server = buildServer(ctx, { logger: true });
  const worker = new WebhookWorker(ctx.pool, config.webhook);

  worker.start();
  await server.listen({ port: config.port, host: "0.0.0.0" });

  const shutdown = async () => {
    server.log.info("shutting down");
    await server.close();
    await worker.stop();
    await ctx.pool.end();
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
