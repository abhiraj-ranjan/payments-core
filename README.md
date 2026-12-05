# payments-core

A small payments backend in the style of Stripe's core: **an idempotent payments API on top of a double-entry ledger, with signed webhooks**. It is built to stay correct when networks fail, requests race each other, and servers crash halfway through.

- **Double-entry ledger.** Every movement of money balances. The database itself rejects unbalanced transactions, negative balances, and edits to history.
- **Idempotency keys with crash recovery.** Retrying a request is always safe. A crash between "the card was charged" and "we saved that" is recovered without charging twice.
- **Payment state machine.** Create → confirm → succeeded / declined, plus partial and full refunds with exact fee rounding.
- **Transactional outbox + webhooks.** HMAC-signed, retried with exponential backoff and jitter, dead-lettered, replayable.
- **Proven with fault injection.** 49 tests, including a chaos test that runs hundreds of payments while crashes and network failures fire at random, then checks our records against the card processor's to the last cent.

Stack: TypeScript, Node.js 22, PostgreSQL 16, Fastify. No ORM: the SQL is the point.

---

## Contents

1. [Quick start](#1-quick-start)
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

## 1. Quick start

**You need:** [Node.js 22+](https://nodejs.org) and either [Docker Desktop](https://www.docker.com/products/docker-desktop/) or a local PostgreSQL 16.

```bash
# 1. Install dependencies
npm install

# 2. Start Postgres (Docker). Skip this if you run your own Postgres; see "Using your own Postgres" below.
docker compose up -d

# 3. Create the database and load the schema
npm run db:setup

# 4. Run all tests (creates and drops its own temporary databases)
npm test

# 5. Start the API (port 3000) and the webhook worker
npm start
```

`npm test` should end with `# pass 49  # fail 0`.

### Using your own Postgres (no Docker)

Point the app at it with environment variables. The user needs permission to create databases.

```bash
# macOS / Linux
export DATABASE_URL="postgres://USER:PASSWORD@localhost:5432/payments"
export TEST_DATABASE_ADMIN_URL="postgres://USER:PASSWORD@localhost:5432/postgres"
```

```powershell
# Windows PowerShell
$env:DATABASE_URL = "postgres://USER:PASSWORD@localhost:5432/payments"
$env:TEST_DATABASE_ADMIN_URL = "postgres://USER:PASSWORD@localhost:5432/postgres"
```

The tests run several files in parallel and need a few hundred connections, so set `max_connections = 300` in `postgresql.conf` (the Docker setup already does this).

### Troubleshooting

| Problem | Fix |
|---|---|
| `ECONNREFUSED 127.0.0.1:5432` | Postgres isn't running. `docker compose up -d`, then `docker compose ps` should show it healthy. |
| `password authentication failed` | Set `DATABASE_URL` / `TEST_DATABASE_ADMIN_URL` with your user and password. |
| `sorry, too many clients already` | Raise `max_connections` to 300, or run tests one file at a time: `npx tsx --test test/ledger.test.ts`. |
| Port 5432 already in use | Another Postgres is running. Use it (see above) or change the port in `docker-compose.yml` and in `DATABASE_URL`. |

---

## 2. Try it by hand

With `npm start` running, in another terminal. These use bash syntax: on Windows, use **Git Bash** (comes with Git), or replace `curl` with `curl.exe` in PowerShell and adjust the quoting.

```bash
# Create a merchant
curl -s -X POST localhost:3000/v1/merchants -H 'content-type: application/json' -d '{"name":"Chai Shop"}'
# -> {"id":"acct_...","object":"merchant",...}   copy the id:
MERCHANT=acct_xxxxxxxx

# Create a $10.00 payment. Money-moving endpoints REQUIRE an Idempotency-Key.
curl -s -X POST localhost:3000/v1/payment_intents \
  -H 'content-type: application/json' -H 'Idempotency-Key: demo-create-1' \
  -d "{\"amount\":1000,\"currency\":\"usd\",\"merchant\":\"$MERCHANT\"}"
PI=pi_xxxxxxxx

# Confirm it with a test card
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm \
  -H 'content-type: application/json' -H 'Idempotency-Key: demo-confirm-1' \
  -d '{"payment_method":"pm_card_visa"}'
# -> status "succeeded", application_fee_amount 59

# Send the SAME request again: you get the saved response, and nothing is charged twice
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm \
  -H 'content-type: application/json' -H 'Idempotency-Key: demo-confirm-1' \
  -d '{"payment_method":"pm_card_visa"}'

# Same key, different body: rejected
curl -s -X POST localhost:3000/v1/payment_intents/$PI/confirm \
  -H 'content-type: application/json' -H 'Idempotency-Key: demo-confirm-1' \
  -d '{"payment_method":"pm_card_mastercard"}'

# Refund $4.00 of it
curl -s -X POST localhost:3000/v1/refunds \
  -H 'content-type: application/json' -H 'Idempotency-Key: demo-refund-1' \
  -d "{\"payment_intent\":\"$PI\",\"amount\":400}"

# The merchant's balance: 1000 - 59 fee = 941, minus refund (400 - 23 fee returned) = 564
curl -s localhost:3000/v1/merchants/$MERCHANT/balance

# Audit the whole ledger
curl -s localhost:3000/v1/ledger/verify
```

**Test payment methods:** `pm_card_visa`, `pm_card_mastercard` (succeed), `pm_card_chargeDeclined`, `pm_card_insufficientFunds` (declined with HTTP 402).

### API reference

| Method | Path | Idempotency-Key | What it does |
|---|---|---|---|
| POST | `/v1/merchants` | – | Create a merchant `{name}` |
| GET | `/v1/merchants/:id` | – | Get a merchant |
| GET | `/v1/merchants/:id/balance` | – | Balance per currency, from the ledger |
| POST | `/v1/payment_intents` | required | Create `{amount, currency, merchant, description?}` |
| GET | `/v1/payment_intents/:id` | – | Get a payment |
| POST | `/v1/payment_intents/:id/confirm` | required | Charge `{payment_method}` |
| POST | `/v1/refunds` | required | Refund `{payment_intent, amount?}` (default: everything left) |
| GET | `/v1/refunds/:id` | – | Get a refund |
| POST | `/v1/webhook_endpoints` | – | Register `{url}`; returns the signing `secret` (shown once) |
| GET | `/v1/events/:id` | – | Get an event |
| POST | `/v1/events/:id/resend` | – | Queue an event for delivery again |
| GET | `/v1/ledger/accounts/:id` | – | A ledger account (admin) |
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
# Terminal 1: the API
npm start

# Terminal 2: register an endpoint and copy the "secret"
curl -s -X POST localhost:3000/v1/webhook_endpoints -H 'content-type: application/json' \
  -d '{"url":"http://localhost:4000/webhooks"}'

# Terminal 2: run the example receiver, pretending to be down for the first 2 deliveries
WEBHOOK_SECRET=whsec_xxx FAIL_FIRST=2 npm run receiver
# (PowerShell: $env:WEBHOOK_SECRET="whsec_xxx"; $env:FAIL_FIRST="2"; npm run receiver)

# Terminal 3: create and confirm a payment as above, and watch terminal 2:
# two 500s, then the retries arrive with backoff and are verified and accepted.
```

---

## 3. Commands and configuration

| Command | What it does |
|---|---|
| `npm start` | API on `PORT` (default 3000) + webhook worker |
| `npm test` | All 49 tests (about 10 s) |
| `npx tsx --test test/chaos.test.ts` | Just the chaos test; `CHAOS_PAYMENTS=1000` for a bigger run |
| `npm run typecheck` | TypeScript strict-mode check |
| `npm run db:setup` | Create the database and load `db/schema.sql` (`-- --reset` to recreate) |
| `npm run bench` | Load test (`BENCH_PAYMENTS`, `BENCH_CONCURRENCY`, `BENCH_PROCESSOR_LATENCY_MS`) |
| `npm run receiver` | Example webhook receiver that verifies signatures |

| Environment variable | Default |
|---|---|
| `DATABASE_URL` | `postgres://postgres@127.0.0.1:5432/payments` |
| `TEST_DATABASE_ADMIN_URL` | `postgres://postgres@127.0.0.1:5432/postgres` |
| `PORT` | `3000` |
| `IDEMPOTENCY_LOCK_TIMEOUT_MS` | `60000` |

---

## 4. Project structure

```
db/schema.sql                 All tables, constraints and triggers. Read this first.
src/
  money.ts                    Integer money, fee calculation, refund fee rounding
  db.ts                       Connection pool, withTransaction (retries deadlocks)
  errors.ts                   The error shape every endpoint returns
  faults.ts                   Fault injection points used by the tests
  ledger/ledger.ts            Double-entry ledger: post, lock ordering, audit
  idempotency/idempotency.ts  Idempotency keys, atomic phases, recovery points, fencing
  processor/fakeProcessor.ts  Stand-in for an external card processor (can fail on purpose)
  payments/
    merchants.ts              Merchants and balances
    paymentIntents.ts         Create + confirm, the payment state machine
    refunds.ts                Refunds: reserve in ledger first, then call the processor
  events/events.ts            Transactional outbox (events written with the state change)
  webhooks/
    signature.ts              HMAC signing and verification
    worker.ts                 Delivery worker: claim, send, backoff, dead letter
    endpoints.ts              Register endpoints, resend events
  api/server.ts               HTTP routes (thin: parse, call service, map errors)
  app.ts, context.ts, main.ts Wiring and startup
test/                         One file per module + chaos.test.ts
scripts/                      db setup, load test, example webhook receiver
docs/REPLICATE.md             Step-by-step guide to rebuild this yourself
```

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

Integers in minor units (`1000` = $10.00), never floats. Fees use integer arithmetic with explicit half-up rounding. Amounts are capped at 99,999,999 so every sum stays far below 2^53; the one calculation that could exceed it (refund fee shares) uses `BigInt`.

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

**Concurrency.** Posting locks every touched account with `SELECT … FOR UPDATE`, which prevents lost updates. Locks are always taken **in sorted id order**, which prevents deadlocks: two transfers between the same accounts lock them in the same order, so neither can hold one while waiting for the other. `withTransaction` still retries a deadlock or serialization failure if one ever happens, because nothing was committed.

**Cached balances.** `accounts.balance` is updated in the same transaction as the entries, so reads are fast. The entries remain the source of truth: `verifyLedger()` recomputes every balance from them and reports drift. In production this audit would run on a schedule and page someone on failure; here it runs after every test.

### 5.4 Idempotency keys

Ported from Brandur Leach's design for Stripe-style keys (see references). Every money-moving request carries an `Idempotency-Key` header; the server records it in `idempotency_keys`:

| Situation | Response |
|---|---|
| New key | Run the request, save the response on the key |
| Key finished | Return the saved response; run nothing |
| Key in progress (locked) | `409 idempotency_key_in_use`: retry shortly |
| Same key, different method/path/body | `400 idempotency_key_reused` |

- The request is identified by a SHA-256 hash of method + path + **canonical** JSON (keys sorted), so `{"a":1,"b":2}` and `{"b":2,"a":1}` are the same request.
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

**Fencing tokens.** Whoever takes the lock gets a random `lock_token`, and every phase only commits if the token in the database is still its own. A request that was only *slow* (not dead) and lost its lock to a retry therefore cannot write anything when it wakes up. (Martin Kleppmann's article in the references explains why expiring locks need this.)

### 5.6 The payment state machine

```
requires_confirmation ──confirm──> processing ──charge ok──> succeeded
                                       └──declined──> requires_payment_method ──confirm (new card)──> processing
```

Moving to `processing` happens under a row lock and only from a confirmable state. That is what stops two concurrent confirms with different keys from both reaching the processor: the second sees `processing` and gets `400 payment_intent_unexpected_state`.

### 5.7 Refunds

Same phase pattern, with one rule: **reserve the money in the ledger first, then call the processor.** If we called the processor first and then found we couldn't cover the refund, the money would already be gone.

The proportional share of the fee is returned with each refund, rounded on the **cumulative** total: after refunding R of A in all, exactly `floor(fee × R / A)` has been returned. Rounding each refund separately would lose fractions (three refunds of a third each would return 19 + 19 + 19 = 57 of a 59 fee). This way a full refund always returns exactly the fee, and the merchant ends at exactly zero. A property test checks this over 2,000 random refund sequences.

Concurrent refunds lock the payment row, so together they can never exceed the amount.

### 5.8 Events and webhooks

**Transactional outbox.** Updating the database and sending an HTTP request can't be atomic (the "dual write" problem). So events are written to an `events` table, together with one `webhook_deliveries` row per endpoint, in the **same transaction** as the state change. If the payment commits, its event exists; if it rolls back, the event never existed. A separate worker sends them.

**The worker:**

- **Claims** due deliveries with `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED)`, so any number of workers can run without blocking each other or sending the same delivery twice.
- A claim **expires** (`claimed_until`): if a worker dies mid-delivery, another picks the delivery up.
- **Retries** failures with exponential backoff and **full jitter** (`random(0, min(cap, base × 2^n))`), so many failed deliveries don't all retry at the same instant and knock a recovering server over again.
- After `maxAttempts` the delivery is marked `failed` (dead letter); `POST /v1/events/:id/resend` queues it again.
- Signs every request: `Payments-Signature: t=<unix>,v1=<HMAC-SHA256(secret, "t.body")>`. Including the timestamp and rejecting old ones blocks replay attacks; verification uses a constant-time comparison.

**Delivery is at-least-once, not exactly-once.** If we deliver and then crash before recording it, it's sent again. Exactly-once delivery over a network isn't possible, so receivers de-duplicate by event id (`scripts/webhook-receiver.ts` shows how).

### 5.9 Key decisions and trade-offs

| Decision | Why | Cost |
|---|---|---|
| Postgres for everything, including the outbox | One transaction covers state, ledger and events, which gives correctness by construction | Postgres becomes the bottleneck at very high scale (see §7) |
| Pessimistic row locks (`FOR UPDATE`) | Simple, correct, easy to reason about | Hot accounts serialize (see §7) |
| Cached balance + append-only entries | O(1) balance reads, full history kept | Two sources must agree, so the audit job checks them |
| Idempotency key stored in the same DB | Key and side effects commit atomically | Keys table grows; needs a cleanup job (e.g. delete after 24 h, as Stripe does) |
| Processor key derived from the payment | Exactly-once charging across crashes and different client keys | Assumes the processor honours idempotency keys (real ones do) |
| At-least-once webhooks | Achievable and simple | Receivers must de-duplicate |
| No ORM | Every lock and constraint is visible | More SQL to write |

---

## 6. Testing: what is proven, and how

Every test runs against **real Postgres**. Mocks would hide exactly the locking and constraint bugs that matter. Each test file creates its own fresh database and drops it afterwards, and **after every test the full ledger audit must pass**.

| File | Proves |
|---|---|
| `money.test.ts` | Fee maths and rounding; input validation; fee shares add up exactly across 2,000 random refund sequences; no precision loss above 2^53 |
| `ledger.test.ts` | Unbalanced, single-entry and wrong-currency transactions are rejected **by the database even when the app is bypassed**; overdrafts rejected; append-only; duplicate references rejected; **2,000 concurrent random transfers** leave every balance correct, with no deadlocks |
| `idempotency.test.ts` | Key required; replay returns an identical response; key order in JSON doesn't matter; key reuse with a different body rejected; 4xx saved and replayed; **10 identical simultaneous requests → one execution**; two different keys can't double-confirm |
| `payments.test.ts` | Happy path with exact ledger entries and events; declines; state machine; **network error before charging**; **charged but response lost**; **crash right after charging** (lock held, then taken over after timeout); **fencing** stops a slow request from writing after losing its lock |
| `refunds.test.ts` | Partial + full refunds return exactly the fee; over-refunds rejected; **10 concurrent refunds can't exceed the amount**; crash after reserving funds; crash after the processor refunded; lost processor response |
| `webhooks.test.ts` | Signature valid / tampered / wrong secret / expired / malformed; backoff bounds and jitter; retry until success; dead letter then manual resend; **outbox rollback leaves no event**; **two parallel workers deliver each event exactly once**; deliveries from a dead worker are reclaimed |
| `chaos.test.ts` | See below |

### The chaos test

300 payments (set `CHAOS_PAYMENTS` for more) from 3 merchants, 25 at a time, 85% good cards and 15% declined, half of them refunded once or twice. Meanwhile, at random: the processor is unreachable 10% of the time, loses its response after charging 10% of the time, and our process "crashes" 8% of the time at each of three points. Clients retry with the same key until they get a final answer.

Then it checks:

1. No payment stuck in `processing`, no refund stuck `pending`.
2. Successful charges **at the processor** = succeeded payments **in our database**, each pointing at its own charge with the right amount.
3. Exactly one ledger capture per succeeded payment.
4. Processor refunds = our refunds, in count and in total.
5. What the ledger says the processor owes us = the processor's charges − its refunds, and that is fully split between merchants and fees.
6. The full ledger audit passes.
7. Every fault type actually fired (so the test can't pass by accident).

A typical 500-payment run fires about 100 network errors, 120 lost responses and 100 simulated crashes, and the books still match to the cent.

### Checking the tests themselves

A test that passes on broken code proves nothing. Each of these bugs was put in on purpose to confirm the suite catches it:

| Bug injected | Caught by |
|---|---|
| Remove `FOR UPDATE` from ledger posting | The 2,000-transfer concurrency test fails (lost updates) |
| Ignore the idempotency key | 5 idempotency tests fail |
| Send the processor a random key per call | Both double-charge tests and the chaos test fail |

Try it yourself: make one of these changes and run `npm test`.

---

## 7. Performance

`npm run bench`: create + confirm over real HTTP, measured on a 16-core cloud VM with Postgres 16 at default settings, everything on one machine. Your numbers will differ.

| Concurrent clients | Throughput | Confirm p50 | Confirm p99 |
|---|---|---|---|
| 5 | ~190 payments/s | 16 ms | 35 ms |
| 20 | ~186 payments/s | 80 ms | 339 ms |
| 50 | ~181 payments/s | 209 ms | 902 ms |

Zero failures and a clean ledger audit in every run.

**Reading this table: throughput stays flat while latency grows with concurrency.** That is a serialization point. Every capture locks the same two rows, `sys_processor_receivable_usd` and `sys_fee_revenue_usd`, so payments queue for them one at a time no matter how many requests run in parallel. (Little's law: with throughput fixed, more requests in flight means each waits longer.) This is the classic **hot account** problem in ledger design.

How production systems remove it:

1. **Shard hot accounts.** Split `processor_receivable` into N sub-accounts and post each payment to one at random. The lock is spread N ways, and the real balance is the sum of the shards.
2. **Don't maintain cached balances for system accounts.** Insert entries only (no row lock), and compute those balances by aggregation or periodic roll-up.
3. **Batch.** Accumulate captures and post them to system accounts in batches.
4. **Dedicated ledger databases** like TigerBeetle, built for exactly this workload (it batches thousands of transfers per round trip).

Other limits at larger scale: one Postgres primary for writes (shard by merchant), the `idempotency_keys` and `events` tables grow forever (add TTL cleanup / partitioning), and the outbox worker polls (use `LISTEN/NOTIFY` or logical replication to push).

---

## 8. Limitations and what production would add

This is a focused reference implementation, not a production system. Deliberately left out:

- **Authentication / API keys.** Idempotency keys should be scoped per merchant account; here they are global.
- **A recovery sweeper.** A payment whose client never retries after a crash stays `processing`. Production runs a background job that finds stale unfinished keys and completes them (Brandur calls it the "completer").
- **Payouts** to merchants' bank accounts, multi-currency conversion, disputes/chargebacks.
- **Reversals** for a refund the processor rejects permanently (the fake processor never does).
- **Rate limiting**, request logging with correlation ids, metrics, tracing.
- **Key cleanup** for `idempotency_keys` (Stripe keeps them for 24 hours).

---

## 9. Extend it yourself

Good next steps, roughly in order of difficulty. Each is a strong interview talking point:

1. **API keys + per-merchant idempotency scoping.** Add `api_keys`, authenticate requests, and make the key unique per (merchant, key).
2. **The completer.** A job that finds unfinished idempotency keys whose lock expired and drives them to `finished`. Test: crash a confirm, never retry, run the completer, and assert the payment succeeded with one charge.
3. **Shard the hot accounts** (§7) and re-run `npm run bench` to show the throughput change.
4. **Payouts.** Move a merchant's balance to a `payouts_in_transit` account, then to "paid", with a state machine and failure reversal.
5. **Rate limiting** with a token bucket in Postgres or Redis.
6. **Rewrite it in Go or Java**, using this test suite's scenarios as your specification.

---

## 10. References

The designs here follow these sources. Reading them is the best way to understand the "why":

- Brandur Leach, [Implementing Stripe-like Idempotency Keys in Postgres](https://brandur.org/idempotency-keys), and [rocket-rides-atomic](https://github.com/brandur/rocket-rides-atomic). This is the basis of `idempotency.ts`.
- Stripe, [Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency) and the [idempotent requests docs](https://docs.stripe.com/api/idempotent_requests)
- Stripe docs: [PaymentIntent lifecycle](https://docs.stripe.com/payments/paymentintents/lifecycle), [errors](https://docs.stripe.com/api/errors), [webhook signatures](https://docs.stripe.com/webhooks#verify-events), [test cards](https://docs.stripe.com/testing)
- [TigerBeetle docs](https://docs.tigerbeetle.com/) on double-entry accounting and testing under faults
- Martin Kleppmann, [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html) (fencing tokens)
- [Transactional outbox pattern](https://microservices.io/patterns/data/transactional-outbox.html)
- AWS Builders' Library, [Timeouts, retries, and backoff with jitter](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)
- PostgreSQL docs, [Explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html)
- Martin Kleppmann, *Designing Data-Intensive Applications*, chapters 7 and 8

License: MIT.
