"""Transactional outbox.

Problem (the "dual write"): we must both update the database AND notify the
merchant over HTTP. Doing them separately means a crash in between either
loses the notification or announces something that never committed.

Solution: write the event (and one pending delivery per webhook endpoint) in
the SAME transaction as the state change. If the payment update commits, the
event is guaranteed to exist; if it rolls back, the event never existed. A
separate worker (webhooks/worker.py) does the HTTP sending later.
See https://microservices.io/patterns/data/transactional-outbox.html
"""

from __future__ import annotations

from typing import Any, Literal

from psycopg.types.json import Json

from ..db import Conn, Pool, execute, fetch_one
from ..ids import new_id

EventType = Literal[
    "payment_intent.created",
    "payment_intent.succeeded",
    "payment_intent.payment_failed",
    "refund.created",
    "charge.refunded",
]


async def record_event(conn: Conn, type: EventType, data: Any) -> str:
    event_id = new_id("evt")
    await execute(conn, "INSERT INTO events (id, type, data) VALUES (%s, %s, %s)", (event_id, type, Json(data)))
    await execute(
        conn,
        """INSERT INTO webhook_deliveries (event_id, endpoint_id, status)
           SELECT %s, id, 'pending' FROM webhook_endpoints WHERE enabled""",
        (event_id,),
    )
    return event_id


def serialize_event(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": e["id"],
        "object": "event",
        "type": e["type"],
        "created": int(e["created_at"].timestamp()),
        "data": {"object": e["data"]},
    }


async def get_event(db: Conn | Pool, event_id: str) -> dict[str, Any] | None:
    return await fetch_one(db, "SELECT id, type, data, created_at FROM events WHERE id = %s", (event_id,))
