-- KronVenue 009: price cards, ticket categories and members (kronvenue/price_rules.py, kronvenue/members.py). PostgreSQL 14+.
-- Mirrors the tables SQLite gets by itself (price_rules.SCHEMA and members.SCHEMA, created lazily by ext_prices / ext_members).
-- Safe to run twice. Money is integer bani; percentages are integer basis points (1500 = 15%).

-- A venue's reusable price card: base per format, time bands, day rules, categories (the JSON price_rules.clean_card returns).
CREATE TABLE IF NOT EXISTS price_cards (
  id         uuid PRIMARY KEY,
  venue_id   uuid NOT NULL REFERENCES venues(id),
  name       text NOT NULL,
  rules_json jsonb NOT NULL,
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS price_cards_venue ON price_cards (venue_id);

-- The format and the card of an event. No row, or card_id NULL: the event keeps its one price.
CREATE TABLE IF NOT EXISTS event_pricing (
  event_id   uuid PRIMARY KEY REFERENCES events(id),
  venue_id   uuid NOT NULL,
  format     text CHECK (format IS NULL OR format IN ('2D','3D','IMAX','4DX','live','other')),
  card_id    uuid REFERENCES price_cards(id),
  updated_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS event_pricing_card ON event_pricing (card_id);

-- The venue's holiday list (the 'holiday' day rule), editable.
CREATE TABLE IF NOT EXISTS price_holidays (
  venue_id uuid NOT NULL REFERENCES venues(id),
  day      date NOT NULL,
  name     text NOT NULL DEFAULT '',
  PRIMARY KEY (venue_id, day)
);

-- SNAPSHOT of every ticket's price at checkout (category, steps, final price). A later change of the card never changes it.
CREATE TABLE IF NOT EXISTS order_ticket_prices (
  order_id        uuid NOT NULL REFERENCES orders(id),
  seq             int NOT NULL,
  ticket_id       uuid REFERENCES tickets(id),
  seat_id         text,
  category        text NOT NULL,
  label_ro        text NOT NULL,
  label_en        text NOT NULL,
  id_check        boolean NOT NULL DEFAULT false,
  format          text,
  band            text NOT NULL DEFAULT '',
  day_rule        text NOT NULL DEFAULT '',
  base_bani       bigint NOT NULL,
  category_bani   bigint NOT NULL,
  member_tier     text,
  member_id       uuid,
  surcharge_bani  bigint NOT NULL DEFAULT 0,
  unit_price_bani bigint NOT NULL CHECK (unit_price_bani >= 0),
  PRIMARY KEY (order_id, seq)
);
CREATE INDEX IF NOT EXISTS order_ticket_prices_ticket ON order_ticket_prices (ticket_id);
CREATE INDEX IF NOT EXISTS order_ticket_prices_member ON order_ticket_prices (member_id);

CREATE TABLE IF NOT EXISTS order_price_meta (
  order_id   uuid PRIMARY KEY REFERENCES orders(id),
  sig        text,
  member_id  uuid,
  card_id    uuid NOT NULL,
  created_at timestamptz NOT NULL
);

-- The loyalty programme of a venue (tiers, member price per category, cap, points per RON, automatic upgrade).
CREATE TABLE IF NOT EXISTS member_programs (
  venue_id     uuid PRIMARY KEY REFERENCES venues(id),
  program_json jsonb NOT NULL,
  updated_at   timestamptz NOT NULL
);

-- PERSONAL DATA: the venue's members. Only that venue's key reads them.
CREATE TABLE IF NOT EXISTS members (
  id          uuid PRIMARY KEY,
  venue_id    uuid NOT NULL REFERENCES venues(id),
  card_number text NOT NULL,
  email       text NOT NULL,
  name        text NOT NULL DEFAULT '',
  tier        text NOT NULL,
  points      bigint NOT NULL DEFAULT 0,
  active      boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL,
  updated_at  timestamptz NOT NULL,
  UNIQUE (venue_id, card_number)
);
CREATE INDEX IF NOT EXISTS members_venue ON members (venue_id, active);

-- Points: one 'earn' per paid order, one 'reverse' per refunded order.
CREATE TABLE IF NOT EXISTS member_points (
  id         bigserial PRIMARY KEY,
  venue_id   uuid NOT NULL,
  member_id  uuid NOT NULL REFERENCES members(id),
  order_id   uuid,
  kind       text NOT NULL CHECK (kind IN ('earn','reverse','adjust')),
  points     bigint NOT NULL,
  spend_bani bigint NOT NULL DEFAULT 0,
  at         timestamptz NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS member_points_once ON member_points (order_id, kind) WHERE order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS member_points_member ON member_points (member_id, at);

-- One-time codes for the member check at checkout: only an HMAC of the code, 10 minutes, 5 tries; the token is a hash too.
CREATE TABLE IF NOT EXISTS member_challenges (
  id               uuid PRIMARY KEY,
  venue_id         uuid NOT NULL,
  member_id        uuid,
  code_hash        text NOT NULL,
  attempts         int NOT NULL DEFAULT 0,
  expires_at       timestamptz NOT NULL,
  verified_at      timestamptz,
  token_hash       text UNIQUE,
  token_expires_at timestamptz,
  created_at       timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS member_challenges_venue ON member_challenges (venue_id, created_at);
