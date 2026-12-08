from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .db import Pool, create_pool
from .faults import Faults
from .idempotency.idempotency import IdempotencyService
from .processor.fake_processor import FakeProcessor


@dataclass
class AppContext:
    """Everything the services need, passed explicitly (no globals), so tests can swap parts."""

    config: Config
    pool: Pool
    faults: Faults
    processor: FakeProcessor
    idempotency: IdempotencyService


async def create_context(config: Config, *, pool_size: int = 20, processor_latency_ms: int = 0) -> AppContext:
    pool = await create_pool(config.database_url, pool_size)
    faults = Faults()
    return AppContext(
        config=config,
        pool=pool,
        faults=faults,
        processor=FakeProcessor(pool, faults, processor_latency_ms),
        idempotency=IdempotencyService(pool, config.idempotency_lock_timeout_ms),
    )
