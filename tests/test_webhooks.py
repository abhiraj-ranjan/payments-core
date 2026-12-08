from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from payments_core.config import WebhookConfig
from payments_core.db import Conn, with_transaction
from payments_core.events.events import record_event
from payments_core.webhooks.signature import (
    SIGNATURE_HEADER,
    SignatureVerificationError,
    signature_header,
    verify_webhook_signature,
)
from payments_core.webhooks.worker import WebhookWorker, backoff_delay_ms

from .helpers import TestEnv

WEBHOOK_CFG = WebhookConfig(max_attempts=4, base_delay_ms=10, max_delay_ms=40, request_timeout_ms=2_000, claim_ttl_ms=5_000)

# ----------------------------------------------------------------------------
# Signatures and backoff: pure functions, no database
# ----------------------------------------------------------------------------

SECRET = "whsec_test"
PAYLOAD = json.dumps({"id": "evt_1", "type": "payment_intent.succeeded"})


def test_accepts_a_valid_signature() -> None:
    verify_webhook_signature(PAYLOAD, signature_header(PAYLOAD, SECRET), SECRET)


def test_rejects_tampered_body_wrong_secret_old_timestamp_and_malformed_header() -> None:
    header = signature_header(PAYLOAD, SECRET)
    with pytest.raises(SignatureVerificationError):
        verify_webhook_signature(PAYLOAD.replace("evt_1", "evt_2"), header, SECRET)
    with pytest.raises(SignatureVerificationError):
        verify_webhook_signature(PAYLOAD, header, "whsec_wrong")
    old = signature_header(PAYLOAD, SECRET, int(time.time()) - 3_600)
    with pytest.raises(SignatureVerificationError, match="tolerance"):
        verify_webhook_signature(PAYLOAD, old, SECRET)
    with pytest.raises(SignatureVerificationError, match="malformed"):
        verify_webhook_signature(PAYLOAD, "garbage", SECRET)
    with pytest.raises(SignatureVerificationError, match="missing"):
        verify_webhook_signature(PAYLOAD, None, SECRET)


def test_backoff_grows_exponentially_is_capped_and_jittered() -> None:
    cfg = WebhookConfig()  # base 1s, cap 1h
    assert backoff_delay_ms(1, cfg, lambda: 0.999999) == 999
    assert backoff_delay_ms(4, cfg, lambda: 0.999999) == 7_999
    assert backoff_delay_ms(30, cfg, lambda: 0.999999) == 3_599_996  # capped at 1 hour
    assert backoff_delay_ms(4, cfg, lambda: 0) == 0
    samples = {backoff_delay_ms(5, cfg) for _ in range(50)}
    assert len(samples) > 40, "jitter spreads retries out"


# ----------------------------------------------------------------------------
# Delivery: a real HTTP server plays the merchant's webhook receiver
# ----------------------------------------------------------------------------


class Receiver:
    """A tiny HTTP server in a background thread that records what it receives."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.respond_with: Callable[[], int] = lambda: 200
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
                receiver.received.append({"body": body, "signature": self.headers.get(SIGNATURE_HEADER)})
                self.send_response(receiver.respond_with())
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/webhooks"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self) -> None:
        self.received = []
        self.respond_with = lambda: 200


@pytest.fixture(scope="module")
def receiver() -> Iterator[Receiver]:
    r = Receiver()
    yield r
    r.server.shutdown()
    r.server.server_close()


@pytest.fixture(scope="module")
async def endpoint(env: TestEnv, receiver: Receiver) -> dict[str, Any]:
    res = await env.post("/v1/webhook_endpoints", {"url": receiver.url})
    assert res.status == 200
    assert res.body["secret"].startswith("whsec_")
    return dict(res.body)


@pytest.fixture(autouse=True)
async def _fresh_queue(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """Each delivery test starts with an empty queue and a healthy receiver."""
    if "endpoint" in request.fixturenames:
        env: TestEnv = request.getfixturevalue("env")
        request.getfixturevalue("receiver").reset()
        await env.rows("UPDATE webhook_deliveries SET status = 'succeeded' WHERE status IN ('pending', 'in_flight')")
    yield


async def drain(env: TestEnv, worker: WebhookWorker | None = None, timeout: float = 5.0) -> None:
    """Run the worker until nothing is pending (or the time runs out)."""
    w = worker or WebhookWorker(env.ctx.pool, WEBHOOK_CFG)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await w.run_once()
            pending = await env.scalar("SELECT count(*) FROM webhook_deliveries WHERE status IN ('pending', 'in_flight')")
            if pending == 0:
                return
            await asyncio.sleep(0.015)
        raise AssertionError("deliveries still pending")
    finally:
        await w.stop()  # closes the worker's HTTP client


async def create_intent(env: TestEnv, merchant: str) -> dict[str, Any]:
    res = await env.post(
        "/v1/payment_intents", {"amount": 1000, "currency": "usd", "merchant": merchant}, str(uuid.uuid4())
    )
    return dict(res.body)


async def test_delivers_signed_events_verifiable_with_the_endpoint_secret(
    env: TestEnv, receiver: Receiver, endpoint: dict[str, Any]
) -> None:
    pi = await env.paid_intent(1000)
    await drain(env)
    events = []
    for r in receiver.received:
        verify_webhook_signature(r["body"], r["signature"], endpoint["secret"])  # raises if invalid
        events.append(json.loads(r["body"]))
    for_pi = sorted(e["type"] for e in events if e["data"]["object"]["id"] == pi["id"])
    assert for_pi == ["payment_intent.created", "payment_intent.succeeded"]
    assert all(e["id"].startswith("evt_") for e in events)


async def test_retries_with_backoff_fails_twice_then_succeeds_on_attempt_3(
    env: TestEnv, receiver: Receiver, endpoint: dict[str, Any]
) -> None:
    calls = {"n": 0}

    def flaky() -> int:
        calls["n"] += 1
        return 500 if calls["n"] <= 2 else 200

    receiver.respond_with = flaky
    await create_intent(env, await env.merchant())
    await drain(env)
    row = (await env.rows("SELECT status, attempts, last_status FROM webhook_deliveries ORDER BY id DESC LIMIT 1"))[0]
    assert row == {"status": "succeeded", "attempts": 3, "last_status": 200}
    assert len(receiver.received) == 3


async def test_dead_letter_after_max_attempts_then_manual_resend_delivers(
    env: TestEnv, receiver: Receiver, endpoint: dict[str, Any]
) -> None:
    receiver.respond_with = lambda: 500
    created = await create_intent(env, await env.merchant())
    await drain(env)
    row = (
        await env.rows(
            """SELECT d.status, d.attempts, d.last_status, d.event_id FROM webhook_deliveries d
                 JOIN events e ON e.id = d.event_id WHERE e.data->>'id' = %s""",
            (created["id"],),
        )
    )[0]
    assert row["status"] == "failed"
    assert row["attempts"] == WEBHOOK_CFG.max_attempts
    assert row["last_status"] == 500

    # The merchant fixes their server and asks for a resend.
    receiver.reset()
    resend = await env.post(f"/v1/events/{row['event_id']}/resend")
    assert resend.body["deliveries_queued"] == 1
    await drain(env)
    assert len(receiver.received) == 1
    assert json.loads(receiver.received[0]["body"])["id"] == row["event_id"]


async def test_outbox_if_the_transaction_rolls_back_the_event_never_exists(env: TestEnv, endpoint: dict[str, Any]) -> None:
    before = await env.scalar("SELECT count(*) FROM events")

    async def fails(conn: Conn) -> None:
        await record_event(conn, "payment_intent.succeeded", {"id": "pi_rolled_back"})
        raise RuntimeError("something failed after the event was written")

    with pytest.raises(RuntimeError):
        await with_transaction(env.ctx.pool, fails)
    assert await env.scalar("SELECT count(*) FROM events") == before
    assert await env.scalar(
        """SELECT count(*) FROM webhook_deliveries d JOIN events e ON e.id = d.event_id
            WHERE e.data->>'id' = 'pi_rolled_back'"""
    ) == 0


async def test_two_workers_in_parallel_deliver_each_webhook_exactly_once(
    env: TestEnv, receiver: Receiver, endpoint: dict[str, Any]
) -> None:
    merchant = await env.merchant()
    for _ in range(40):
        await create_intent(env, merchant)
    w1 = WebhookWorker(env.ctx.pool, WEBHOOK_CFG)
    w2 = WebhookWorker(env.ctx.pool, WEBHOOK_CFG)
    await asyncio.gather(drain(env, w1), drain(env, w2))
    # 40 payment_intent.created events, each received exactly once.
    ids = [json.loads(r["body"])["id"] for r in receiver.received]
    assert len(ids) == 40
    assert len(set(ids)) == 40, "no event delivered twice"


async def test_reclaims_deliveries_from_a_worker_that_died_mid_delivery(
    env: TestEnv, receiver: Receiver, endpoint: dict[str, Any]
) -> None:
    await create_intent(env, await env.merchant())
    # A worker claimed it and then died: in_flight, claim already expired.
    await env.rows(
        """UPDATE webhook_deliveries SET status = 'in_flight', attempts = attempts + 1,
                  claimed_until = now() - interval '1 second'
            WHERE status = 'pending'"""
    )
    await drain(env)
    assert len(receiver.received) == 1
    row = (await env.rows("SELECT status, attempts FROM webhook_deliveries ORDER BY id DESC LIMIT 1"))[0]
    assert row == {"status": "succeeded", "attempts": 2}
