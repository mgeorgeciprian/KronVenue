-- KronVenue 020: members paying for tickets with points (kronvenue/members.py, price_rules.plan). The points are held when
-- the order is made (the member's balance goes down at once), spent when it is paid, released when the hold ends unpaid
-- and returned on a refund; `value_bani` is what they took off the tickets. The venue sets what 100 points are worth in
-- its programme (`points_value_bani` inside member_programs.program_json: no new column). Mirrors members.SCHEMA (SQLite
-- creates it itself, lazily). PostgreSQL 14+. Safe to run twice. NOT YET EXECUTED against a PostgreSQL server (none is
-- installed in development); tests/test_migrations.py checks the names and the type mapping against the SQLite schema.
CREATE TABLE IF NOT EXISTS member_point_spends (
  order_id   uuid PRIMARY KEY REFERENCES orders(id),
  venue_id   uuid NOT NULL,
  member_id  uuid NOT NULL REFERENCES members(id),
  points     bigint NOT NULL CHECK (points > 0),
  value_bani bigint NOT NULL CHECK (value_bani > 0),
  status     text NOT NULL CHECK (status IN ('held', 'spent', 'released', 'returned')),
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS member_point_spends_member ON member_point_spends (member_id, created_at);
