-- KronVenue 022: when a venue's API key was replaced (a new key from the Dashboard, POST /api/venues/me/api-key, or by
-- the operator for a lost one, scripts/admin.py new-venue-key): the old key stopped working at that moment. No key or
-- hash is kept here. Mirrors db.SCHEMA (SQLite creates it itself). PostgreSQL 14+. Safe to run twice. NOT YET EXECUTED
-- against a PostgreSQL server (none is installed in development); tests/test_migrations.py checks the names and the
-- type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS venue_key_changes (
  id         bigserial PRIMARY KEY,
  venue_id   uuid NOT NULL REFERENCES venues(id),
  changed_at timestamptz NOT NULL,
  changed_by text NOT NULL CHECK (changed_by IN ('venue', 'admin'))
);
CREATE INDEX IF NOT EXISTS venue_key_changes_venue ON venue_key_changes (venue_id, changed_at);
