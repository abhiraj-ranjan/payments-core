from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from psycopg import AsyncConnection, errors
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

T = TypeVar("T")

# A connection whose rows come back as dicts: row["balance"].
Conn = AsyncConnection[DictRow]
Pool = AsyncConnectionPool[Conn]


async def create_pool(conninfo: str, max_size: int = 20) -> Pool:
    """Open a connection pool. BIGINT columns come back as Python int, which
    has no size limit, so there is no 2^53 precision problem as in JavaScript."""
    pool: Pool = AsyncConnectionPool(
        conninfo,
        min_size=1,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        connection_class=AsyncConnection[DictRow],
        open=False,
    )
    await pool.open(wait=True)
    return pool


# Deadlock and serialization failures abort the transaction before anything
# is committed, so the whole transaction can safely be retried.
_RETRYABLE = (errors.DeadlockDetected, errors.SerializationFailure)


async def with_transaction(pool: Pool, fn: Callable[[Conn], Awaitable[T]]) -> T:
    """Run `fn` inside BEGIN/COMMIT. Rolls back on any error, and retries a few
    times if Postgres aborted the transaction because of a deadlock."""
    attempt = 0
    while True:
        attempt += 1
        try:
            async with pool.connection() as conn:
                async with conn.transaction():
                    return await fn(conn)
        except _RETRYABLE:
            if attempt >= 5:
                raise


async def fetch_one(conn: Conn | Pool, sql: str, params: Any = None) -> dict[str, Any] | None:
    """Run a query and return the first row (or None). Accepts a connection
    inside a transaction, or the pool for a one-off autocommitted query."""
    if isinstance(conn, AsyncConnectionPool):
        async with conn.connection() as c:
            cur = await c.execute(sql, params)
            return await cur.fetchone() if cur.description else None
    cur = await conn.execute(sql, params)
    return await cur.fetchone() if cur.description else None


async def fetch_all(conn: Conn | Pool, sql: str, params: Any = None) -> list[dict[str, Any]]:
    if isinstance(conn, AsyncConnectionPool):
        async with conn.connection() as c:
            cur = await c.execute(sql, params)
            return await cur.fetchall()
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


async def execute(conn: Conn | Pool, sql: str, params: Any = None) -> int:
    """Run a statement and return the number of affected rows."""
    if isinstance(conn, AsyncConnectionPool):
        async with conn.connection() as c:
            cur = await c.execute(sql, params)
            return cur.rowcount
    cur = await conn.execute(sql, params)
    return cur.rowcount
