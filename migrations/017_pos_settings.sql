-- KronVenue 017: how each venue takes money at the door (kronvenue/ext_pos.py, page /door): cash and/or a card on the
-- venue's own terminal, with the time the venue confirmed it issues the fiscal receipt with its own cash register.
-- Mirrors the pos_settings table of ext_pos.SCHEMA (SQLite creates it itself, lazily). PostgreSQL 14+. Safe to run twice.
-- NOT YET EXECUTED against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the
-- names and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS pos_settings (
  venue_id      uuid PRIMARY KEY REFERENCES venues(id),
  cash          boolean NOT NULL DEFAULT false,
  terminal      boolean NOT NULL DEFAULT false,
  fiscal_ack_at timestamptz,
  updated_at    timestamptz NOT NULL
);
