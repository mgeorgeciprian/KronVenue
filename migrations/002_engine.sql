-- KronVenue 002: schema additions made by the SQLite engine (kronvenue/db.py). PostgreSQL 14+.
-- Hashes are lowercase hex sha256 stored as text (the engine compares them in constant time).

ALTER TABLE venues ADD COLUMN api_key_hash text UNIQUE;   -- backfill, then SET NOT NULL if rows exist

ALTER TABLE events ADD COLUMN published_at timestamptz;   -- month of the flat fee
ALTER TABLE events ALTER COLUMN invite_hash TYPE text USING encode(invite_hash, 'hex');
ALTER TABLE events ALTER COLUMN access_hash TYPE text USING encode(access_hash, 'hex');  -- door code hash

ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'refund_due';  -- paid after the hold expired and stock was gone
ALTER TABLE orders ADD COLUMN paid_at timestamptz;             -- month of payment drives commission bands

CREATE TABLE scanner_sessions (
  token_hash text PRIMARY KEY,                 -- sha256 of the session token
  event_id   uuid NOT NULL REFERENCES events(id),
  created_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL
);

-- Commission bands count paid, non-free-trial tickets by month of payment.
CREATE OR REPLACE VIEW venue_month_tickets AS
  SELECT e.venue_id, date_trunc('month', o.paid_at) AS month, sum(o.qty)::int AS tickets
  FROM orders o JOIN events e ON e.id = o.event_id
  WHERE o.status = 'paid' AND o.subtotal_bani > 0 AND e.tier IS DISTINCT FROM 'free_trial'
  GROUP BY e.venue_id, date_trunc('month', o.paid_at);
