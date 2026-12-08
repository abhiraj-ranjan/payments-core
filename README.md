# payments-core (Python)

A small payments backend: **an idempotent payments API on top of a double-entry ledger, with signed webhooks**. It is built to stay correct when networks fail, requests race each other, and servers crash halfway through.

- **Double-entry ledger.** Every movement of money balances. The database itself rejects unbalanced transactions, negative balances, and edits to history.
- **Idempotency keys with crash recovery.** Retrying a request is always safe. A crash between "the card was charged" and "we saved that" is recovered without charging twice.
- **Payment state machine.** Create → confirm → succeeded / declined, plus partial and full refunds with exact fee rounding.
- **Transactional outbox + webhooks.** HMAC-signed, retried with exponential backoff and jitter, dead-lettered, replayable.
- **Proven with fault injection.** 57 tests, including a chaos test that runs hundreds of payments while crashes and network failures fire at random, then checks our records against the card processor's to the last cent.

**Stack:** Python 3.11+, FastAPI, PostgreSQL 16, psycopg 3 (async), httpx, pytest, mypy (strict). No ORM: the SQL is the point.

---

## Contents

1. [Quick start (macOS)](#1-quick-start-macos)
2. [Try it by hand](#2-try-it-by-hand)
3. [Commands and configuration](#3-commands-and-configuration)
4. [Project structure](#4-project-structure)
5. [Design](#5-design)
6. [Testing: what is proven, and how](#6-testing-what-is-proven-and-how)
7. [Performance](#7-performance)
8. [Limitations and what production would add](#8-limitations-and-what-production-would-add)
9. [Extend it yourself](#9-extend-it-yourself)
10. [References](#10-references)

To rebuild this project yourself step by step, see **[docs/REPLICATE.md](docs/REPLICATE.md)**.

---

## 1. Quick start (macOS)

**You need:** Python 3.11 or newer, and PostgreSQL 16 running locally.

### Step 1: Postgres

If you already installed it with Homebrew (`brew install postgresql@16`, `createuser -s postgres`, `max_connections = 300`), just make sure it's running:

```bash
brew services start postgresql@16
psql -U postgres -d postgres -c "select 1;"
```

Setting it up for the first time:

```bash
brew install postgresql@16
brew services start postgresql@16
echo 'export PATH="$(brew --prefix postgresql@16)/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
createuser -s postgres
psql -U postgres -d postgres -c "ALTER SYSTEM SET max_connections = 300;"
brew services restart postgresql@16
```

(With Docker instead: `docker compose up -d` uses the included `docker-compose.yml`.)

### Step 2: Python

```bash
python3 --version
```

It must be **3.11 or newer**. If it's older, run `brew install python@3.12` and use `python3.12` in place of `python3` below.

> If your prompt starts with `(base)`, conda is active. That's fine: the project uses its own virtual environment (`.venv`), separate from conda.

### Step 3: Install, test, run

From the `payments-core-py` folder:

```bash
make install     # creates .venv and installs everything (about 1 minute)
make db          # creates the "payments" database and loads the schema
make test        # runs all tests: should end with "57 passed"
make run         # starts the API on http://localhost:3000
```

Without `make`, the same steps are:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python scripts/setup_db.py
pytest
python -m payments_core.main
```

### Step 4: VS Code

Open the `payments-core-py` folder in VS Code. The included `.vscode/settings.json` points VS Code at `.venv`, and the Testing panel (flask icon in the left bar) finds all tests, so you can run or debug any single test with one click. Install the recommended Python extensions when VS Code offers them.

If VS Code doesn't pick up `.venv`: press `Cmd+Shift+P` → **Python: Select Interpreter** → choose `./.venv/bin/python`.

### Troubleshooting

| Problem | Fix |
|---|---|
| `connection refused` / `Connection to server ... failed` | Postgres isn't running: `brew services start postgresql@16` |
| `role "postgres" does not exist` | Run `createuser -s postgres` |
| `sorry, too many clients already` | Raise `max_connections` to 300 (step 1) and restart Postgres |
| `python3: command not found` or version < 3.11 | `brew install python@3.12`, then `rm -rf .venv` and re-run with `python3.12 -m venv .venv` |
| Your Postgres needs a password | `export DATABASE_URL="postgresql://USER:PASSWORD@localhost:5432/payments"` and `export TEST_DATABASE_ADMIN_URL="postgresql://USER:PASSWORD@localhost:5432/postgres"` |
| `ModuleNotFoundError: No module named 'payments_core'` | Use the `make` commands, which put `src/` on the import path. If you run `python` directly, first run `export PYTHONPATH=src`. (On macOS the editable install's `.pth` file can be ignored when the folder is synced to iCloud.) |
| `zsh: unknown file attribute` when pasting commands | Paste commands without the `#` comment lines, or run `setopt interactivecomments` once |

---

## 2. Try it by hand

With `make run` running, open a second terminal tab (`Cmd+T`), `cd` into the project, and paste these one block at a time. Each saves the ID it creates.

```bash
# 1. Create a merchant
MERCHANT=$(curl -s -X POST localhost:3000/v1/merchants -H 'content-type: application/json' \
  -d '{"name":"Chai Shop"}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
echo $MERCHANT
```

```bash
# 2. Create a $10.00 payment (amounts are in cents). Money-moving endpoints REQUIRE an Idempotency-Key.
PI=$(curl -s -X POST localhost:3000/v1/payment_intents -H 'content-type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" \
  -d "{\"amount\":1000,\"currency\":\"usd\",\"merchant\":\"$MERCHANT\"}" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
echo $PI
```

```bash
# 3. Pay with a test card -> "status":"succeeded", "application_fee_amount":59
KEY=$(uuidgen)
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm -H 'content-type: application/json' \
  -H "Idempotency-Key: $KEY" -d '{"payment_method":"pm_card_visa"}'; echo
```

```bash
# 4. Retry the exact same request: same response back, card NOT charged again
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm -H 'content-type: application/json' \
  -H "Idempotency-Key: $KEY" -d '{"payment_method":"pm_card_visa"}'; echo
```

```bash
# 5. Same key, different request: rejected with idempotency_key_reused
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm -H 'content-type: application/json' \
  -H "Idempotency-Key: $KEY" -d '{"payment_method":"pm_card_mastercard"}'; echo
```

```bash
# 6. Refund $4.00 -> "fee_refunded":23 (the share of the fee returned to the merchant)
curl -s -X POST localhost:3000/v1/refunds -H 'content-type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" -d "{\"payment_intent\":\"$PI\",\"amount\":400}"; echo
```

```bash
# 7. Merchant balance: 1000 - 59 fee - 400 refund + 23 fee returned = 564
curl -s localhost:3000/v1/merchants/$MERCHANT/balance; echo
```

```bash
# 8. Audit the whole ledger -> "ok":true
curl -s localhost:3000/v1/ledger/verify; echo
```

**Interactive API docs:** FastAPI serves them automatically at **http://localhost:3000/docs** while the server is running.

**Test payment methods:** `pm_card_visa`, `pm_card_mastercard` (succeed), `pm_card_chargeDeclined`, `pm_card_insufficientFunds` (declined with HTTP 402).

### API reference

| Method | Path | Idempotency-Key | What it does |
|---|---|---|---|
| POST | `/v1/merchants` | – | Create a merchant `{name}` |
| GET | `/v1/merchants/{id}` | – | Get a merchant |
| GET | `/v1/merchants/{id}/balance` | – | Balance per currency, from the ledger |
| POST | `/v1/payment_intents` | required | Create `{amount, currency, merchant, description?}` |
| GET | `/v1/payment_intents/{id}` | – | Get a payment |
| POST | `/v1/payment_intents/{id}/confirm` | required | Charge `{payment_method}` |
| POST | `/v1/refunds` | required | Refund `{payment_intent, amount?}` (default: everything left) |
| GET | `/v1/refunds/{id}` | – | Get a refund |
| POST | `/v1/webhook_endpoints` | – | Register `{url}`; returns the signing `secret` (shown once) |
| GET | `/v1/events/{id}` | – | Get an event |
| POST | `/v1/events/{id}/resend` | – | Queue an event for delivery again |
| GET | `/v1/ledger/accounts/{id}` | – | A ledger account (admin) |
| GET | `/v1/ledger/verify` | – | Full ledger audit (admin) |

Amounts are integers in the currency's smallest unit (cents, paise). Currencies: `usd`, `eur`, `gbp`, `inr`.

Errors always look like this, and clients should branch on `type` and `code`, never on `message`:

```json
{ "error": { "type": "invalid_request_error", "code": "amount_too_small", "message": "amount must be at least 50 usd", "param": "amount" } }
```

| HTTP | `type` | Meaning | Retry with the same key? |
|---|---|---|---|
| 400 / 404 | `invalid_request_error` | Your request is wrong | No, fix it (use a new key) |
| 400 / 409 | `idempotency_error` | Key reused with a different body / still in progress | 409: yes, after a moment |
| 402 | `card_error` | Card declined | No, use another card with a new key |
| 500 / 503 | `api_error` | Our side or the processor failed | **Yes**: it's always safe |

### Try webhooks locally

```bash
# Terminal 1
make run

# Terminal 2: register an endpoint and copy the "secret" from the response
curl -s -X POST localhost:3000/v1/webhook_endpoints -H 'content-type: application/json' \
  -d '{"url":"http://localhost:4000/webhooks"}'

# Terminal 2: run the example receiver, pretending to be down for the first 2 deliveries
WEBHOOK_SECRET=whsec_xxx FAIL_FIRST=2 make receiver

# Terminal 3: create and confirm a payment (steps 1-3 above) and watch terminal 2:
# two 500s, then the retries arrive with backoff and are verified and accepted.
```

---

## 3. Commands and configuration

| Command | What it does |
|---|---|
| `make install` | Create `.venv` and install the project + dev tools |
| `make db` / `make db-reset` | Create the database and load `db/schema.sql` / drop and recreate it |
| `make test` | All 57 tests (about 15 s) |
| `make chaos` | The chaos test with 1,000 payments, printing outcomes and how many faults fired |
| `make coverage` | Tests with a coverage report |
| `make typecheck` | mypy in strict mode |
| `make run` | API on `PORT` (default 3000) + webhook worker |
| `make bench` | Load test (`BENCH_PAYMENTS`, `BENCH_CONCURRENCY`, `BENCH_PROCESSOR_LATENCY_MS`) |
| `make receiver` | Example webhook receiver that verifies signatures (needs `WEBHOOK_SECRET`) |

Run a single test file: `.venv/bin/python -m pytest tests/test_ledger.py -v`.

| Environment variable | Default |
|---|---|
| `DATABASE_URL` | `postgresql://postgres@127.0.0.1:5432/payments` |
| `TEST_DATABASE_ADMIN_URL` | `postgresql://postgres@127.0.0.1:5432/postgres` |
| `PORT` | `3000` |
| `IDEMPOTENCY_LOCK_TIMEOUT_MS` | `60000` |
| `CHAOS_PAYMENTS` | `300` (chaos test size) |

---

## 4. Project structure

```
db/schema.sql                       All tables, constraints and triggers. Read this first.
src/payments_core/
  money.py                          Integer money, fee calculation, refund fee rounding
  db.py                             Async connection pool, with_transaction (retries deadlocks)
  errors.py                         The error shape every endpoint returns
  faults.py                         Fault injection points used by the tests
  ledger/ledger.py                  Double-entry ledger: post, lock ordering, audit
  idempotency/idempotency.py        Idempotency keys, atomic phases, recovery points, fencing
  processor/fake_processor.py       Stand-in for an external card processor (can fail on purpose)
  payments/
    merchants.py                    Merchants and balances
    payment_intents.py              Create + confirm, the payment state machine
    refunds.py                      Refunds: reserve in ledger first, then call the processor
  events/events.py                  Transactional outbox (events written with the state change)
  webhooks/
    signature.py                    HMAC signing and verification
    worker.py                       Delivery worker: claim, send, backoff, dead letter
    endpoints.py                    Register endpoints, resend events
  api/server.py                     FastAPI routes (thin: parse, call service, map errors)
  context.py, config.py, main.py    Wiring and startup
tests/                              One file per module + test_chaos.py; helpers.py, conftest.py
scripts/                            setup_db.py, bench.py, webhook_receiver.py
docs/REPLICATE.md                   Step-by-step guide to rebuild this yourself
```

**Why everything is `async`:** a single blocking call (a synchronous database driver, `requests`, `time.sleep`) inside an async route would freeze every other request. So the whole stack is async: async psycopg, httpx, `asyncio.sleep`.

**Why request bodies aren't Pydantic models:** on money-moving endpoints, validation errors must be raised *inside* the idempotency phase, so the 400 is saved on the key and replayed on retry. Validation therefore lives in the service functions (`money.parse_amount`, etc.) rather than in FastAPI's request parsing.

---

## 5. Design

This section is the design doc.

### 5.1 The problem

Moving money looks like CRUD, but three things make it hard:

1. **A timeout means "I don't know", not "it failed".** If a charge request times out, the card may or may not have been charged. Retrying risks charging twice; not retrying risks losing the payment.
2. **Concurrency.** Two requests touching the same balance at the same moment can overwrite each other (lost update) or block each other forever (deadlock).
3. **Partial failure.** The card processor is a separate system. If we charge the card and then crash before saving the result, our database and the real world disagree.

Each design decision below exists to handle one of these.

### 5.2 Money

Integers in minor units (`1000` = $10.00), never floats. Fees use integer arithmetic with explicit half-up rounding: `(amount × 290 + 5000) // 10000`. Python integers have no size limit, so large products can't overflow (the TypeScript version needed `BigInt` for this). Amounts are still capped at 99,999,999, like real payment APIs.

### 5.3 The ledger

Every money movement is a **transaction** of two or more **entries**; each entry debits or credits one account; debits always equal credits. A $10.00 payment with a 59¢ fee:

| Account | Type | Debit | Credit |
|---|---|---|---|
| `sys_processor_receivable_usd` | asset: the processor owes us | 1000 | |
| `mer_<merchant>_usd` | liability: we owe the merchant | | 941 |
| `sys_fee_revenue_usd` | revenue | | 59 |

**Rules enforced by the database, not just the code** (`db/schema.sql`):

- A deferred constraint trigger rejects, at COMMIT, any transaction whose debits ≠ credits, that has fewer than two entries, or whose entry currency doesn't match its account.
- `CHECK (allow_negative OR balance >= 0)` rejects overdrafts.
- Triggers reject UPDATE and DELETE on entries: the ledger is **append-only**. Mistakes are corrected with a new, reversing transaction.
- Each transaction has a unique business `reference` (`capture:pi_123`), so the same event can never be posted twice, even if every other safeguard failed.

**Concurrency.** Posting locks every touched account with `SELECT … FOR UPDATE`, which prevents lost updates. Locks are always taken **in sorted id order**, which prevents deadlocks: two transfers between the same accounts lock them in the same order, so neither can hold one while waiting for the other. `with_transaction` still retries a deadlock or serialization failure if one ever happens, because nothing was committed.

**Cached balances.** `accounts.balance` is updated in the same transaction as the entries, so reads are fast. The entries remain the source of truth: `verify_ledger()` recomputes every balance from them and reports drift. In production this audit would run on a schedule; here it runs after **every** test.

### 5.4 Idempotency keys

Ported from Brandur Leach's design for Stripe-style keys (see references). Every money-moving request carries an `Idempotency-Key` header; the server records it in `idempotency_keys`:

| Situation | Response |
|---|---|
| New key | Run the request, save the response on the key |
| Key finished | Return the saved response; run nothing |
| Key in progress (locked) | `409 idempotency_key_in_use`: retry shortly |
| Same key, different method/path/body | `400 idempotency_key_reused` |

- The request is identified by a SHA-256 hash of method + path + **canonical** JSON (`json.dumps(..., sort_keys=True)`), so `{"a":1,"b":2}` and `{"b":2,"a":1}` are the same request.
- 4xx results are saved and replayed (the request was wrong, and will stay wrong). 5xx results are **not** saved, so a retry can succeed.
- Concurrent duplicates are serialized by the unique index on `key`: the second `INSERT … ON CONFLICT DO NOTHING` waits for the first to commit, then sees the lock.

### 5.5 Atomic phases and recovery points

A database transaction cannot include the card processor. So confirm is split into phases, and the key's `recovery_point` records how far we got:

```
  started ──[phase 1: one DB transaction]──> charge_requested ──[phase 2: call processor]──[phase 3: one DB transaction]──> finished
             lock intent, check state,                             charge card (external,          save result, post ledger,
             set status = processing                               cannot be rolled back)          write event, save response
```

Each atomic phase updates `recovery_point` **in the same transaction** as its own writes, so the two can never disagree. If the process dies:

| Crash point | What a retry with the same key does |
|---|---|
| During phase 1 | Transaction rolled back, nothing happened: starts again |
| After phase 1 | Resumes at `charge_requested` |
| After the processor charged, before phase 3 | Calls the processor **again**, which returns the **same** charge (see below), then saves it |
| During phase 3 | Transaction rolled back; redoes phase 3 |
| After phase 3 | Returns the saved response |

**The processor call is idempotent too.** We send the processor its own idempotency key, derived from the payment (`pi_123_attempt_1`), not from the client's key. A retry after a crash therefore gets the existing charge instead of a new one, and two *different* client requests can't create two charges for the same attempt.

**Crashed requests hold their lock.** A real crash runs no cleanup, so the key stays locked; others get 409 until the lock is older than `IDEMPOTENCY_LOCK_TIMEOUT_MS`, then the next retry takes over. Ordinary errors (processor unreachable) release the lock immediately so the client can retry at once.

**Fencing tokens.** Whoever takes the lock gets a random `lock_token`, and every phase only commits if the token in the database is still its own. A request that was only *slow* (not dead) and lost its lock to a retry therefore cannot write anything when it wakes up.

### 5.6 The payment state machine

```
requires_confirmation ──confirm──> processing ──charge ok──> succeeded
                                       └──declined──> requires_payment_method ──confirm (new card)──> processing
```

Moving to `processing` happens under a row lock and only from a confirmable state. That stops two concurrent confirms with different keys from both reaching the processor: the second sees `processing` and gets `400 payment_intent_unexpected_state`.

### 5.7 Refunds

Same phase pattern, with one rule: **reserve the money in the ledger first, then call the processor.** If we called the processor first and then found we couldn't cover the refund, the money would already be gone.

The proportional share of the fee is returned with each refund, rounded on the **cumulative** total: after refunding R of A in all, exactly `fee × R // A` has been returned. Rounding each refund separately would lose fractions (three refunds of a third each would return 19 + 19 + 19 = 57 of a 59 fee). This way a full refund always returns exactly the fee, and the merchant ends at exactly zero. A property test checks this over 2,000 random refund sequences.

Concurrent refunds lock the payment row, so together they can never exceed the amount.

### 5.8 Events and webhooks

**Transactional outbox.** Updating the database and sending an HTTP request can't be atomic (the "dual write" problem). So events are written to an `events` table, with one `webhook_deliveries` row per endpoint, in the **same transaction** as the state change. If the payment commits, its event exists; if it rolls back, the event never existed. A separate worker sends them.

**The worker:**

- **Claims** due deliveries with `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED)`, so any number of workers can run without blocking each other or sending the same delivery twice.
- A claim **expires** (`claimed_until`): if a worker dies mid-delivery, another picks the delivery up.
- **Retries** failures with exponential backoff and **full jitter** (`random(0, min(cap, base × 2^n))`), so many failed deliveries don't retry at the same instant and knock a recovering server over again.
- After `max_attempts` the delivery is marked `failed` (dead letter); `POST /v1/events/{id}/resend` queues it again.
- Signs every request: `Payments-Signature: t=<unix>,v1=<HMAC-SHA256(secret, "t.body")>`. The timestamp blocks replay attacks; verification uses `hmac.compare_digest` (constant time).

**Delivery is at-least-once, not exactly-once.** If we deliver and then crash before recording it, it's sent again. Exactly-once delivery over a network isn't possible, so receivers de-duplicate by event id (`scripts/webhook_receiver.py` shows how).

### 5.9 Key decisions and trade-offs

| Decision | Why | Cost |
|---|---|---|
| Postgres for everything, including the outbox | One transaction covers state, ledger and events, which gives correctness by construction | Postgres becomes the bottleneck at very high scale (§7) |
| Pessimistic row locks (`FOR UPDATE`) | Simple, correct, easy to reason about | Hot accounts serialize (§7) |
| Cached balance + append-only entries | O(1) balance reads, full history kept | Two sources must agree, so the audit job checks them |
| Idempotency key stored in the same DB | Key and side effects commit atomically | Keys table grows; needs cleanup (Stripe keeps keys 24 h) |
| Processor key derived from the payment | Exactly-once charging across crashes and different client keys | Assumes the processor honours idempotency keys (real ones do) |
| At-least-once webhooks | Achievable and simple | Receivers must de-duplicate |
| Fully async (asyncio) | Many concurrent requests on one process | Any blocking call stalls everything; requires discipline |
| No ORM | Every lock and constraint is visible | More SQL to write |

---

## 6. Testing: what is proven, and how

Every test runs against **real Postgres**. Mocks would hide exactly the locking and constraint bugs that matter. Each test file creates its own fresh database and drops it afterwards, and **after every test the full ledger audit must pass** (an autouse fixture in `tests/conftest.py`).

| File | Proves |
|---|---|
| `test_money.py` | Fee maths and rounding; input validation (including that `True` isn't accepted as `1`); fee shares add up exactly across 2,000 random refund sequences |
| `test_ledger.py` | Unbalanced, single-entry and wrong-currency transactions rejected **by the database even when the app is bypassed**; overdrafts rejected; append-only; duplicate references rejected; **2,000 concurrent random transfers** leave every balance correct, with no deadlocks |
| `test_idempotency.py` | Key required; replay returns an identical response; key order in JSON doesn't matter; key reuse rejected; 4xx saved and replayed; **10 identical simultaneous requests → one execution**; two different keys can't double-confirm |
| `test_payments.py` | Happy path with exact ledger entries and events; declines; state machine; **network error before charging**; **charged but response lost**; **crash right after charging** (lock held, then taken over after timeout); **fencing** stops a slow request from writing; merchant balance endpoint |
| `test_refunds.py` | Partial + full refunds return exactly the fee; over-refunds rejected; **10 concurrent refunds can't exceed the amount**; crash after reserving funds; crash after the processor refunded; lost processor response |
| `test_webhooks.py` | Signature valid / tampered / wrong secret / expired / malformed; backoff bounds and jitter; retry until success; dead letter then resend; **outbox rollback leaves no event**; **two parallel workers deliver each event exactly once**; deliveries from a dead worker are reclaimed |
| `test_chaos.py` | See below |

### The chaos test

300 payments by default (`CHAOS_PAYMENTS=1000` or `make chaos` for more) from 3 merchants, 25 at a time, 85% good cards and 15% declined, half of them refunded once or twice. Meanwhile, at random: the processor is unreachable 10% of the time, loses its response after charging 10% of the time, and our process "crashes" 8% of the time at each of three points. Clients retry with the same key until they get a final answer.

Then it checks:

1. No payment stuck in `processing`, no refund stuck `pending`.
2. Successful charges **at the processor** = succeeded payments **in our database**, each pointing at its own charge with the right amount.
3. Exactly one ledger capture per succeeded payment.
4. Processor refunds = our refunds, in count and in total.
5. What the ledger says the processor owes us = the processor's charges − its refunds, and that is fully split between merchants and fees.
6. The full ledger audit passes.
7. Every fault type actually fired (so the test can't pass by accident).

### Results (measured while building this)

| Check | Result |
|---|---|
| Full suite | **57 passed**, 3 runs in a row, no warnings |
| Type check | mypy strict: **no issues** in 30 files |
| Coverage | **94%** of `payments_core` (excluding the startup file `main.py`) |
| Chaos, 1,000 payments | **5 of 5 runs passed**. Typical run: 850 succeeded, 150 declined, 640 refunds, **about 630 injected faults** (≈220 network errors, ≈210 lost responses, ≈200 simulated crashes) → 0 double charges, 0 ledger drift |

### Checking the tests themselves

A test that passes on broken code proves nothing. Each of these bugs was put in on purpose to confirm the suite catches it:

| Bug injected | Caught by |
|---|---|
| Remove `FOR UPDATE` from ledger posting | The 2,000-transfer test fails: the audit shows all 20 wallets drifted (lost updates) |
| Ignore the idempotency key | 5 idempotency tests fail |
| Send the processor a random key per call | Both double-charge tests and the chaos test fail |

Try it yourself: make one of these changes and run `make test`.

---

## 7. Performance

`make bench`: create + confirm over real HTTP, server and client in the same process, measured on a 16-core cloud VM with Postgres 16 at default settings. **Re-run it on your own machine and use your own numbers.**

| Concurrent clients | Throughput | Confirm p50 | Confirm p99 |
|---|---|---|---|
| 5 | ~144 payments/s | 23 ms | 37 ms |
| 50 | ~125 payments/s | 287 ms | 1,333 ms |

Zero failures and a clean ledger audit in every run. For comparison, the TypeScript version of this project measured ~190 payments/s on the same VM. Python's per-request overhead is higher, while the database work is identical.

**Throughput stays flat (or drops) while latency grows with concurrency.** That is a serialization point. Every capture locks the same two rows, `sys_processor_receivable_usd` and `sys_fee_revenue_usd`, so payments queue for them one at a time no matter how many requests run in parallel. (Little's law: with throughput fixed, more requests in flight means each waits longer.) This is the classic **hot account** problem in ledger design.

How production systems remove it:

1. **Shard hot accounts.** Split `processor_receivable` into N sub-accounts and post each payment to one at random. The lock is spread N ways, and the real balance is the sum of the shards.
2. **No cached balance for system accounts.** Insert entries only (no row lock), and compute those balances by aggregation or periodic roll-up.
3. **Batch.** Accumulate captures and post them to system accounts in batches.
4. **A dedicated ledger database** like TigerBeetle, built for exactly this workload.

Python-specific: run several uvicorn workers (`uvicorn --workers 4`) to use more CPU cores. That helps the Python overhead, though not the hot-account lock.

---

## 8. Limitations and what production would add

This is a focused reference implementation, not a production system. Deliberately left out:

- **Authentication / API keys.** Idempotency keys should be scoped per merchant account; here they are global.
- **A recovery sweeper.** A payment whose client never retries after a crash stays `processing`. Production runs a background job that finds stale unfinished keys and completes them (Brandur calls it the "completer").
- **Payouts** to merchants' bank accounts, multi-currency conversion, disputes/chargebacks.
- **Reversals** for a refund the processor rejects permanently (the fake processor never does).
- **Rate limiting**, structured logging with correlation ids, metrics, tracing.
- **Key cleanup** for `idempotency_keys`.

---

## 9. Extend it yourself

Good next steps, roughly in order of difficulty. Each is a strong interview talking point:

1. **API keys + per-merchant idempotency scoping.**
2. **The completer:** a background task that finds unfinished idempotency keys whose lock expired and drives them to `finished`. Test: crash a confirm, never retry, run the completer, and assert the payment succeeded with one charge.
3. **Shard the hot accounts** (§7) and re-run `make bench` to measure the difference. This gives you a before/after number.
4. **Payouts** with their own state machine and failure reversal.
5. **Rate limiting** with a token bucket.

---

## 10. References

- Brandur Leach, [Implementing Stripe-like Idempotency Keys in Postgres](https://brandur.org/idempotency-keys), and [rocket-rides-atomic](https://github.com/brandur/rocket-rides-atomic). This is the basis of `idempotency.py`.
- Stripe, [Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency) and the [idempotent requests docs](https://docs.stripe.com/api/idempotent_requests)
- Stripe docs: [PaymentIntent lifecycle](https://docs.stripe.com/payments/paymentintents/lifecycle), [errors](https://docs.stripe.com/api/errors), [webhook signatures](https://docs.stripe.com/webhooks#verify-events), [test cards](https://docs.stripe.com/testing)
- [TigerBeetle docs](https://docs.tigerbeetle.com/) on double-entry accounting and testing under faults
- Martin Kleppmann, [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html) (fencing tokens)
- [Transactional outbox pattern](https://microservices.io/patterns/data/transactional-outbox.html)
- AWS Builders' Library, [Timeouts, retries, and backoff with jitter](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)
- PostgreSQL docs, [Explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html)
- [psycopg 3 docs](https://www.psycopg.org/psycopg3/docs/) (async connections and pools), [FastAPI docs](https://fastapi.tiangolo.com/)
- Martin Kleppmann, *Designing Data-Intensive Applications*, chapters 7 and 8

License: MIT.
