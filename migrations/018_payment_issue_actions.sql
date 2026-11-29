-- KronVenue 018: how each second payment ("payment issue", 012_payment_exceptions.sql) was closed from the venue's
-- Dashboard (kronvenue/ext_payissues.py): given back through the provider (with the refund's reference) or settled another
-- way (with the venue's note). Mirrors ext_payissues.SCHEMA (SQLite creates it itself, lazily). PostgreSQL 14+. Safe to
-- run twice. NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py
-- checks the names and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS payment_issue_actions (
  issue_id    uuid PRIMARY KEY REFERENCES payment_exceptions(id),
  venue_id    uuid NOT NULL,
  resolution  text NOT NULL CHECK (resolution IN ('refunded', 'settled')),
  refund_ref  text NOT NULL DEFAULT '',
  note        text NOT NULL DEFAULT '',
  resolved_at timestamptz NOT NULL
);
