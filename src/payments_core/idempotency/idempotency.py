"""Idempotency keys with atomic phases and recovery points.

Ported from the design in Brandur Leach's "Implementing Stripe-like
Idempotency Keys in Postgres" (https://brandur.org/idempotency-keys) and his
Ruby reference implementation, rocket-rides-atomic.

A request that has to talk to the outside world is split into phases:

  started --(atomic phase)--> phase_2 --(external call + atomic phase)--> finished

- An ATOMIC phase runs inside one database transaction, and moves the key's
  recovery_point forward IN THE SAME TRANSACTION. Either its writes and the
  new recovery point both commit, or neither does.
- An EXTERNAL call (the card processor) happens between atomic phases. It
  cannot be rolled back, so it must itself be idempotent; a retry after a
  crash repeats it safely.

If the process dies anywhere, a retry with the same key reloads the key,
sees the last committed recovery point, and continues from there.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Json

from ..db import Conn, Pool, execute, fetch_one, with_transaction
from ..errors import ApiError
from ..faults import SimulatedCrash

FINISHED = "finished"

KeyRow = dict[str, Any]


@dataclass(frozen=True)
class ApiResponse:
    code: int
    body: Any


@dataclass(frozen=True)
class MoveTo:
    """Phase outcome: advance to another recovery point (optionally saving ids)."""

    point: str
    payment_intent_id: str | None = None
    refund_id: str | None = None


@dataclass(frozen=True)
class Respond:
    """Phase outcome: the request is finished with this response."""

    code: int
    body: Any


PhaseOutcome = MoveTo | Respond


class LostLockError(Exception):
    """Another request took over our lock (fencing). Our writes are rolled back."""


class PhaseContext:
    def __init__(self, service: IdempotencyService, key: KeyRow, lock_token: str) -> None:
        self._service = service
        self._key = key
        self._lock_token = lock_token

    async def atomic(self, fn: Callable[[Conn], Awaitable[PhaseOutcome]]) -> KeyRow:
        """Run `fn` in a transaction and persist its outcome on the key atomically."""
        return await self._service._atomic_phase(self._key, self._lock_token, fn)


# A phase receives the current key row and returns the updated row. Inside, it
# normally does some work and then calls ctx.atomic(...).
Phase = Callable[[KeyRow, PhaseContext], Awaitable[KeyRow]]


class IdempotencyService:
    def __init__(self, pool: Pool, lock_timeout_ms: int) -> None:
        self._pool = pool
        self._lock_timeout_ms = lock_timeout_ms

    async def run(
        self, *, key: str, method: str, path: str, params: Any, phases: Mapping[str, Phase]
    ) -> ApiResponse:
        """Execute a request idempotently. `phases` maps each recovery point to the
        phase that runs from it; every request starts at "started"."""
        _validate_key(key)
        lock_token = str(uuid.uuid4())
        row = await self._acquire(key, method, path, params, lock_token)

        try:
            while row["recovery_point"] != FINISHED:
                phase = phases.get(row["recovery_point"])
                if phase is None:
                    raise RuntimeError(f'no phase for recovery point "{row["recovery_point"]}"')
                row = await phase(row, PhaseContext(self, row, lock_token))
            return ApiResponse(code=row["response_code"], body=row["response_body"])
        except SimulatedCrash:
            # A real crash runs no cleanup code, so neither do we: the lock stays
            # held until it times out. This is what the crash tests exercise.
            raise
        except BaseException:
            # Any other unexpected error: release the lock so the client can
            # retry straight away. The recovery point is unchanged, so the retry
            # resumes from the last completed phase.
            try:
                await execute(
                    self._pool,
                    "UPDATE idempotency_keys SET locked_at = NULL, lock_token = NULL WHERE id = %s AND lock_token = %s",
                    (row["id"], lock_token),
                )
            except Exception:
                pass
            raise

    async def _acquire(self, key: str, method: str, path: str, params: Any, lock_token: str) -> KeyRow:
        """Insert the key, or load and lock the existing one. Decides between:
        new request / replay saved response / reject (in use or reused)."""
        request_hash = compute_request_hash(method, path, params)

        async def tx(conn: Conn) -> KeyRow:
            # If two identical requests race here, the unique index makes the
            # second INSERT wait for the first to commit, then do nothing.
            inserted = await fetch_one(
                conn,
                """INSERT INTO idempotency_keys (key, request_method, request_path, request_hash, locked_at, lock_token)
                   VALUES (%s, %s, %s, %s, now(), %s)
                   ON CONFLICT (key) DO NOTHING
                   RETURNING *""",
                (key, method, path, request_hash, lock_token),
            )
            if inserted is not None:
                return inserted

            existing = await fetch_one(
                conn,
                """SELECT *, (locked_at IS NOT NULL
                              AND locked_at > now() - make_interval(secs => %s::float8 / 1000)) AS lock_active
                     FROM idempotency_keys WHERE key = %s FOR UPDATE""",
                (self._lock_timeout_ms, key),
            )
            assert existing is not None
            if existing["request_hash"] != request_hash:
                raise ApiError(
                    400, "idempotency_error", "idempotency_key_reused",
                    "This idempotency key was already used with a different request. "
                    "Use a new key for a new request.",
                )
            if existing["recovery_point"] == FINISHED:
                return existing  # replay the saved response
            if existing["lock_active"]:
                raise ApiError(
                    409, "idempotency_error", "idempotency_key_in_use",
                    "A request with this idempotency key is already in progress. Retry later.",
                )
            # The key is unfinished and unlocked (an earlier attempt failed or its
            # lock expired after a crash): take it over and resume.
            taken = await fetch_one(
                conn,
                """UPDATE idempotency_keys SET locked_at = now(), lock_token = %s, last_run_at = now()
                    WHERE id = %s RETURNING *""",
                (lock_token, existing["id"]),
            )
            assert taken is not None
            return taken

        return await with_transaction(self._pool, tx)

    async def _atomic_phase(
        self, key: KeyRow, lock_token: str, fn: Callable[[Conn], Awaitable[PhaseOutcome]]
    ) -> KeyRow:
        async def tx(conn: Conn) -> KeyRow:
            # Fencing check: lock the key row and make sure the lock is still ours.
            current = await fetch_one(
                conn, "SELECT lock_token FROM idempotency_keys WHERE id = %s FOR UPDATE", (key["id"],)
            )
            if current is None or current["lock_token"] != lock_token:
                raise LostLockError(f"lost the lock on idempotency key {key['key']}")
            outcome = await fn(conn)
            return await self._save_outcome(conn, key["id"], lock_token, outcome)

        try:
            return await with_transaction(self._pool, tx)
        except ApiError as err:
            # A 4xx raised inside the phase is the request's final answer: the
            # phase's writes are rolled back, and the error is saved on the key so
            # retries get the same error. 5xx errors are NOT saved, so a retry
            # can still succeed.
            if err.status >= 500:
                raise
            error_outcome = Respond(err.status, err.to_body())

            async def save_error(conn: Conn) -> KeyRow:
                return await self._save_outcome(conn, key["id"], lock_token, error_outcome)

            return await with_transaction(self._pool, save_error)

    async def _save_outcome(self, conn: Conn, key_id: int, lock_token: str, outcome: PhaseOutcome) -> KeyRow:
        """Persist the phase outcome, but only if we still hold the lock (fencing)."""
        if isinstance(outcome, Respond):
            row = await fetch_one(
                conn,
                """UPDATE idempotency_keys
                      SET recovery_point = %s, response_code = %s, response_body = %s,
                          locked_at = NULL, lock_token = NULL
                    WHERE id = %s AND lock_token = %s RETURNING *""",
                (FINISHED, outcome.code, Json(outcome.body), key_id, lock_token),
            )
        else:
            row = await fetch_one(
                conn,
                """UPDATE idempotency_keys
                      SET recovery_point = %s,
                          payment_intent_id = COALESCE(%s, payment_intent_id),
                          refund_id = COALESCE(%s, refund_id)
                    WHERE id = %s AND lock_token = %s RETURNING *""",
                (outcome.point, outcome.payment_intent_id, outcome.refund_id, key_id, lock_token),
            )
        if row is None:
            raise LostLockError(f"lost the lock on idempotency key {key_id}")
        return row


def _validate_key(key: str) -> None:
    if not key or len(key) > 255:
        raise ApiError(400, "idempotency_error", "idempotency_key_invalid", "Idempotency-Key must be 1-255 characters")


def canonical_json(value: Any) -> str:
    """JSON with object keys sorted, so {a,b} and {b,a} hash the same."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_request_hash(method: str, path: str, params: Any) -> str:
    """Hash of the request, so a key reused for a different request is detected."""
    return hashlib.sha256(f"{method}\n{path}\n{canonical_json(params)}".encode()).hexdigest()
