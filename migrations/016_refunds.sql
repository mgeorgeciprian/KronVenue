-- KronVenue 016: online refunds (kronvenue/ext_refunds.py). One row per refunded order: the provider's refund id, its
-- state and why it was refunded (the venue, a cancelled event, or a refund made in the Stripe Dashboard). A failed
-- attempt keeps the provider's reason so the venue can see it and try again. Mirrors ext_refunds.SCHEMA (SQLite
-- creates the table itself, lazily). PostgreSQL 14+. Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS order_refunds (
  order_id    uuid PRIMARY KEY REFERENCES orders(id),
  venue_id    uuid NOT NULL,
  event_id    uuid NOT NULL,
  amount_bani integer NOT NULL CHECK (amount_bani >= 0),
  provider    text NOT NULL,
  refund_ref  text NOT NULL DEFAULT '',
  status      text NOT NULL CHECK (status IN ('succeeded', 'pending', 'failed')),
  reason      text NOT NULL CHECK (reason IN ('venue', 'event_cancelled', 'provider_dashboard')),
  message     text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL,
  updated_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS order_refunds_event ON order_refunds (event_id);
