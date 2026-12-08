"""Every error the API returns has the same shape:

    {"error": {"type": "...", "code": "...", "message": "...", "param": "..."}}

Clients branch on `type` and `code`, never on the message text.

Types:
  invalid_request_error  the client sent something wrong (4xx)
  idempotency_error      misuse of an idempotency key
  card_error             the card was declined
  api_error              our fault (5xx); safe to retry with the same key
"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        type: str,
        code: str,
        message: str,
        param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.type = type
        self.code = code
        self.message = message
        self.param = param

    def to_body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"type": self.type, "code": self.code, "message": self.message}
        if self.param:
            error["param"] = self.param
        return {"error": error}


def invalid(code: str, message: str, param: str | None = None) -> ApiError:
    return ApiError(400, "invalid_request_error", code, message, param)


def not_found(what: str, id: str) -> ApiError:
    return ApiError(404, "invalid_request_error", "resource_missing", f"No such {what}: '{id}'")


class RetryableError(Exception):
    """A transient failure that should be retried with the same idempotency key,
    for example a network error talking to the processor."""
