"""Background worker that delivers webhooks from the outbox.

Delivery guarantee: AT-LEAST-ONCE. If we deliver successfully and then crash
before recording it, the webhook is sent again. Exactly-once delivery over a
network is impossible, so receivers must de-duplicate by event id.

Lifecycle of a delivery row:
  pending --claim--> in_flight --2xx--> succeeded
                         |--error--> pending (retry later, with backoff)
                         '--error, out of attempts--> failed (dead letter)
  in_flight whose claim expired (the worker died) --> claimed again

Several workers can run at once: FOR UPDATE SKIP LOCKED lets each one claim
different rows without blocking the others.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import WebhookConfig
from ..db import Pool, execute, fetch_all
from ..events.events import serialize_event
from .signature import SIGNATURE_HEADER, signature_header

log = logging.getLogger(__name__)


def backoff_delay_ms(attempt: int, cfg: WebhookConfig, rand: Callable[[], float] = random.random) -> int:
    """Exponential backoff with "full jitter": wait a random time between 0 and
    min(max_delay, base * 2^(attempt-1)). The randomness spreads retries out, so
    thousands of failed deliveries don't all hit a recovering server at once.
    See https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/
    """
    cap = min(cfg.max_delay_ms, cfg.base_delay_ms * 2 ** max(0, attempt - 1))
    return int(rand() * cap)


@dataclass
class _Claimed:
    id: int
    attempts: int
    url: str
    secret: str
    event: dict[str, Any]


class WebhookWorker:
    def __init__(self, pool: Pool, cfg: WebhookConfig, client: httpx.AsyncClient | None = None) -> None:
        self._pool = pool
        self._cfg = cfg
        self._client = client or httpx.AsyncClient(timeout=cfg.request_timeout_ms / 1000)
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    async def run_once(self, limit: int = 25) -> int:
        """Claim and send up to `limit` due deliveries. Returns how many were attempted."""
        claimed = await self._claim(limit)
        await asyncio.gather(*(self._deliver(d) for d in claimed))
        return len(claimed)

    async def _claim(self, limit: int) -> list[_Claimed]:
        # One statement: pick due rows nobody else holds, mark them in_flight,
        # and count the attempt. The claim expires if this worker dies.
        rows = await fetch_all(
            self._pool,
            """UPDATE webhook_deliveries d
                  SET status = 'in_flight', attempts = d.attempts + 1, updated_at = now(),
                      claimed_until = now() + make_interval(secs => %s::float8 / 1000)
                WHERE d.id IN (
                  SELECT id FROM webhook_deliveries
                   WHERE (status = 'pending' AND next_attempt_at <= now())
                      OR (status = 'in_flight' AND claimed_until < now())
                   ORDER BY next_attempt_at
                   LIMIT %s
                   FOR UPDATE SKIP LOCKED)
               RETURNING d.id, d.attempts""",
            (self._cfg.claim_ttl_ms, limit),
        )
        if not rows:
            return []
        attempts = {r["id"]: r["attempts"] for r in rows}
        details = await fetch_all(
            self._pool,
            """SELECT d.id, w.url, w.secret, e.id AS event_id, e.type, e.data, e.created_at
                 FROM webhook_deliveries d
                 JOIN webhook_endpoints w ON w.id = d.endpoint_id
                 JOIN events e ON e.id = d.event_id
                WHERE d.id = ANY(%s)""",
            (list(attempts),),
        )
        return [
            _Claimed(
                id=r["id"],
                attempts=attempts[r["id"]],
                url=r["url"],
                secret=r["secret"],
                event={"id": r["event_id"], "type": r["type"], "data": r["data"], "created_at": r["created_at"]},
            )
            for r in details
        ]

    async def _deliver(self, d: _Claimed) -> None:
        payload = json.dumps(serialize_event(d.event))
        status: int | None = None
        error: str | None = None
        try:
            res = await self._client.post(
                d.url,
                content=payload,
                headers={
                    "content-type": "application/json",
                    "user-agent": "payments-core-webhooks/1.0",
                    SIGNATURE_HEADER: signature_header(payload, d.secret),
                },
            )
            status = res.status_code
            if not 200 <= status < 300:
                error = f"HTTP {status}"
        except httpx.HTTPError as err:
            error = f"{type(err).__name__}: {err}"

        # Only update the row if it is still our claim (same attempt number);
        # if our claim expired and another worker took it, leave it alone.
        if error is None:
            await execute(
                self._pool,
                """UPDATE webhook_deliveries
                      SET status = 'succeeded', last_status = %s, last_error = NULL, claimed_until = NULL, updated_at = now()
                    WHERE id = %s AND attempts = %s AND status = 'in_flight'""",
                (status, d.id, d.attempts),
            )
        elif d.attempts >= self._cfg.max_attempts:
            await execute(
                self._pool,
                """UPDATE webhook_deliveries
                      SET status = 'failed', last_status = %s, last_error = %s, claimed_until = NULL, updated_at = now()
                    WHERE id = %s AND attempts = %s AND status = 'in_flight'""",
                (status, error, d.id, d.attempts),
            )
        else:
            await execute(
                self._pool,
                """UPDATE webhook_deliveries
                      SET status = 'pending', last_status = %s, last_error = %s, claimed_until = NULL, updated_at = now(),
                          next_attempt_at = now() + make_interval(secs => %s::float8 / 1000)
                    WHERE id = %s AND attempts = %s AND status = 'in_flight'""",
                (status, error, backoff_delay_ms(d.attempts, self._cfg), d.id, d.attempts),
            )

    def start(self, poll_seconds: float = 0.5) -> None:
        """Poll for due deliveries in the background until stop() is called."""

        async def loop() -> None:
            while not self._stopping:
                try:
                    await self.run_once()
                except Exception:
                    log.exception("webhook worker error")
                await asyncio.sleep(poll_seconds)

        self._task = asyncio.create_task(loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            await self._task
        await self._client.aclose()
