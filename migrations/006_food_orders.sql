-- KronVenue 006: food & drinks pre-orders (orders without tickets) and bundle types. PostgreSQL 14+.
-- Mirrors kronvenue/db.py `allow_orders_without_tickets` (SQLite rebuilds the table itself) and the columns that
-- kronvenue/bundles_core.py adds to the 005 tables. Safe to run twice.

-- An order may now hold 0 tickets: a pre-order of popcorn and drinks for an event. Such an order does not touch the event's
-- capacity (events.sold), is never counted toward the monthly commission bands, owes no commission (consumption carries
-- none) and still pays the buyer processing fee. 1 to 10 tickets stays the rule for every order that has tickets.
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_qty_check;
ALTER TABLE orders ADD CONSTRAINT orders_qty_check CHECK (qty BETWEEN 0 AND 10);

-- Bundle types. kind: 'food' (food & drinks pre-order, no ticket), 'ticket_food', 'ticket_merch', 'family' (a pack of
-- VARIABLE size, priced per size in bundle_sizes), 'custom' (every bundle made before types existed).
ALTER TABLE bundles ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'custom'
  CHECK (kind IN ('custom','food','ticket_food','ticket_merch','family'));
ALTER TABLE bundles ADD COLUMN IF NOT EXISTS note_ro text NOT NULL DEFAULT '';   -- display text only, for example 'at most 2 adults'
ALTER TABLE bundles ADD COLUMN IF NOT EXISTS note_en text NOT NULL DEFAULT '';

-- 'one popcorn each': the item (or perk) is multiplied by the size of a family pack.
ALTER TABLE bundle_items ADD COLUMN IF NOT EXISTS per_person boolean NOT NULL DEFAULT false;
ALTER TABLE bundle_perks ADD COLUMN IF NOT EXISTS per_person boolean NOT NULL DEFAULT false;

-- One row per size on offer. The tickets issued = size; the commission applies to the ticket part (the declared
-- ticket_value_bani of the size, else the price minus the list prices of the included items, clamped to 0..price).
CREATE TABLE IF NOT EXISTS bundle_sizes (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bundle_id         uuid NOT NULL REFERENCES bundles(id),
  size              int NOT NULL CHECK (size BETWEEN 1 AND 10),
  price_bani        int NOT NULL CHECK (price_bani >= 0),
  ticket_value_bani int CHECK (ticket_value_bani IS NULL OR ticket_value_bani >= 0),
  UNIQUE (bundle_id, size)
);

-- The people in a family pack line of an order (NULL for every other line).
ALTER TABLE order_lines ADD COLUMN IF NOT EXISTS size int;
