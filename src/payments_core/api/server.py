"""HTTP layer. Kept thin on purpose: it parses the request, calls a service
function, and turns errors into the standard error shape. All the real logic
lives in the services, so it can be tested without HTTP too.

Request bodies are read as plain JSON objects rather than Pydantic models.
That is deliberate: validation errors on money-moving endpoints must happen
inside the idempotency phase, so the 4xx is saved on the key and replayed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..context import AppContext
from ..errors import ApiError, RetryableError, invalid, not_found
from ..events.events import get_event, serialize_event
from ..faults import SimulatedCrash
from ..idempotency.idempotency import ApiResponse, LostLockError
from ..ledger.ledger import get_account, verify_ledger
from ..payments.merchants import create_merchant, get_merchant, get_merchant_balance, serialize_merchant
from ..payments.payment_intents import (
    confirm_payment_intent,
    create_payment_intent,
    get_payment_intent,
    serialize_payment_intent,
)
from ..payments.refunds import create_refund, get_refund, serialize_refund
from ..webhooks.endpoints import create_webhook_endpoint, resend_event

log = logging.getLogger(__name__)


def _error(err: ApiError) -> JSONResponse:
    return JSONResponse(status_code=err.status, content=err.to_body())


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if not key:
        raise ApiError(
            400, "idempotency_error", "idempotency_key_missing",
            "This endpoint moves money, so it requires an Idempotency-Key header (for example a UUID).",
        )
    return key


async def _body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as err:
        raise invalid("invalid_json", f"request body is not valid JSON: {err.msg}") from err
    if not isinstance(data, dict):
        raise invalid("body_invalid", "request body must be a JSON object")
    return data


def _send(res: ApiResponse) -> JSONResponse:
    return JSONResponse(status_code=res.code, content=res.body)


def build_app(ctx: AppContext | Callable[[], AppContext], **fastapi_kwargs: Any) -> FastAPI:
    """`ctx` is either the context itself (tests) or a function returning it
    (main.py, where the context is created when the server starts up)."""
    app = FastAPI(title="payments-core", **fastapi_kwargs)

    def c() -> AppContext:
        return ctx if isinstance(ctx, AppContext) else ctx()

    @app.exception_handler(ApiError)
    async def on_api_error(_: Request, err: ApiError) -> JSONResponse:
        return _error(err)

    @app.exception_handler(LostLockError)
    async def on_lost_lock(_: Request, err: LostLockError) -> JSONResponse:
        return _error(ApiError(409, "idempotency_error", "idempotency_key_in_use", "Another request took over this idempotency key."))

    @app.exception_handler(SimulatedCrash)
    async def on_crash(_: Request, err: SimulatedCrash) -> JSONResponse:
        return _error(ApiError(500, "api_error", "simulated_crash", str(err)))

    @app.exception_handler(RetryableError)
    async def on_retryable(_: Request, err: RetryableError) -> JSONResponse:
        return _error(ApiError(503, "api_error", "processor_unavailable", f"{err}. Retry with the same Idempotency-Key."))

    @app.exception_handler(Exception)
    async def on_unexpected(_: Request, err: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=err)
        return _error(ApiError(500, "api_error", "internal_error", "Something went wrong on our side. Retry with the same Idempotency-Key."))

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    # Merchants
    @app.post("/v1/merchants")
    async def post_merchant(request: Request) -> dict[str, Any]:
        return await create_merchant(c().pool, await _body(request))

    @app.get("/v1/merchants/{merchant_id}")
    async def read_merchant(merchant_id: str) -> dict[str, Any]:
        return serialize_merchant(await get_merchant(c().pool, merchant_id))

    @app.get("/v1/merchants/{merchant_id}/balance")
    async def read_balance(merchant_id: str) -> dict[str, Any]:
        return await get_merchant_balance(c().pool, merchant_id)

    # Payment intents
    @app.post("/v1/payment_intents")
    async def post_payment_intent(request: Request) -> JSONResponse:
        return _send(await create_payment_intent(c(), _idempotency_key(request), await _body(request)))

    @app.get("/v1/payment_intents/{intent_id}")
    async def read_payment_intent(intent_id: str) -> dict[str, Any]:
        return serialize_payment_intent(await get_payment_intent(c().pool, intent_id))

    @app.post("/v1/payment_intents/{intent_id}/confirm")
    async def post_confirm(intent_id: str, request: Request) -> JSONResponse:
        return _send(await confirm_payment_intent(c(), _idempotency_key(request), intent_id, await _body(request)))

    # Refunds
    @app.post("/v1/refunds")
    async def post_refund(request: Request) -> JSONResponse:
        return _send(await create_refund(c(), _idempotency_key(request), await _body(request)))

    @app.get("/v1/refunds/{refund_id}")
    async def read_refund(refund_id: str) -> dict[str, Any]:
        return serialize_refund(await get_refund(c().pool, refund_id))

    # Webhooks and events
    @app.post("/v1/webhook_endpoints")
    async def post_webhook_endpoint(request: Request) -> dict[str, Any]:
        return await create_webhook_endpoint(c().pool, await _body(request))

    @app.get("/v1/events/{event_id}")
    async def read_event(event_id: str) -> dict[str, Any]:
        event = await get_event(c().pool, event_id)
        if event is None:
            raise not_found("event", event_id)
        return serialize_event(event)

    @app.post("/v1/events/{event_id}/resend")
    async def post_resend(event_id: str) -> dict[str, Any]:
        return await resend_event(c().pool, event_id)

    # Ledger (in a real system these would be internal/admin-only)
    @app.get("/v1/ledger/accounts/{account_id}")
    async def read_account(account_id: str) -> dict[str, Any]:
        account = await get_account(c().pool, account_id)
        if account is None:
            raise not_found("ledger account", account_id)
        return {"object": "ledger_account", **account}

    @app.get("/v1/ledger/verify")
    async def read_verify() -> dict[str, Any]:
        result = await verify_ledger(c().pool)
        return {"ok": result.ok, "problems": result.problems, "stats": result.stats}

    return app
