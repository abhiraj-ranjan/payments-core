from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any


@dataclass(frozen=True)
class WebhookConfig:
    max_attempts: int = 8
    # Backoff for attempt n is a random delay in [0, min(max_delay, base_delay * 2^(n-1))].
    base_delay_ms: int = 1_000
    max_delay_ms: int = 60 * 60 * 1_000
    request_timeout_ms: int = 10_000
    # How long a worker owns a delivery it claimed before another worker may retry it.
    claim_ttl_ms: int = 30_000


@dataclass(frozen=True)
class Config:
    database_url: str
    port: int = 3000
    # A crashed request's lock on its idempotency key is taken over after this long.
    idempotency_lock_timeout_ms: int = 60_000
    webhook: WebhookConfig = field(default_factory=WebhookConfig)


def load_config(**overrides: Any) -> Config:
    base = Config(
        database_url=os.environ.get("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/payments"),
        port=int(os.environ.get("PORT", "3000")),
        idempotency_lock_timeout_ms=int(os.environ.get("IDEMPOTENCY_LOCK_TIMEOUT_MS", "60000")),
    )
    return replace(base, **overrides)
