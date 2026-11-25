-- KronVenue 005: merch with variants, bundles, order lines, vouchers and stations. PostgreSQL 14+.
-- Mirrors SCHEMA in kronvenue/bundles_core.py and kronvenue/ext_stations.py (SQLite creates these tables itself, lazily,
-- when the extensions load). Additive and safe to run on an existing database: orders, tickets and events are not changed.
-- All money is integer bani. The platform commission applies only to the ticket part of a bundle (order_lines.ticket_value_bani
-- split over its tickets); merch and consumption carry none. The buyer fee is computed on the whole amount charged.

CREATE TABLE IF NOT EXISTS merch_items (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  venue_id       uuid NOT NULL REFERENCES venues(id),
  name_ro        text NOT NULL,
  name_en        text NOT NULL,
  desc_ro        text NOT NULL DEFAULT '',
  desc_en        text NOT NULL DEFAULT '',
  category       text NOT NULL CHECK (category IN ('merch','stationery','media','concession','other')),
  price_bani     int  NOT NULL CHECK (price_bani >= 0),            -- price with VAT, as on the label
  vat_rate_bps   int  NOT NULL DEFAULT 0 CHECK (vat_rate_bps BETWEEN 0 AND 10000),   -- set by the venue, information only
  option_name_ro text NOT NULL DEFAULT '',                         -- 'Mărime', 'Format'; empty = the item has no options
  option_name_en text NOT NULL DEFAULT '',
  addon          boolean NOT NULL DEFAULT false,                   -- also sold on its own at checkout
  active         boolean NOT NULL DEFAULT true,
  created_at     timestamptz NOT NULL,
  updated_at     timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS merch_items_venue ON merch_items (venue_id, active);

CREATE TABLE IF NOT EXISTS merch_variants (
  id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  item_id  uuid NOT NULL REFERENCES merch_items(id),
  venue_id uuid NOT NULL,
  label    text NOT NULL,                                          -- 'M', 'Vinyl 12" black'; '' for the one variant of an item with no options
  sku      text,
  stock    int CHECK (stock IS NULL OR stock >= 0),                -- NULL = unlimited; never negative: taken with one conditional UPDATE
  position int NOT NULL DEFAULT 0,
  active   boolean NOT NULL DEFAULT true
);
CREATE INDEX IF NOT EXISTS merch_variants_item ON merch_variants (item_id, position);

CREATE TABLE IF NOT EXISTS bundles (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  venue_id          uuid NOT NULL REFERENCES venues(id),
  event_id          uuid REFERENCES events(id),                    -- NULL = all events of the venue
  name_ro           text NOT NULL,
  name_en           text NOT NULL,
  desc_ro           text NOT NULL DEFAULT '',
  desc_en           text NOT NULL DEFAULT '',
  ticket_qty        int NOT NULL CHECK (ticket_qty BETWEEN 0 AND 10),   -- 0 = merch-only add-on
  price_bani        int NOT NULL CHECK (price_bani >= 0),               -- what the buyer pays for one bundle
  ticket_value_bani int CHECK (ticket_value_bani IS NULL OR ticket_value_bani >= 0),  -- NULL = price minus the items, clamped to 0..price
  max_per_order     int NOT NULL DEFAULT 10 CHECK (max_per_order BETWEEN 1 AND 10),
  stock             int CHECK (stock IS NULL OR stock >= 0),            -- remaining bundles; NULL = unlimited
  sale_from         timestamptz,
  sale_until        timestamptz,
  active            boolean NOT NULL DEFAULT true,
  created_at        timestamptz NOT NULL,
  updated_at        timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS bundles_venue ON bundles (venue_id, event_id);

CREATE TABLE IF NOT EXISTS bundle_items (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bundle_id     uuid NOT NULL REFERENCES bundles(id),
  item_id       uuid NOT NULL REFERENCES merch_items(id),
  qty           int NOT NULL CHECK (qty BETWEEN 1 AND 10),
  buyer_chooses boolean NOT NULL DEFAULT false,                    -- the buyer picks the variant (size, format)
  variant_id    uuid REFERENCES merch_variants(id),                -- else the fixed variant
  position      int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bundle_items_bundle ON bundle_items (bundle_id, position);

CREATE TABLE IF NOT EXISTS bundle_perks (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  bundle_id    uuid NOT NULL REFERENCES bundles(id),
  label_ro     text NOT NULL,
  label_en     text NOT NULL,
  qty          int NOT NULL CHECK (qty BETWEEN 1 AND 10),
  station_kind text NOT NULL CHECK (station_kind IN ('bar','merch','other')),
  position     int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bundle_perks_bundle ON bundle_perks (bundle_id, position);

-- What an order bought. Names, prices and the chosen variant are SNAPSHOTS: later edits do not change old orders.
CREATE TABLE IF NOT EXISTS order_meta (
  order_id  uuid PRIMARY KEY REFERENCES orders(id),
  lines_sig text NOT NULL                                         -- an idempotency-key replay must repeat the same lines
);

CREATE TABLE IF NOT EXISTS order_lines (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id          uuid NOT NULL REFERENCES orders(id),
  seq               int NOT NULL,
  kind              text NOT NULL CHECK (kind IN ('tickets','bundle','addon')),
  bundle_id         uuid,
  item_id           uuid,
  variant_id        uuid,
  qty               int NOT NULL CHECK (qty > 0),
  unit_price_bani   int NOT NULL CHECK (unit_price_bani >= 0),
  ticket_qty        int NOT NULL DEFAULT 0,                        -- tickets in ONE unit of the line
  ticket_value_bani int NOT NULL DEFAULT 0,                        -- the ticket part of ONE unit: the base of the commission
  name_ro           text NOT NULL,
  name_en           text NOT NULL,
  variant_label     text NOT NULL DEFAULT '',
  perks_json        jsonb NOT NULL DEFAULT '[]',
  stock_taken       boolean NOT NULL DEFAULT false                 -- is this line's stock currently held (released on expiry, cancel, refund)
);
CREATE INDEX IF NOT EXISTS order_lines_order ON order_lines (order_id, seq);

CREATE TABLE IF NOT EXISTS order_line_items (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  line_id         uuid NOT NULL REFERENCES order_lines(id),
  order_id        uuid NOT NULL,
  item_id         uuid NOT NULL,
  variant_id      uuid NOT NULL,
  qty             int NOT NULL CHECK (qty > 0),                    -- units of this item in the whole line
  unit_price_bani int NOT NULL,
  name_ro         text NOT NULL,
  name_en         text NOT NULL,
  option_ro       text NOT NULL DEFAULT '',
  option_en       text NOT NULL DEFAULT '',
  variant_label   text NOT NULL DEFAULT '',
  category        text NOT NULL
);
CREATE INDEX IF NOT EXISTS order_line_items_order ON order_line_items (order_id);
CREATE INDEX IF NOT EXISTS order_line_items_variant ON order_line_items (variant_id);

-- One QR per perk unit and per merch unit. The token is NOT stored: it is signed on demand with a key derived from the master
-- secret and the event (tag 'voucher'), so a ticket token never verifies as a voucher and the other way round.
CREATE TABLE IF NOT EXISTS vouchers (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id      uuid NOT NULL REFERENCES orders(id),
  event_id      uuid NOT NULL REFERENCES events(id),
  line_id       uuid,
  kind          text NOT NULL CHECK (kind IN ('perk','merch')),
  label_ro      text NOT NULL,
  label_en      text NOT NULL,
  item_id       uuid,
  variant_id    uuid,
  variant_label text NOT NULL DEFAULT '',
  station_kind  text NOT NULL CHECK (station_kind IN ('bar','merch','other')),
  status        text NOT NULL DEFAULT 'unused' CHECK (status IN ('unused','redeemed','void')),
  redeemed_at   timestamptz,
  station_id    uuid,
  created_at    timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS vouchers_order ON vouchers (order_id);
CREATE INDEX IF NOT EXISTS vouchers_event ON vouchers (event_id, status);

-- Stations: the phones at the bar and the merch table. The 6-digit code is stored as a keyed hash (HMAC with a key derived
-- from the master secret), never in clear. Redeeming is one conditional UPDATE on vouchers (WHERE status = 'unused').
CREATE TABLE IF NOT EXISTS stations (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  venue_id      uuid NOT NULL REFERENCES venues(id),
  name          text NOT NULL,
  kind          text NOT NULL CHECK (kind IN ('bar','merch','door-merch')),
  code_hash     text NOT NULL,
  active        boolean NOT NULL DEFAULT true,
  created_at    timestamptz NOT NULL,
  last_login_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS stations_code ON stations (venue_id, code_hash) WHERE active;
CREATE INDEX IF NOT EXISTS stations_venue ON stations (venue_id);

CREATE TABLE IF NOT EXISTS station_sessions (
  token_hash text PRIMARY KEY,
  station_id uuid NOT NULL REFERENCES stations(id),
  venue_id   uuid NOT NULL,
  created_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS station_sessions_station ON station_sessions (station_id);

CREATE TABLE IF NOT EXISTS station_log (
  id         bigserial PRIMARY KEY,
  station_id uuid NOT NULL REFERENCES stations(id),
  venue_id   uuid NOT NULL,
  voucher_id uuid,
  label_ro   text,
  label_en   text,
  result     text NOT NULL,                                        -- accepted, already_redeemed, forged, wrong_station, void, event_over
  at         timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS station_log_station ON station_log (station_id, id);
