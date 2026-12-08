"""Load test: create + confirm N payments over real HTTP, C at a time.
Reports throughput and latency percentiles for the confirm call.

  python scripts/bench.py                                   # 2000 payments, 50 concurrent
  BENCH_PAYMENTS=1000 BENCH_CONCURRENCY=5 python scripts/bench.py

Uses the database from DATABASE_URL with "_bench" appended, recreated each run.
The server runs in this same process (uvicorn), like the TypeScript version.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg
import uvicorn
from psycopg import sql

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from payments_core.api.server import build_app  # noqa: E402
from payments_core.config import load_config  # noqa: E402
from payments_core.context import create_context  # noqa: E402
from payments_core.ledger.ledger import verify_ledger  # noqa: E402

N = int(os.environ.get("BENCH_PAYMENTS", "2000"))
C = int(os.environ.get("BENCH_CONCURRENCY", "50"))
LATENCY = int(os.environ.get("BENCH_PROCESSOR_LATENCY_MS", "0"))
PORT = int(os.environ.get("BENCH_PORT", "3999"))
SCHEMA = (Path(__file__).resolve().parents[1] / "db" / "schema.sql").read_text()


def recreate_database() -> str:
    base = urlparse(load_config().database_url)
    db_name = f"{base.path.lstrip('/')}_bench"
    with psycopg.connect(urlunparse(base._replace(path="/postgres")), autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    url = urlunparse(base._replace(path=f"/{db_name}"))
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA)
    return url


def percentile(sorted_values: list[float], p: float) -> float:
    return sorted_values[min(len(sorted_values) - 1, int(p / 100 * len(sorted_values)))]


async def main() -> None:
    url = recreate_database()
    config = load_config(database_url=url)
    ctx = await create_context(config, pool_size=40, processor_latency_ms=LATENCY)
    server = uvicorn.Server(uvicorn.Config(build_app(ctx), host="127.0.0.1", port=PORT, log_level="warning"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    base = f"http://127.0.0.1:{PORT}"
    limits = httpx.Limits(max_connections=C + 10, max_keepalive_connections=C + 10)
    async with httpx.AsyncClient(base_url=base, limits=limits, timeout=60, trust_env=False) as client:

        async def post(path: str, body: dict[str, Any], key: str | None = None) -> httpx.Response:
            return await client.post(path, json=body, headers={"idempotency-key": key} if key else {})

        # A few merchants, so not every payment hits the same merchant account.
        merchants = [(await post("/v1/merchants", {"name": f"Bench {i}"})).json()["id"] for i in range(10)]

        latencies: list[float] = []
        failures = 0
        next_index = 0

        async def worker() -> None:
            nonlocal next_index, failures
            while next_index < N:
                i = next_index
                next_index += 1
                created = await post(
                    "/v1/payment_intents",
                    {"amount": 1000 + i % 5000, "currency": "usd", "merchant": merchants[i % len(merchants)]},
                    str(uuid.uuid4()),
                )
                t0 = time.perf_counter()
                res = await post(
                    f"/v1/payment_intents/{created.json()['id']}/confirm", {"payment_method": "pm_card_visa"}, str(uuid.uuid4())
                )
                latencies.append((time.perf_counter() - t0) * 1000)
                if res.status_code != 200:
                    failures += 1

        started = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(C)))
        seconds = time.perf_counter() - started

    latencies.sort()
    audit = await verify_ledger(ctx.pool)
    print(f"""
payments:            {N} (concurrency {C}, simulated processor latency 0-{LATENCY} ms)
failures:            {failures}
total time:          {seconds:.1f} s
throughput:          {N / seconds:.0f} payments/s (each = create + confirm)
confirm latency:     p50 {percentile(latencies, 50):.1f} ms | p95 {percentile(latencies, 95):.1f} ms | p99 {percentile(latencies, 99):.1f} ms
ledger audit:        {"OK" if audit.ok else "FAILED " + "; ".join(audit.problems[:3])} ({audit.stats.get("entries")} entries)
""")

    server.should_exit = True
    await serve
    await ctx.pool.close()


if __name__ == "__main__":
    asyncio.run(main())
