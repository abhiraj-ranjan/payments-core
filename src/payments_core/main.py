"""Starts the API server and the webhook worker in one process.

  python -m payments_core.main

In production they would run as separate deployments so they scale
independently; nothing in the code requires them to share a process.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from .api.server import build_app
from .config import load_config
from .context import AppContext, create_context
from .webhooks.worker import WebhookWorker


def create_app() -> FastAPI:
    config = load_config()
    state: dict[str, AppContext] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Runs once when the server starts: open the pool, start the worker.
        ctx = await create_context(config, processor_latency_ms=20)
        state["ctx"] = ctx
        worker = WebhookWorker(ctx.pool, config.webhook)
        worker.start()
        try:
            yield
        finally:
            # Runs on shutdown (Ctrl+C).
            await worker.stop()
            await ctx.pool.close()

    return build_app(lambda: state["ctx"], lifespan=lifespan)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = load_config()
    uvicorn.run(create_app(), host="0.0.0.0", port=config.port, log_level="info")


if __name__ == "__main__":
    main()
