"""Test helpers.

Every test file gets its own brand-new database, created from db/schema.sql
and dropped at the end. Tests run against REAL Postgres: locks, constraints and
triggers are exactly what we are testing, and a mock would hide the bugs that
matter.
"""

from __future__ import annotations

import asyncio
import os
import random
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse, urlunparse

import httpx
import psycopg

from payments_core.api.server import build_app
from payments_core.config import load_config
from payments_core.context import AppContext, create_context
from payments_core.ledger.ledger import verify_ledger

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL", "postgresql://postgres@127.0.0.1:5432/postgres")
SCHEMA = (Path(__file__).resolve().parents[1] / "db" / "schema.sql").read_text()

T = TypeVar("T")


@dataclass
class Res:
    status: int
    body: Any


class TestEnv:
    __test__ = False  # not a test class, despite the name

    def __init__(self, ctx: AppContext, client: httpx.AsyncClient, db_name: str) -> None:
        self.ctx = ctx
        self.client = client
        self.db_name = db_name

    async def post(self, path: str, body: Any = None, idempotency_key: str | None = None) -> Res:
        headers = {"idempotency-key": idempotency_key} if idempotency_key else {}
        r = await self.client.post(path, json=body if body is not None else {}, headers=headers)
        return Res(r.status_code, r.json())

    async def get(self, path: str) -> Res:
        r = await self.client.get(path)
        return Res(r.status_code, r.json())

    async def merchant(self) -> str:
        res = await self.post("/v1/merchants", {"name": "Test merchant"})
        assert res.status == 200
        return str(res.body["id"])

    async def paid_intent(self, amount: int, currency: str = "usd", merchant_id: str | None = None) -> dict[str, Any]:
        """Create and successfully confirm a payment; returns the payment intent body."""
        merchant = merchant_id or await self.merchant()
        created = await self.post(
            "/v1/payment_intents", {"amount": amount, "currency": currency, "merchant": merchant}, str(uuid.uuid4())
        )
        assert created.status == 200, created.body
        confirmed = await self.post(
            f"/v1/payment_intents/{created.body['id']}/confirm", {"payment_method": "pm_card_visa"}, str(uuid.uuid4())
        )
        assert confirmed.status == 200, confirmed.body
        return dict(confirmed.body)

    async def scalar(self, sql: str, params: Any = None) -> Any:
        async with self.ctx.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
            return None if row is None else next(iter(row.values()))

    async def rows(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        async with self.ctx.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchall() if cur.description else []

    async def assert_ledger_ok(self) -> None:
        result = await verify_ledger(self.ctx.pool)
        assert result.problems == [], f"ledger verification failed: {result.problems}"


def _db_url(db_name: str) -> str:
    return urlunparse(urlparse(ADMIN_URL)._replace(path=f"/{db_name}"))


async def create_test_env(**config_overrides: Any) -> TestEnv:
    db_name = f"test_{secrets.token_hex(6)}"
    async with await psycopg.AsyncConnection.connect(ADMIN_URL, autocommit=True) as admin:
        await admin.execute(f"CREATE DATABASE {db_name}")  # type: ignore[arg-type]
    async with await psycopg.AsyncConnection.connect(_db_url(db_name), autocommit=True) as setup:
        await setup.execute(SCHEMA)  # type: ignore[arg-type]

    config = load_config(database_url=_db_url(db_name), **{"idempotency_lock_timeout_ms": 300, **config_overrides})
    ctx = await create_context(config, pool_size=40)
    app = build_app(ctx)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return TestEnv(ctx, client, db_name)


async def close_test_env(env: TestEnv) -> None:
    await env.client.aclose()
    await env.ctx.pool.close()
    async with await psycopg.AsyncConnection.connect(ADMIN_URL, autocommit=True) as admin:
        await admin.execute(f"DROP DATABASE IF EXISTS {env.db_name} WITH (FORCE)")  # type: ignore[arg-type]


async def run_with_concurrency(tasks: list[Callable[[], Awaitable[T]]], limit: int) -> list[T]:
    """Run `tasks` with at most `limit` in flight at once."""
    semaphore = asyncio.Semaphore(limit)

    async def run(task: Callable[[], Awaitable[T]]) -> T:
        async with semaphore:
            return await task()

    return await asyncio.gather(*(run(t) for t in tasks))


async def post_until_final(env: TestEnv, path: str, body: Any, key: str, max_tries: int = 200) -> Res:
    """Behave like a well-written client: keep retrying with the SAME idempotency
    key on 5xx and 409 (in progress) until a final answer comes back."""
    for _ in range(max_tries):
        res = await env.post(path, body, key)
        in_progress = res.status == 409 and res.body.get("error", {}).get("code") == "idempotency_key_in_use"
        if not (res.status >= 500 or in_progress):
            return res
        await asyncio.sleep(0.01 + random.random() * 0.04)
    raise AssertionError(f"no final answer for {path} after {max_tries} tries")
