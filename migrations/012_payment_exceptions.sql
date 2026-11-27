-- KronVenue 012: payment exceptions (kronvenue/db.py SCHEMA, kronvenue/engine.py confirm_paid). PostgreSQL 14+.
-- Safe to run twice. NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py
-- checks the names, the named indexes and the type mapping against the SQLite schema.
--
-- A paid webhook for an order that is already paid (or refund_due) with a NEW psp_event_id and a payment reference
-- (psp_ref) other than the order's own is a second payment: the buyer was charged twice. The order and its tickets stay
-- as they are; the payment is recorded here ONCE (psp_ref is unique) so the venue's dashboard and the platform owner's
-- admin API (GET /api/admin/v1/payment-issues) show it until somebody refunds it at the provider and marks it resolved.
-- A replay of an event already seen (psp_events) is still ignored and never recorded.
CREATE TABLE IF NOT EXISTS payment_exceptions (
  id           uuid PRIMARY KEY,
  order_id     uuid NOT NULL REFERENCES orders(id),
  psp_event_id text NOT NULL UNIQUE,                                  -- the provider event that brought the second payment
  psp_ref      text NOT NULL UNIQUE,                                  -- one row per payment, whatever events repeat it
  amount_bani  bigint CHECK (amount_bani IS NULL OR amount_bani >= 0), -- what the provider said it collected; NULL = not said
  kind         text NOT NULL DEFAULT 'duplicate_payment' CHECK (kind IN ('duplicate_payment')),
  status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
  created_at   timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS payment_exceptions_order ON payment_exceptions (order_id);
CREATE INDEX IF NOT EXISTS payment_exceptions_open ON payment_exceptions (created_at) WHERE status = 'open';
