-- =============================================================================
-- payments-core schema
--
-- Three groups of tables:
--   1. Ledger        : accounts, ledger_transactions, ledger_entries
--   2. Payments API  : merchants, payment_intents, refunds, idempotency_keys
--   3. Events        : events, webhook_endpoints, webhook_deliveries
-- Plus a separate `processor` schema that plays the part of an EXTERNAL card
-- processor (think Visa/Mastercard acquirer). We never write to it inside our
-- own transactions, so it behaves like a real third-party side effect.
--
-- Money is always BIGINT in the currency's minor unit (cents, paise).
-- Never floats.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. LEDGER
-- -----------------------------------------------------------------------------

CREATE TABLE accounts (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  currency       CHAR(3) NOT NULL,
  -- Which side increases this account. Assets (money owed to us) are
  -- debit-normal; liabilities (money we owe merchants) and revenue are
  -- credit-normal.
  normal_balance TEXT NOT NULL CHECK (normal_balance IN ('debit', 'credit')),
  allow_negative BOOLEAN NOT NULL DEFAULT false,
  -- Cached balance in "normal" terms, updated in the same transaction as the
  -- entries that change it. The source of truth is still ledger_entries;
  -- /v1/ledger/verify recomputes it from entries and compares.
  balance        BIGINT NOT NULL DEFAULT 0,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Last line of defence: the database itself refuses a negative balance.
  CONSTRAINT balance_not_negative CHECK (allow_negative OR balance >= 0)
);

CREATE TABLE ledger_transactions (
  id          TEXT PRIMARY KEY,
  description TEXT NOT NULL,
  -- Business reference such as 'capture:pi_123'. UNIQUE means the same
  -- business event can never be posted twice, even if application-level
  -- idempotency had a bug.
  reference   TEXT NOT NULL UNIQUE,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE ledger_entries (
  id             BIGSERIAL PRIMARY KEY,
  transaction_id TEXT NOT NULL REFERENCES ledger_transactions(id),
  account_id     TEXT NOT NULL REFERENCES accounts(id),
  direction      TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
  amount         BIGINT NOT NULL CHECK (amount > 0),
  currency       CHAR(3) NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ledger_entries_account_idx ON ledger_entries(account_id);
CREATE INDEX ledger_entries_txn_idx ON ledger_entries(transaction_id);

-- Invariant: every ledger transaction balances (debits = credits per currency)
-- and every entry's currency matches its account. Checked at COMMIT time
-- (DEFERRABLE INITIALLY DEFERRED) because the entries of one transaction are
-- inserted one statement at a time.
CREATE FUNCTION check_ledger_transaction() RETURNS trigger AS $$
DECLARE
  unbalanced  RECORD;
  bad_ccy     INT;
  entry_count INT;
BEGIN
  SELECT count(*) INTO entry_count
    FROM ledger_entries WHERE transaction_id = NEW.transaction_id;
  IF entry_count < 2 THEN
    RAISE EXCEPTION 'ledger transaction % has fewer than 2 entries', NEW.transaction_id;
  END IF;

  SELECT count(*) INTO bad_ccy
    FROM ledger_entries e JOIN accounts a ON a.id = e.account_id
   WHERE e.transaction_id = NEW.transaction_id AND e.currency <> a.currency;
  IF bad_ccy > 0 THEN
    RAISE EXCEPTION 'ledger transaction % has an entry whose currency does not match its account', NEW.transaction_id;
  END IF;

  SELECT currency,
         sum(CASE WHEN direction = 'debit'  THEN amount ELSE 0 END) AS debits,
         sum(CASE WHEN direction = 'credit' THEN amount ELSE 0 END) AS credits
    INTO unbalanced
    FROM ledger_entries
   WHERE transaction_id = NEW.transaction_id
   GROUP BY currency
  HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0
   LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'ledger transaction % does not balance in %: debits=% credits=%',
      NEW.transaction_id, unbalanced.currency, unbalanced.debits, unbalanced.credits;
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER ledger_transaction_balanced
  AFTER INSERT ON ledger_entries
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION check_ledger_transaction();

-- Invariant: the ledger is append-only. Mistakes are fixed with a new,
-- reversing transaction, never by editing history.
CREATE FUNCTION forbid_ledger_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'the ledger is append-only: % on % is not allowed', TG_OP, TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER ledger_entries_append_only
  BEFORE UPDATE OR DELETE ON ledger_entries
  FOR EACH ROW EXECUTE FUNCTION forbid_ledger_mutation();
CREATE TRIGGER ledger_transactions_append_only
  BEFORE UPDATE OR DELETE ON ledger_transactions
  FOR EACH ROW EXECUTE FUNCTION forbid_ledger_mutation();

-- -----------------------------------------------------------------------------
-- 2. PAYMENTS API
-- -----------------------------------------------------------------------------

CREATE TABLE merchants (
  id         TEXT PRIMARY KEY,           -- acct_...
  name       TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE payment_intents (
  id                         TEXT PRIMARY KEY,   -- pi_...
  merchant_id                TEXT NOT NULL REFERENCES merchants(id),
  amount                     BIGINT NOT NULL CHECK (amount > 0),
  currency                   CHAR(3) NOT NULL,
  description                TEXT,
  status                     TEXT NOT NULL CHECK (status IN
                               ('requires_confirmation', 'processing',
                                'requires_payment_method', 'succeeded')),
  payment_method             TEXT,
  confirm_attempts           INT NOT NULL DEFAULT 0,
  -- Key we send to the processor for the current attempt. Derived from the
  -- intent (not the client's key) so two different client requests can never
  -- create two charges for the same attempt.
  processor_idempotency_key  TEXT,
  processor_charge_id        TEXT,
  application_fee            BIGINT,
  amount_refunded            BIGINT NOT NULL DEFAULT 0 CHECK (amount_refunded >= 0),
  last_payment_error         JSONB,
  created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT refunded_within_amount CHECK (amount_refunded <= amount)
);

CREATE TABLE refunds (
  id                  TEXT PRIMARY KEY,           -- re_...
  payment_intent_id   TEXT NOT NULL REFERENCES payment_intents(id),
  amount              BIGINT NOT NULL CHECK (amount > 0),
  currency            CHAR(3) NOT NULL,
  status              TEXT NOT NULL CHECK (status IN ('pending', 'succeeded')),
  -- Share of the original fee given back to the merchant with this refund.
  fee_refunded        BIGINT NOT NULL DEFAULT 0 CHECK (fee_refunded >= 0),
  processor_refund_id TEXT,
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX refunds_intent_idx ON refunds(payment_intent_id);

-- Idempotency keys, modelled on Stripe's design (see Brandur Leach,
-- "Implementing Stripe-like Idempotency Keys in Postgres").
CREATE TABLE idempotency_keys (
  id                BIGSERIAL PRIMARY KEY,
  key               TEXT NOT NULL UNIQUE,
  request_method    TEXT NOT NULL,
  request_path      TEXT NOT NULL,
  -- sha256 of method + path + canonical JSON body. Reusing a key with a
  -- different request is a client bug and is rejected.
  request_hash      TEXT NOT NULL,
  -- Non-null while a request is executing. If the process dies mid-request
  -- the lock stays; another request may take over once it is older than the
  -- lock timeout.
  locked_at         TIMESTAMPTZ,
  -- Random token of whoever holds the lock. Every phase checks it before
  -- committing (a "fencing token"), so a slow request whose lock was taken
  -- over cannot write anything afterwards.
  lock_token        TEXT,
  -- How far the request got. Each atomic phase moves this forward in the
  -- same database transaction as its own writes.
  recovery_point    TEXT NOT NULL DEFAULT 'started',
  -- Resources created by earlier phases, so a retry can resume.
  payment_intent_id TEXT,
  refund_id         TEXT,
  response_code     INT,
  -- JSON (not JSONB) keeps the exact text, so a replay is byte-identical.
  response_body     JSON,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_run_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- 3. EVENTS AND WEBHOOKS (transactional outbox)
-- -----------------------------------------------------------------------------

CREATE TABLE events (
  id         TEXT PRIMARY KEY,                 -- evt_...
  type       TEXT NOT NULL,                    -- e.g. payment_intent.succeeded
  data       JSONB NOT NULL,                   -- snapshot of the object
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE webhook_endpoints (
  id         TEXT PRIMARY KEY,                 -- we_...
  url        TEXT NOT NULL,
  secret     TEXT NOT NULL,                    -- whsec_...
  enabled    BOOLEAN NOT NULL DEFAULT true,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE webhook_deliveries (
  id              BIGSERIAL PRIMARY KEY,
  event_id        TEXT NOT NULL REFERENCES events(id),
  endpoint_id     TEXT NOT NULL REFERENCES webhook_endpoints(id),
  -- pending -> in_flight -> succeeded | pending (retry) | failed (dead letter)
  status          TEXT NOT NULL CHECK (status IN ('pending', 'in_flight', 'succeeded', 'failed')),
  attempts        INT NOT NULL DEFAULT 0,
  next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- A worker that claimed a delivery and then died loses it after this time.
  claimed_until   TIMESTAMPTZ,
  last_status     INT,
  last_error      TEXT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX webhook_deliveries_due_idx ON webhook_deliveries(next_attempt_at)
  WHERE status IN ('pending', 'in_flight');

-- -----------------------------------------------------------------------------
-- FAKE EXTERNAL PROCESSOR
-- Stands in for a third-party card processor. Its own idempotency keys make
-- repeating a request safe, which is what lets us retry after a crash.
-- -----------------------------------------------------------------------------

CREATE SCHEMA processor;

CREATE TABLE processor.charges (
  id              TEXT PRIMARY KEY,            -- ch_...
  idempotency_key TEXT NOT NULL UNIQUE,
  amount          BIGINT NOT NULL,
  currency        CHAR(3) NOT NULL,
  payment_method  TEXT NOT NULL,
  status          TEXT NOT NULL CHECK (status IN ('succeeded', 'declined')),
  decline_code    TEXT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE processor.refunds (
  id              TEXT PRIMARY KEY,            -- pr_...
  idempotency_key TEXT NOT NULL UNIQUE,
  charge_id       TEXT NOT NULL REFERENCES processor.charges(id),
  amount          BIGINT NOT NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
