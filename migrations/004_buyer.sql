-- KronVenue 004: buyer details on orders and the per-event phone setting. PostgreSQL 14+.
-- Mirrors ADDED_COLUMNS in kronvenue/db.py (SQLite adds these columns itself when a file lacks them).
-- Additive and safe to run twice. buyer_name and buyer_phone are personal data: they are shown only to the venue that
-- owns the event (GET /api/events/{id}/attendees), never on a public page, in a public API answer or in an email.

ALTER TABLE orders ADD COLUMN IF NOT EXISTS buyer_name  text;            -- tidied display name, 2 to 80 characters
ALTER TABLE orders ADD COLUMN IF NOT EXISTS buyer_phone text;            -- E.164, for example +40722123456
-- (kronvenue.validation is the authority for the formats; old orders and door sales keep NULL in both columns)

-- A venue can turn the phone question off for an event (default: ask).
ALTER TABLE events ADD COLUMN IF NOT EXISTS require_phone boolean NOT NULL DEFAULT true;

-- The attendee list reads the orders of one event.
CREATE INDEX IF NOT EXISTS orders_event_created ON orders (event_id, created_at);
