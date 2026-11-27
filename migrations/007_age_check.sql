-- KronVenue 007: age checks (kronvenue/age.py). PostgreSQL 14+. Mirrors the columns and the table that SQLite gets by itself
-- (kronvenue/db.py ADDED_COLUMNS, kronvenue/bundles_core.py ADDED_COLUMNS and SCHEMA). Safe to run twice.

-- The venue's own limit for an event: NULL (none), 16 or 18. Checkout asks the buyer to tick a confirmation; the door scanner
-- shows "Check age: 16+/18+".
ALTER TABLE events ADD COLUMN IF NOT EXISTS min_age int;
ALTER TABLE events DROP CONSTRAINT IF EXISTS events_min_age_check;
ALTER TABLE events ADD CONSTRAINT events_min_age_check CHECK (min_age IS NULL OR min_age IN (16, 18));

-- "Contains alcohol (18+)": a checkbox the venue ticks on an item or a perk (never guessed from a name). The order line items
-- remember the flag as it was at purchase, and a voucher carries it so the bar, the merch table and the POS show "Check age".
ALTER TABLE merch_items ADD COLUMN IF NOT EXISTS age_restricted boolean NOT NULL DEFAULT false;
ALTER TABLE bundle_perks ADD COLUMN IF NOT EXISTS age_restricted boolean NOT NULL DEFAULT false;
ALTER TABLE order_line_items ADD COLUMN IF NOT EXISTS age_restricted boolean NOT NULL DEFAULT false;
ALTER TABLE vouchers ADD COLUMN IF NOT EXISTS age_restricted boolean NOT NULL DEFAULT false;

-- What the buyer ticked, per order: the age, why it was asked (an item, the event, or both), the version and the exact wording in
-- the buyer's language, and when. Written right after the order is made. An order that needed no confirmation has no row.
CREATE TABLE IF NOT EXISTS age_confirmations (
  order_id        uuid PRIMARY KEY REFERENCES orders(id),
  age             int NOT NULL CHECK (age IN (16, 18)),
  reason          text NOT NULL CHECK (reason IN ('item', 'event', 'both')),
  wording_version text NOT NULL,
  wording         text NOT NULL,
  lang            text NOT NULL,
  confirmed_at    timestamptz NOT NULL
);
