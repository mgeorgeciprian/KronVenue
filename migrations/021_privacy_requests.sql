-- KronVenue 021: the trace of each person's request about their data handled with scripts/privacy.py
-- (kronvenue/privacy.py): when, which (export | erase), the operator's reference and the counts. Never the person's
-- address. Mirrors privacy.SCHEMA (SQLite creates it itself, lazily). PostgreSQL 14+. Safe to run twice. NOT YET
-- EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the names
-- and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS privacy_requests (
  id           uuid PRIMARY KEY,
  kind         text NOT NULL CHECK (kind IN ('export', 'erase')),
  ref          text NOT NULL DEFAULT '',
  done_at      timestamptz NOT NULL,
  summary_json jsonb NOT NULL
);
