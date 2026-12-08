from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import urlparse

from ..db import Conn, Pool, execute, fetch_one
from ..errors import invalid, not_found
from ..events.events import get_event
from ..ids import new_id


async def create_webhook_endpoint(db: Conn | Pool, params: dict[str, Any]) -> dict[str, Any]:
    url = params.get("url")
    parsed = urlparse(url) if isinstance(url, str) else None
    if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise invalid("url_invalid", "url must be an absolute http(s) URL", "url")
    secret = f"whsec_{secrets.token_urlsafe(24)}"
    row = await fetch_one(
        db,
        "INSERT INTO webhook_endpoints (id, url, secret) VALUES (%s, %s, %s) RETURNING *",
        (new_id("we"), url, secret),
    )
    assert row is not None
    # The secret is shown once, at creation, like Stripe does.
    return {"id": row["id"], "object": "webhook_endpoint", "url": row["url"], "secret": row["secret"], "enabled": row["enabled"]}


async def resend_event(db: Conn | Pool, event_id: str) -> dict[str, Any]:
    """Queue the event again for every enabled endpoint (manual replay)."""
    if await get_event(db, event_id) is None:
        raise not_found("event", event_id)
    queued = await execute(
        db,
        """INSERT INTO webhook_deliveries (event_id, endpoint_id, status)
           SELECT %s, id, 'pending' FROM webhook_endpoints WHERE enabled""",
        (event_id,),
    )
    return {"object": "event_resend", "event": event_id, "deliveries_queued": queued}
