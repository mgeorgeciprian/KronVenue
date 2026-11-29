-- KronVenue 019: refunds the buyer's bank refused after Stripe had accepted them (kronvenue/ext_refunds.py): the money
-- went back to the venue's balance, the buyer was told the organiser will pay them back another way, and the venue sees
-- the row on its Dashboard until it marks it settled (resolved_at, with its note). Mirrors ext_refunds.SCHEMA (SQLite
-- creates it itself, lazily). PostgreSQL 14+. Safe to run twice. NOT YET EXECUTED against a PostgreSQL server (none is
-- installed in development); tests/test_migrations.py checks the names and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS refund_failures (
  order_id    uuid PRIMARY KEY REFERENCES orders(id),
  venue_id    uuid NOT NULL,
  refund_ref  text NOT NULL,
  reason      text NOT NULL,
  failed_at   timestamptz NOT NULL,
  resolved_at timestamptz,
  note        text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS refund_failures_open ON refund_failures (venue_id) WHERE resolved_at IS NULL;
