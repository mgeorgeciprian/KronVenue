-- KronVenue 015: which version of the venue contract (and its data processing annex) each venue accepted, and when.
-- Mirrors kronvenue/ext_legal.py SCHEMA (SQLite creates the table itself, lazily). PostgreSQL 14+. Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names and the type mapping against the SQLite schema. Rows are never changed or deleted: they are the history.
CREATE TABLE IF NOT EXISTS legal_acceptances (
  venue_id    uuid NOT NULL REFERENCES venues(id),
  document    text NOT NULL,
  version     text NOT NULL,
  lang        text NOT NULL,
  accepted_at timestamptz NOT NULL,
  PRIMARY KEY (venue_id, document, version)
);
